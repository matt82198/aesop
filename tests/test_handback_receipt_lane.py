#!/usr/bin/env python3
"""Tests for hand-back verifier receipt actor.lane and lane enforcement.

PURPOSE: this artifact exists to make every run receipt name the agent that produced it and make the verifiers reject a receipt whose agent is missing or mismatched; status: real
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tools import emit_receipt as emit  # noqa: E402
from tools import receipt_common as rc  # noqa: E402
from tools import verify_handback as vh  # noqa: E402
from tools.event_store.store import Store  # noqa: E402

TEST_CMD = "python -m unittest tests.test_sample"
_GIT_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@x", "GIT_CONFIG_NOSYSTEM": "1"}
_SCRUBBED_GIT_ENV = (
    "GIT_DIR", "GIT_WORK_TREE", "GIT_IMPLICIT_WORK_TREE", "GIT_INDEX_FILE",
    "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_PREFIX",
)


def _git(repo: Path, *args: str) -> str:
    base_env = {k: v for k, v in os.environ.items() if k not in _SCRUBBED_GIT_ENV}
    env = {**base_env, **_GIT_ENV, "HOME": str(repo.parent)}
    return subprocess.run(["git", "-C", str(repo), *args], cwd=str(repo), env=env, capture_output=True, encoding="utf-8", errors="replace", check=True).stdout.strip()


@unittest.skipUnless(rc.ed25519_available(), "cryptography not installed")
class TestHandbackReceiptLane(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.tmp_path = Path(self.tmp.name)
        self.priv, self.pub = self.tmp_path / "signer_key", self.tmp_path / "signer_key.pub"
        rc.generate_ed25519_keypair(self.priv, self.pub)
        self.store_dir = self.tmp_path / "event-store"
        self.store_dir.mkdir()
        (self.store_dir / "store.json").write_text(json.dumps({"project": "aesop", "schema": 2}), encoding="utf-8")
        Store(self.store_dir).append("dispatch", "orchestrator", "dispatch lane-a", refs={"lane": "lane-a"})
        self.repo = self.tmp_path / "wt"
        self.repo.mkdir()
        _git(self.repo, "init", "-q", "-b", "main")
        (self.repo / "README.md").write_text("base\n", encoding="utf-8")
        _git(self.repo, "add", "README.md")
        _git(self.repo, "commit", "-q", "-m", "base")
        _git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        _git(self.repo, "checkout", "-q", "-b", "feat/lane-a")
        (self.repo / "tools").mkdir()
        (self.repo / "tools" / "mod.py").write_text("X = 1\n", encoding="utf-8")
        _git(self.repo, "add", "tools/mod.py")
        _git(self.repo, "commit", "-q", "-m", "feat")

    def _envelope(self, schema_version=3, actor=None, top_lane=None):
        parts = [{"name": "py-shard-0", "exit_code": 0, "test_count": 2, "duration_s": 0.1, "command_sha256": rc.command_digest(TEST_CMD)}]
        receipt = emit.build_receipt(self.repo, parts, [], slug="o/r", main_ref="origin/main", profile="full")
        receipt.pop("actor", None)
        receipt.pop("schema_version", None) if schema_version is None else receipt.__setitem__("schema_version", schema_version)
        if actor is not None:
            receipt["actor"] = actor
        if top_lane is not None:
            receipt["lane"] = top_lane
        return {"receipt": receipt, "sig": rc.sign(rc.canonical_json(receipt), "ed25519", private_key_path=self.priv)}

    def _verify(self, envelope, hb_lane="lane-a", omit_lane=False):
        hb = {"scope": ["tools/*.py"], "test_run": {"command": TEST_CMD, "exit_code": 0}}
        if not omit_lane:
            hb["lane"] = hb_lane
        return vh.verify_handback(hb, repo=self.repo, scope=["tools/*.py"], event_store=self.store_dir, receipt_envelope=envelope,
                                  base_ref="origin/main", main_ref="origin/main", required=["py-shard-0"], pubkey_path=self.pub)

    def test_actor_lane_must_be_non_empty_and_equal_handback_lane(self):
        good = {"kind": "haiku", "id": "h-1", "lane": "lane-a", "dispatch_sha256": None}
        ok = self._verify(self._envelope(3, actor=good), hb_lane="lane-a")
        assert ok["verdict"] == "ACCEPT" and ok["checks"]["receipt"]["status"] == "PASS"
        mismatch = self._verify(self._envelope(3, actor=good), hb_lane="lane-b")
        assert mismatch["verdict"] == "REJECT" and mismatch["checks"]["receipt"]["status"] == "FAIL"
        for ver in (3, 2):
            for bad_lane in (None, "", "   ", 7):
                res = self._verify(self._envelope(ver, actor={"kind": "haiku", "id": "h-1", "lane": bad_lane, "dispatch_sha256": None}), hb_lane="lane-a")
                assert res["verdict"] == "REJECT" and res["checks"]["receipt"]["status"] == "FAIL"

    def test_top_level_receipt_lane_mismatch_check_preserved(self):
        ok = self._verify(self._envelope(2, top_lane="lane-a"), hb_lane="lane-a")
        assert ok["verdict"] == "ACCEPT" and ok["checks"]["receipt"]["status"] == "PASS"
        for bad in ("lane-other", 42):
            res = self._verify(self._envelope(2, top_lane=bad), hb_lane="lane-a")
            assert res["verdict"] == "REJECT" and res["checks"]["receipt"]["status"] == "FAIL"

    def test_neither_actor_nor_top_level_lane_passes_schema_2_and_fails_schema_3(self):
        v2 = self._verify(self._envelope(2), hb_lane="lane-a")
        assert v2["verdict"] == "ACCEPT" and v2["checks"]["receipt"]["status"] == "PASS"
        for legacy in (1, None):
            assert self._verify(self._envelope(legacy), hb_lane="lane-a")["checks"]["receipt"]["status"] == "PASS"
        v3_env = self._envelope(3)
        v3 = self._verify(v3_env, hb_lane="lane-a")
        assert v3["verdict"] == "REJECT" and v3["checks"]["receipt"]["status"] == "FAIL"
        with unittest.mock.patch.object(vh.verify_receipt, "verify", return_value=(0, [])):
            v3_direct = self._verify(v3_env, hb_lane="lane-a")
        assert v3_direct["verdict"] == "REJECT" and v3_direct["checks"]["receipt"]["status"] == "FAIL"

    def test_missing_or_blank_handback_lane_fails_in_every_case(self):
        envs = [self._envelope(2), self._envelope(2, top_lane=""),
                self._envelope(3, actor={"kind": "haiku", "id": "h-1", "lane": "lane-a", "dispatch_sha256": None})]
        for env in envs:
            for omit, val in ((True, None), (False, None), (False, ""), (False, "   ")):
                res = self._verify(env, hb_lane=val, omit_lane=omit)
                assert res["verdict"] == "REJECT" and res["checks"]["receipt"]["status"] == "FAIL"

    def test_git_helper_scrubs_index_worktree_and_dir_overrides(self):
        with tempfile.TemporaryDirectory() as outer:
            outer_path = Path(outer)
            outside_index = outer_path / "caller.index"
            with unittest.mock.patch.dict(os.environ, {"GIT_INDEX_FILE": str(outside_index)}):
                (self.repo / "scrub_probe.txt").write_text("x\n", encoding="utf-8")
                _git(self.repo, "add", "scrub_probe.txt")
                staged = _git(self.repo, "diff", "--cached", "--name-only")
            assert not outside_index.exists(), f"GIT_INDEX_FILE written outside temp dir: {outside_index}"
            assert staged == "scrub_probe.txt"
            caller_repo = outer_path / "caller"
            caller_repo.mkdir()
            with unittest.mock.patch.dict(os.environ, {"GIT_DIR": str(outer_path / "inherited.git")}):
                _git(caller_repo, "init", "-q")
            assert (caller_repo / ".git" / "HEAD").is_file()
            overrides = {
                "GIT_INDEX_FILE": str(outside_index),
                "GIT_DIR": str(caller_repo / ".git"),
                "GIT_WORK_TREE": str(caller_repo),
            }
            with unittest.mock.patch.dict(os.environ, overrides):
                (self.repo / "scrub_probe_2.txt").write_text("y\n", encoding="utf-8")
                _git(self.repo, "add", "scrub_probe_2.txt")
                staged2 = _git(self.repo, "diff", "--cached", "--name-only").splitlines()
            assert not outside_index.exists(), f"GIT_INDEX_FILE written outside temp dir: {outside_index}"
            assert not (caller_repo / ".git" / "index").exists()
            assert "scrub_probe_2.txt" in staged2


if __name__ == "__main__":
    unittest.main()
