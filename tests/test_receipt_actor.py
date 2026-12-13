#!/usr/bin/env python3
"""Tests for signed receipt actor naming and verifier checks.

PURPOSE: this artifact exists to make every run receipt name the agent that produced it and make the verifiers reject a receipt whose agent is missing or mismatched; status: real
"""

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

TOOLS_DIR = Path(__file__).resolve().parent.parent / "tools"
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import emit_receipt as emit  # noqa: E402
import receipt_common as rc  # noqa: E402
import verify_receipt as vr  # noqa: E402

VALID_KINDS = ("orchestrator", "haiku", "agy-headless", "agy-interactive", "codex-cli", "codex-app", "ci-bot", "autoflush")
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
class TestReceiptActor(unittest.TestCase):
    def setUp(self):
        env_patch = unittest.mock.patch.dict(os.environ)
        env_patch.start()
        self.addCleanup(env_patch.stop)
        for k in ("PYTEST_TIMEOUT", "AESOP_RECEIPT_ACTOR", "AESOP_ACTOR_KIND", "AESOP_ACTOR_ID", "AESOP_LANE", "AESOP_DISPATCH_SHA256"):
            os.environ.pop(k, None)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.tmp_path = Path(self.tmp.name)
        self.priv, self.pub = self.tmp_path / "signer_key", self.tmp_path / "signer_key.pub"
        rc.generate_ed25519_keypair(self.priv, self.pub)
        self.repo = self.tmp_path / "repo"
        self.repo.mkdir()
        _git(self.repo, "init", "-q", "-b", "main")
        (self.repo / "a.txt").write_text("a\n", encoding="utf-8")
        _git(self.repo, "add", "a.txt")
        _git(self.repo, "commit", "-q", "-m", "base")
        _git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        _git(self.repo, "checkout", "-q", "-b", "feat")
        (self.repo / "b.txt").write_text("b\n", encoding="utf-8")
        _git(self.repo, "add", "b.txt")
        _git(self.repo, "commit", "-q", "-m", "feat")
        self.head = _git(self.repo, "rev-parse", "HEAD")

    def _parts(self):
        return [{"name": "py-shard-0", "exit_code": 0, "test_count": 1, "duration_s": 0.1}]

    def _sign(self, receipt):
        return {"receipt": receipt, "sig": rc.sign(rc.canonical_json(receipt), "ed25519", private_key_path=self.priv)}

    def _run_cli(self, envelope, extra=()):
        path = self.tmp_path / "receipt.json"
        path.write_text(json.dumps(envelope), encoding="utf-8")
        argv = ["--receipt", str(path), "--repo", str(self.repo), "--head", self.head,
                "--main-ref", "origin/main", "--required", "py-shard-0", "--pubkey", str(self.pub), *extra]
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = vr.main(argv, environ={})
        return code, buf.getvalue()

    def test_emitter_adds_signed_actor_and_schema_v3_for_valid_kinds(self):
        digest = "a" * 64
        for kind in VALID_KINDS:
            with unittest.mock.patch.dict(os.environ, {"AESOP_RECEIPT_ACTOR": "1", "AESOP_ACTOR_KIND": kind, "AESOP_ACTOR_ID": "agent-42", "AESOP_LANE": "lane-1", "AESOP_DISPATCH_SHA256": digest}):
                receipt = emit.build_receipt(self.repo, self._parts(), [], slug="o/r", profile="full")
            assert receipt["schema_version"] == 3
            assert receipt["actor"] == {"kind": kind, "id": "agent-42", "lane": "lane-1", "dispatch_sha256": digest}
        with unittest.mock.patch.dict(os.environ, {"AESOP_RECEIPT_ACTOR": "1", "AESOP_ACTOR_KIND": "haiku", "AESOP_ACTOR_ID": "agent-42"}):
            minimal = emit.build_receipt(self.repo, self._parts(), [], slug="o/r", profile="full")
        assert minimal["actor"] == {"kind": "haiku", "id": "agent-42", "lane": None, "dispatch_sha256": None}
        env = self._sign(minimal)
        assert rc.verify_signature(rc.canonical_json(env["receipt"]), env["sig"], pubkey_path=self.pub) is True
        tampered = json.loads(json.dumps(env))
        tampered["receipt"]["actor"]["id"] = "agent-99"
        assert rc.verify_signature(rc.canonical_json(tampered["receipt"]), tampered["sig"], pubkey_path=self.pub) is False
        assert vr.verify(tampered, self.repo, self.head, "origin/main", 50, ["py-shard-0"], self.pub, None)[0] == 1

    def test_emitter_defaults_to_v2_without_actor_when_switch_unset(self):
        expected_keys = {
            "schema", "schema_version", "profile", "repo", "head_sha", "base_sha",
            "trunk_ref", "tree_hash", "parts", "skipped", "host", "env", "timestamp",
        }
        cases = [
            {},
            {"AESOP_ACTOR_KIND": "haiku", "AESOP_ACTOR_ID": "agent-42", "AESOP_LANE": "lane-1"},
            {"AESOP_RECEIPT_ACTOR": "0", "AESOP_ACTOR_KIND": "haiku", "AESOP_ACTOR_ID": "agent-42"},
        ]
        for extra in cases:
            with unittest.mock.patch.dict(os.environ, extra, clear=False):
                for k in ("AESOP_RECEIPT_ACTOR", "AESOP_ACTOR_KIND", "AESOP_ACTOR_ID", "AESOP_LANE", "AESOP_DISPATCH_SHA256"):
                    if k not in extra:
                        os.environ.pop(k, None)
                receipt = emit.build_receipt(self.repo, self._parts(), [], slug="o/r", profile="full")
            assert receipt["schema_version"] == 2
            assert "actor" not in receipt
            assert set(receipt.keys()) == expected_keys
            code, out = self._run_cli(self._sign(receipt))
            assert code == 0 and "receipt VALID" in out and "actor ABSENT (legacy schema)" in out

    def test_emitter_without_actor_emits_verifiable_v2_receipt(self):
        ok_probe = "print('AESOP_SHARD_COUNT mode=unittest expected=1 ran=1 skipped=0')\n"
        registry = {"py-shard-0": emit.PartSpec(lambda _r: [sys.executable, "-c", ok_probe])}
        base_env = {
            "PATH": os.environ.get("PATH", ""),
            "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
            emit.MATRIX_LOCK_DIR_ENV: str(self.tmp_path / "matrix.lock"),
        }
        no_actor_out = self.tmp_path / "no_actor.json"
        code = emit.main(
            ["--repo", str(self.repo), "--matrix", "py-shard-0", "--scheme", "ed25519", "--key", str(self.priv),
             "--slug", "o/r", "--dry-run", "--out", str(no_actor_out)],
            registry=registry, gh_runner=lambda _a: (0, "{}", ""), environ=base_env,
        )
        assert code == 0 and no_actor_out.exists()
        no_actor_env = json.loads(no_actor_out.read_text(encoding="utf-8"))
        assert no_actor_env["receipt"]["schema_version"] == 2 and "actor" not in no_actor_env["receipt"]
        v_code, v_out = self._run_cli(no_actor_env)
        assert v_code == 0 and "receipt VALID" in v_out

    def test_emitter_fails_and_writes_no_receipt_when_switch_set_with_invalid_actor(self):
        ok_probe = "print('AESOP_SHARD_COUNT mode=unittest expected=1 ran=1 skipped=0')\n"
        registry = {"py-shard-0": emit.PartSpec(lambda _r: [sys.executable, "-c", ok_probe])}
        base_env = {
            "PATH": os.environ.get("PATH", ""),
            "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
            emit.MATRIX_LOCK_DIR_ENV: str(self.tmp_path / "matrix.lock"),
        }
        bad_cases = [
            {},
            {"AESOP_ACTOR_KIND": "haiku"},
            {"AESOP_ACTOR_KIND": "haiku", "AESOP_ACTOR_ID": ""},
            {"AESOP_ACTOR_KIND": "haiku", "AESOP_ACTOR_ID": "   "},
            {"AESOP_ACTOR_ID": "agent-1"},
            {"AESOP_ACTOR_KIND": "", "AESOP_ACTOR_ID": "agent-1"},
            {"AESOP_ACTOR_KIND": "unknown", "AESOP_ACTOR_ID": "agent-1"},
            {"AESOP_ACTOR_KIND": "unlisted-agent", "AESOP_ACTOR_ID": "agent-1"},
        ]
        for idx, extra in enumerate(bad_cases):
            bad_env = {**base_env, "AESOP_RECEIPT_ACTOR": "1", **extra}
            with self.assertRaises(emit.ReceiptError):
                emit.build_receipt(self.repo, self._parts(), [], slug="o/r", profile="full", environ=bad_env)
            bad_out = self.tmp_path / f"bad_actor_{idx}.json"
            err_buf = io.StringIO()
            with contextlib.redirect_stderr(err_buf):
                rc_bad = emit.main(
                    ["--repo", str(self.repo), "--matrix", "py-shard-0", "--scheme", "ed25519", "--key", str(self.priv),
                     "--slug", "o/r", "--dry-run", "--out", str(bad_out)],
                    registry=registry, gh_runner=lambda _a: (0, "{}", ""), environ=bad_env,
                )
            assert rc_bad == 2, f"case {extra!r} returned {rc_bad}"
            assert "ERROR:" in err_buf.getvalue()
            assert not bad_out.exists(), f"case {extra!r} must not write a receipt"

    def test_scrub_child_env_keeps_actor_for_emitter_and_strips_from_children(self):
        probe = ("import os, sys\n"
                 "bad = [k for k in ('AESOP_RECEIPT_ACTOR','AESOP_ACTOR_KIND','AESOP_ACTOR_ID','AESOP_LANE','AESOP_DISPATCH_SHA256') if k in os.environ]\n"
                 "if bad: sys.exit(9)\n"
                 "print('AESOP_SHARD_COUNT mode=unittest expected=1 ran=1 skipped=0')\n")
        registry = {"py-shard-0": emit.PartSpec(lambda _r: [sys.executable, "-c", probe])}
        out = self.tmp_path / "emitted.json"
        actor_vars = {"AESOP_RECEIPT_ACTOR": "1", "AESOP_ACTOR_KIND": "agy-headless", "AESOP_ACTOR_ID": "agy-9", "AESOP_LANE": "fix-1", "AESOP_DISPATCH_SHA256": "b" * 64}
        env = {"PATH": os.environ.get("PATH", ""), "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
               emit.MATRIX_LOCK_DIR_ENV: str(self.tmp_path / "matrix.lock"), **actor_vars}
        with unittest.mock.patch.dict(os.environ, actor_vars):
            code = emit.main(["--repo", str(self.repo), "--matrix", "py-shard-0", "--scheme", "ed25519", "--key", str(self.priv),
                              "--slug", "o/r", "--dry-run", "--out", str(out)], registry=registry, gh_runner=lambda _a: (0, "{}", ""), environ=env)
        assert code == 0
        written = json.loads(out.read_text(encoding="utf-8"))["receipt"]
        assert written["parts"][0]["exit_code"] == 0
        assert "AESOP_RECEIPT_ACTOR" in written["env"]["scrubbed"]
        assert written["schema_version"] == 3 and written["actor"] == {"kind": "agy-headless", "id": "agy-9", "lane": "fix-1", "dispatch_sha256": "b" * 64}

    def test_verifier_schema_v3_requires_valid_actor_kind_and_non_empty_id(self):
        with unittest.mock.patch.dict(os.environ, {"AESOP_RECEIPT_ACTOR": "1", "AESOP_ACTOR_KIND": "haiku", "AESOP_ACTOR_ID": "h-7"}):
            base = emit.build_receipt(self.repo, self._parts(), [], slug="o/r", profile="full")
        code, out = self._run_cli(self._sign(base))
        assert code == 0 and "receipt VALID" in out and "actor ABSENT" not in out
        bad_cases = [(None, "actor"), ({"kind": "unknown", "id": "h-7"}, "actor.kind"), ({"kind": "other", "id": "h-7"}, "actor.kind"),
                     ({"kind": "haiku", "id": None}, "actor.id"), ({"kind": "haiku", "id": ""}, "actor.id"),
                     ({"kind": "haiku", "id": "   "}, "actor.id"), ({"kind": "haiku", "id": 123}, "actor.id")]
        for bad_actor, field in bad_cases:
            r = dict(base)
            r.pop("actor", None) if bad_actor is None else r.__setitem__("actor", bad_actor)
            code, out = self._run_cli(self._sign(r))
            assert code == 1 and "receipt INVALID" in out and field in out

    def test_emitter_records_variables_scrubbed_from_matrix_environment(self):
        probe = ("import os\n"
                 "assert 'AESOP_STATE_ROOT' not in os.environ\n"
                 "print('AESOP_SHARD_COUNT mode=unittest expected=1 ran=1 skipped=0')\n")
        registry = {"py-shard-0": emit.PartSpec(lambda _: [sys.executable, "-c", probe])}
        out = self.tmp_path / "receipt.json"
        config = {emit.MATRIX_LOCK_DIR_ENV: str(self.tmp_path / "matrix.lock"), "AESOP_LANE": "config-only"}
        with unittest.mock.patch.dict(os.environ, {"AESOP_STATE_ROOT": str(self.tmp_path)}):
            code = emit.main(
                ["--repo", str(self.repo), "--matrix", "py-shard-0", "--scheme", "ed25519",
                 "--key", str(self.priv), "--dry-run", "--out", str(out)], registry=registry, environ=config,
            )
        assert code == 0
        receipt = json.loads(out.read_text(encoding="utf-8"))["receipt"]
        assert receipt["parts"][0]["exit_code"] == 0
        assert "AESOP_STATE_ROOT" in receipt["env"]["scrubbed"]
        assert "AESOP_LANE" not in receipt["env"]["scrubbed"]

    def test_verifier_rejects_present_invalid_v2_actor_by_default(self):
        base = emit.build_receipt(self.repo, self._parts(), [], slug="o/r", profile="full")
        for actor, fields in (({"lane": "lane-a"}, ("actor.kind", "actor.id")), (None, ("actor",))):
            with self.subTest(actor=actor):
                code, out = self._run_cli(self._sign(dict(base, actor=actor)))
                self.assertEqual(code, 1, out)
                self.assertIn("receipt INVALID", out)
                self.assertNotIn("actor ABSENT", out)
                for field in fields:
                    self.assertIn(field, out)

    def test_verifier_legacy_schema_prints_actor_absent_and_require_actor_flag_rejects(self):
        base = emit.build_receipt(self.repo, self._parts(), [], slug="o/r", profile="full")
        base.pop("actor", None)
        for ver in (2, 1, None):
            r = dict(base)
            r.pop("schema_version", None) if ver is None else r.__setitem__("schema_version", ver)
            env = self._sign(r)
            code, out = self._run_cli(env)
            assert code == 0 and "receipt VALID" in out and "actor ABSENT (legacy schema)" in out
            rc_req, out_req = self._run_cli(env, extra=("--require-actor",))
            assert rc_req == 1 and "receipt INVALID" in out_req and "actor" in out_req
        v2_actor = dict(base, schema_version=2, actor={"kind": "ci-bot", "id": "run-1", "lane": None, "dispatch_sha256": None})
        code2, out2 = self._run_cli(self._sign(v2_actor), extra=("--require-actor",))
        assert code2 == 0 and "receipt VALID" in out2 and "actor ABSENT" not in out2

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
