#!/usr/bin/env python3
"""End-to-end loop: the real runner-part emitter -> signed receipt -> the real hand-back gate.

No mocks sit between the tools. A single small runner part is run by tools/emit_receipt.py's
run_part, its receipt is built and signed (Ed25519) by the shipped emitter path, and the hand-back
is checked by tools/verify_handback.py. The signed part carries only command_sha256; the honest
worker supplies the command text, which is the canonical form of the argv it ran.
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

_GIT_IDENTITY_ENV = {
    "GIT_AUTHOR_NAME": "Test Worker",
    "GIT_AUTHOR_EMAIL": "worker@example.invalid",
    "GIT_COMMITTER_NAME": "Test Worker",
    "GIT_COMMITTER_EMAIL": "worker@example.invalid",
    "GIT_CONFIG_NOSYSTEM": "1",
}

_PART_OUTPUT = "Ran 3 tests in 0.001s\n\nOK\nAESOP_SHARD_COUNT mode=unittest expected=3 ran=3 skipped=0\n"
# Schema v3 receipts must name a valid actor and the lane this hand-back claims. Applied only around build_receipt.
_ACTOR_ENV = {"AESOP_RECEIPT_ACTOR": "1", "AESOP_ACTOR_KIND": "haiku", "AESOP_ACTOR_ID": "loop-test-worker", "AESOP_LANE": "loop"}


def _git(repo: Path, *args: str) -> str:
    """Run git in a temporary fixture repository with an isolated identity."""
    env = dict(os.environ)
    env.update(_GIT_IDENTITY_ENV)
    env["HOME"] = str(repo.parent)
    res = subprocess.run(
        ["git", "-C", str(repo)] + list(args),
        cwd=str(repo),
        env=env,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=True,
    )
    return (res.stdout or "").strip()


class _OneSmallRunnerPart:
    """Spec for one runner part: prints a unittest-style count and exits 0.

    The part's count comes from its final AESOP_SHARD_COUNT line.
    """

    def cmd(self, _worktree):
        return self.argv()

    @staticmethod
    def argv():
        return [sys.executable, "-c", f"print({_PART_OUTPUT!r}, end='')"]


class HandbackLoopEndToEndTest(unittest.TestCase):
    """The shipped emitter's receipt must be attestable by the shipped gate."""

    def setUp(self):
        # The fake part speaks unittest mode, so run_part must not inherit the outer runner's
        # PYTEST_TIMEOUT (CI's windows shard exports it). Restored by addCleanup.
        env_patch = unittest.mock.patch.dict(os.environ)
        env_patch.start()
        self.addCleanup(env_patch.stop)
        os.environ.pop("PYTEST_TIMEOUT", None)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.repo = root / "wt"
        self.repo.mkdir()
        _git(self.repo, "init", "-q", "-b", "main")
        (self.repo / "README.md").write_text("root\n", encoding="utf-8")
        _git(self.repo, "add", "README.md")
        _git(self.repo, "commit", "-q", "-m", "initial main")
        _git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        _git(self.repo, "checkout", "-q", "-b", "feat/loop")
        (self.repo / "tools").mkdir()
        (self.repo / "tools" / "gate_under_test.py").write_text("OK = True\n", encoding="utf-8")
        _git(self.repo, "add", "tools/gate_under_test.py")
        _git(self.repo, "commit", "-q", "-m", "lane change")
        self.head = _git(self.repo, "rev-parse", "HEAD")

        self.priv = root / "signer_key"
        self.pub = root / "signer_key.pub"
        rc.generate_ed25519_keypair(self.priv, self.pub)
        self.store_dir = root / "event-store"
        self.store_dir.mkdir()
        (self.store_dir / "store.json").write_text(
            json.dumps({"project": "aesop", "schema": 2}), encoding="utf-8"
        )
        Store(self.store_dir).append(
            "dispatch", "orchestrator", "dispatched loop", refs={"lane": "loop"}
        )

        self.part = emit.run_part(self.repo, "py-shard-0", _OneSmallRunnerPart())
        with unittest.mock.patch.dict(os.environ, _ACTOR_ENV):
            receipt = emit.build_receipt(
                self.repo, [self.part], skipped=[], slug="owner/repo",
                main_ref="origin/main", profile="full",
            )
        sig = rc.sign(rc.canonical_json(receipt), scheme="ed25519", private_key_path=self.priv)
        self.envelope = {"receipt": receipt, "sig": sig}
        # The honest worker derives the command text from the argv it ran, with the shared function.
        self.command_text = rc.canonical_command(_OneSmallRunnerPart.argv())

    def _verify(self, tests_run: int, command: str = None):
        hb = {
            "lane": "loop",
            "head_sha": self.head,
            "scope": ["tools/*.py"],
            "test_run": {
                "command": self.command_text if command is None else command,
                "exit_code": 0,
                "tests_run": tests_run,
            },
        }
        return vh.verify_handback(
            hb,
            repo=self.repo,
            scope=["tools/*.py"],
            event_store=self.store_dir,
            receipt_envelope=self.envelope,
            base_ref="origin/main",
            main_ref="origin/main",
            required=["py-shard-0"],
            pubkey_path=self.pub,
        )

    def test_part_publishes_only_the_command_digest(self):
        self.assertEqual(set(self.part), {"name", "exit_code", "test_count", "duration_s", "command_sha256"})
        self.assertEqual(self.part["command_sha256"], rc.command_digest(self.command_text))
        self.assertEqual(self.part["test_count"], 3)
        self.assertEqual(self.part["exit_code"], 0)

    def test_honest_hand_back_with_the_canonical_command_is_accepted(self):
        verdict = self._verify(tests_run=3)
        self.assertEqual(verdict["verdict"], "ACCEPT", verdict["reasons"])
        self.assertIs(verdict["ok"], True)

    def test_one_changed_count_is_rejected(self):
        verdict = self._verify(tests_run=4)
        self.assertEqual(verdict["verdict"], "REJECT")
        self.assertIs(verdict["ok"], False)
        self.assertTrue(
            any("count disagrees with receipt" in r for r in verdict["checks"]["tests"]["reasons"]),
            verdict["checks"]["tests"]["reasons"],
        )

    def test_same_counts_with_a_different_command_text_is_rejected(self):
        verdict = self._verify(tests_run=3, command=self.command_text + " -v")
        self.assertEqual(verdict["verdict"], "REJECT")
        self.assertIs(verdict["ok"], False)
        self.assertTrue(
            any("no matching signed runner part" in r for r in verdict["checks"]["tests"]["reasons"]),
            verdict["checks"]["tests"]["reasons"],
        )


if __name__ == "__main__":
    unittest.main()
