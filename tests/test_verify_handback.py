#!/usr/bin/env python3
"""Behavioral tests for tools/verify_handback.py (deterministic hand-back verifier)."""

import inspect
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent.parent
TOOLS_DIR = REPO_ROOT / "tools"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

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

REQUIRED_PARTS = ["py-shard-0", "py-shard-1"]
# Schema v3 receipts must name a valid actor (kind, id) and the lane this hand-back claims.
# Applied only around build_receipt calls, so it never leaks into other tests.
HANDBACK_ACTOR_ENV = {"AESOP_RECEIPT_ACTOR": "1", "AESOP_ACTOR_KIND": "haiku", "AESOP_ACTOR_ID": "handback-test-worker", "AESOP_LANE": "handback-verifier"}
DISPATCHED_SCOPE = ["tools/*.py", "tests/test_*.py"]
TEST_COMMAND = "python -m unittest tests.test_new_gate -v"
_UNSET = object()


def _dummy_hmac_secret() -> str:
    """Assemble a test-only HMAC key at runtime so no literal token sits in source."""
    return "hb" + "-" + "unit" + "-" + "key" + "-" + ("7" * 20)


def _git(repo: Path, *args: str) -> str:
    """Run git against a temporary fixture repository with isolated identity."""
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


def _commit_files(repo: Path, files: dict, message: str) -> str:
    """Write relative file paths into `repo`, stage, commit, and return HEAD sha."""
    for rel_path, content in files.items():
        full_path = repo / rel_path
        full_path.parent.mkdir(parents=True, exist_ok=True)
        full_path.write_text(content, encoding="utf-8")
        _git(repo, "add", rel_path)
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _good_parts(names=None, test_command=TEST_COMMAND) -> list:
    """Build passing receipt part entries including signed runner command evidence."""
    part_names = list(names if names is not None else REQUIRED_PARTS)
    parts = []
    for idx, name in enumerate(part_names):
        entry = {"name": name, "exit_code": 0, "test_count": 4, "duration_s": 0.5}
        if idx == 0 and test_command is not None:
            entry["command_sha256"] = rc.command_digest(test_command)
        parts.append(entry)
    return parts


_CACHED_KEYS = None


def _fixture_keys() -> tuple[bytes, bytes, bytes]:
    """Generate and cache test Ed25519 keypairs once per process."""
    global _CACHED_KEYS
    if _CACHED_KEYS is None:
        with tempfile.TemporaryDirectory() as key_tmp:
            kt = Path(key_tmp)
            p1, pub1 = kt / "k1", kt / "k1.pub"
            p2, pub2 = kt / "k2", kt / "k2.pub"
            rc.generate_ed25519_keypair(p1, pub1)
            rc.generate_ed25519_keypair(p2, pub2)
            _CACHED_KEYS = (p1.read_bytes(), pub1.read_bytes(), p2.read_bytes())
    return _CACHED_KEYS


class HandbackFixtureBase(unittest.TestCase):
    """Temporary git repo fixture with origin/main, feature commit, and Ed25519 receipts."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.tmp_path = Path(self.tmp.name)
        priv_b, pub_b, alt_priv_b = _fixture_keys()
        self.privkey_path = self.tmp_path / "signer_key"
        self.pubkey_path = self.tmp_path / "signer_key.pub"
        self.alt_privkey_path = self.tmp_path / "alt_signer_key"
        self.privkey_path.write_bytes(priv_b)
        self.pubkey_path.write_bytes(pub_b)
        self.alt_privkey_path.write_bytes(alt_priv_b)
        self.store_dir = self.tmp_path / "event-store"
        self.store_dir.mkdir()
        (self.store_dir / "store.json").write_text(
            json.dumps({"project": "aesop", "schema": 2}), encoding="utf-8"
        )
        self.store = Store(self.store_dir)
        self.store.append(
            "dispatch",
            "orchestrator",
            "dispatched handback-verifier",
            refs={"lane": "handback-verifier"},
        )
        self.repo = self.tmp_path / "wt"
        self.repo.mkdir()
        _git(self.repo, "init", "-q", "-b", "main")
        _commit_files(
            self.repo,
            {
                "README.md": "root doc\n",
                "outside/locked.txt": "do not touch\n",
                "tools/existing.py": "VALUE = 1\n",
            },
            "initial main",
        )
        self.base_sha = _commit_files(
            self.repo,
            {"docs/guide.md": "guide v1\n"},
            "second main",
        )
        _git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        _git(self.repo, "checkout", "-q", "-b", "feat/lane-work")
        self.head_sha = _commit_files(
            self.repo,
            {
                "tools/new_gate.py": "OK = True\n",
                "tests/test_new_gate.py": "TEST = True\n",
            },
            "lane changes inside scope",
        )

    def tearDown(self):
        self.tmp.cleanup()

    def make_envelope(
        self,
        parts=None,
        secret=None,
        scheme="ed25519",
        private_key_path=_UNSET,
        main_ref="origin/main",
        profile="full",
        **overrides,
    ) -> dict:
        """Create a signed receipt envelope (Ed25519 by default) for the fixture checkout."""
        with patch.dict(os.environ, HANDBACK_ACTOR_ENV):
            receipt = emit.build_receipt(
                self.repo,
                parts if parts is not None else _good_parts(),
                skipped=[],
                slug="owner/repo",
                main_ref=main_ref,
                profile=profile,
            )
        receipt.update(overrides)
        key_path = self.privkey_path if private_key_path is _UNSET else private_key_path
        sig = rc.sign(
            rc.canonical_json(receipt),
            scheme=scheme,
            private_key_path=key_path if scheme == "ed25519" else None,
            hmac_secret=_dummy_hmac_secret() if secret is None else secret,
        )
        return {"receipt": receipt, "sig": sig}

    def make_handback(self, **overrides) -> dict:
        """Create a valid hand-back dictionary for the fixture branch."""
        payload = {
            "lane": "handback-verifier",
            "scope": ["tools/*.py", "tests/test_*.py"],
            "test_run": {
                "command": "python -m unittest tests.test_new_gate -v",
                "exit_code": 0,
            },
        }
        payload.update(overrides)
        return payload

    def verify(self, handback=_UNSET, **kwargs) -> dict:
        """Invoke verify_handback with fixture defaults unless overridden."""
        hb = self.make_handback() if handback is _UNSET else handback
        params = {
            "repo": self.repo,
            "scope": list(DISPATCHED_SCOPE),
            "event_store": self.store_dir,
            "receipt_envelope": self.make_envelope(),
            "base_ref": "origin/main",
            "main_ref": "origin/main",
            "max_behind": 50,
            "required": REQUIRED_PARTS,
            "pubkey_path": self.pubkey_path,
        }
        params.update(kwargs)
        return vh.verify_handback(hb, **params)


class TestVerifyHandbackAccept(HandbackFixtureBase):
    """Happy-path acceptance and schema contract tests."""

    def test_accepts_when_all_four_checks_pass(self):
        verdict = self.verify()
        self.assertEqual(
            set(verdict.keys()),
            {"v", "ok", "verdict", "lane", "head_sha", "checks", "reasons"},
        )
        self.assertEqual(verdict["v"], 1)
        self.assertIs(verdict["ok"], True)
        self.assertEqual(verdict["verdict"], "ACCEPT")
        self.assertEqual(verdict["lane"], "handback-verifier")
        self.assertEqual(verdict["head_sha"], self.head_sha)
        self.assertEqual(verdict["reasons"], [])
        self.assertEqual(
            set(verdict["checks"].keys()),
            {"receipt", "event_chain", "worktree_clean", "scope", "tests"},
        )
        for name, check in verdict["checks"].items():
            self.assertIs(check["ok"], True, f"check {name} must be ok=True")
        self.assertEqual(vh.exit_code_for_verdict(verdict), 0)

    def test_accepts_receipt_embedded_in_handback_payload(self):
        ext_receipt = self.tmp_path / "outside_receipt.json"
        ext_receipt.write_text(json.dumps(self.make_envelope()), encoding="utf-8")
        for hb in (
            self.make_handback(receipt=self.make_envelope()),
            self.make_handback(receipt_path=str(ext_receipt)),
        ):
            verdict = vh.verify_handback(
                hb,
                repo=self.repo,
                scope=list(DISPATCHED_SCOPE),
                event_store=self.store_dir,
                required=REQUIRED_PARTS,
                pubkey_path=self.pubkey_path,
            )
            self.assertIs(verdict["ok"], True)
            self.assertEqual(verdict["verdict"], "ACCEPT")

    def test_rejects_handback_with_missing_or_blank_lane(self):
        """A hand-back with no lane, or a blank one, is REJECTED: its lane must equal the receipt's actor.lane."""
        for lane_value in (_UNSET, "", "   "):
            hb = self.make_handback()
            if lane_value is _UNSET:
                hb.pop("lane")
            else:
                hb["lane"] = lane_value
            verdict = self.verify(handback=hb)
            self.assertIs(verdict["ok"], False, repr(lane_value))
            self.assertEqual(verdict["verdict"], "REJECT", repr(lane_value))
            self.assertTrue(any("lane" in r for r in verdict["reasons"]), verdict["reasons"])


class TestCheck1Receipt(HandbackFixtureBase):
    """Check 1: signed receipt verification via verify_receipt.verify()."""

    def test_rejects_missing_receipt(self):
        verdict = self.verify(receipt_envelope=None)
        self.assertIs(verdict["ok"], False)
        self.assertEqual(verdict["verdict"], "REJECT")
        self.assertIs(verdict["checks"]["receipt"]["ok"], False)
        self.assertTrue(any("receipt" in r.lower() for r in verdict["reasons"]))

    def test_rejects_bad_hmac_signature(self):
        forged = self.make_envelope(private_key_path=self.alt_privkey_path)
        verdict = self.verify(receipt_envelope=forged)
        self.assertIs(verdict["ok"], False)
        self.assertEqual(verdict["verdict"], "REJECT")
        self.assertIs(verdict["checks"]["receipt"]["ok"], False)
        self.assertTrue(any("signature" in r for r in verdict["reasons"]))

    def test_rejects_hmac_sha256_and_requires_ed25519(self):
        hmac_env = self.make_envelope(scheme="hmac-sha256", secret=_dummy_hmac_secret())
        verdict = self.verify(receipt_envelope=hmac_env, hmac_secret=_dummy_hmac_secret())
        self.assertIs(verdict["ok"], False)
        self.assertEqual(verdict["verdict"], "REJECT")
        self.assertIs(verdict["checks"]["receipt"]["ok"], False)
        self.assertTrue(any("ed25519" in r.lower() for r in verdict["reasons"]), verdict["reasons"])

    def test_rejects_tree_hash_mismatch(self):
        bad_tree = self.make_envelope(tree_hash="0" * 40)
        verdict = self.verify(receipt_envelope=bad_tree)
        self.assertIs(verdict["ok"], False)
        self.assertEqual(verdict["verdict"], "REJECT")
        self.assertIs(verdict["checks"]["receipt"]["ok"], False)
        self.assertTrue(any("tree_hash" in r for r in verdict["reasons"]))

    def test_rejects_missing_or_failing_required_part(self):
        missing_parts = _good_parts()[:1]
        missing_verdict = self.verify(receipt_envelope=self.make_envelope(parts=missing_parts))
        self.assertIs(missing_verdict["ok"], False)
        self.assertEqual(missing_verdict["verdict"], "REJECT")
        self.assertIs(missing_verdict["checks"]["receipt"]["ok"], False)
        self.assertTrue(
            any(
                REQUIRED_PARTS[1] in r and "missing" in r
                for r in missing_verdict["reasons"]
            ),
            missing_verdict["reasons"],
        )

        failing_parts = _good_parts()
        failing_parts[1]["exit_code"] = 1
        verdict = self.verify(receipt_envelope=self.make_envelope(parts=failing_parts))
        self.assertIs(verdict["ok"], False)
        self.assertEqual(verdict["verdict"], "REJECT")
        self.assertIs(verdict["checks"]["receipt"]["ok"], False)
        self.assertTrue(any(REQUIRED_PARTS[1] in r for r in verdict["reasons"]))

    def test_missing_part_coverage_kills_crash_on_missing_mutant(self):
        verify_fn = vh.verify_receipt.verify
        lines, first = inspect.getsourcelines(verify_fn)
        missing_part_line = next(
            first + idx
            for idx, line in enumerate(lines)
            if 'reasons.append("required part missing:' in line
        )

        def crash_on_missing_part(frame, event, _arg):
            if (
                event == "line"
                and frame.f_code is verify_fn.__code__
                and frame.f_lineno == missing_part_line
            ):
                raise AssertionError("mutant crashes on an absent required part")
            return crash_on_missing_part

        case = TestCheck1Receipt("test_rejects_missing_or_failing_required_part")
        stream = io.StringIO()
        sys.settrace(crash_on_missing_part)
        try:
            mutant_run = unittest.TextTestRunner(stream=stream).run(case)
        finally:
            sys.settrace(None)
        self.assertFalse(
            mutant_run.wasSuccessful(),
            "test_rejects_missing_or_failing_required_part stayed green on crash-on-missing mutant",
        )

    def test_rejects_stale_receipt_exceeding_max_behind(self):
        env = self.make_envelope()
        _git(self.repo, "checkout", "-q", "main")
        for idx in range(3):
            _commit_files(self.repo, {f"docs/m_{idx}.md": f"{idx}\n"}, f"advance {idx}")
        _git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        _git(self.repo, "checkout", "-q", "feat/lane-work")

        stale = self.verify(receipt_envelope=env, max_behind=2)
        self.assertEqual(stale["verdict"], "REJECT")
        self.assertIs(stale["checks"]["receipt"]["ok"], False)

        fresh_enough = self.verify(receipt_envelope=env, max_behind=3)
        self.assertEqual(fresh_enough["verdict"], "ACCEPT")

    def test_rejects_when_handback_head_sha_disagrees_with_checkout(self):
        hb = self.make_handback(head_sha=self.base_sha)
        verdict = self.verify(handback=hb)
        self.assertIs(verdict["ok"], False)
        self.assertEqual(verdict["verdict"], "REJECT")

    def test_allow_no_required_parts_flag_controls_empty_required(self):
        denied = self.verify(required=[], allow_no_required=False)
        self.assertEqual(denied["verdict"], "ERROR")
        self.assertIs(denied["ok"], False)

        allowed = self.verify(required=[], allow_no_required=True)
        self.assertEqual(allowed["verdict"], "ACCEPT")
        self.assertIs(allowed["ok"], True)


class TestCheck2WorktreeClean(HandbackFixtureBase):
    """Check 2: git status --porcelain --untracked-files=all cleanliness."""

    def test_rejects_nested_untracked_file(self):
        nested = self.repo / "tools" / "sub" / "untracked.tmp"
        nested.parent.mkdir(parents=True, exist_ok=True)
        nested.write_text("stray\n", encoding="utf-8")

        verdict = self.verify()
        self.assertIs(verdict["ok"], False)
        self.assertEqual(verdict["verdict"], "REJECT")
        self.assertIs(verdict["checks"]["worktree_clean"]["ok"], False)
        self.assertIn("tools/sub/untracked.tmp", verdict["checks"]["worktree_clean"]["dirty_paths"])

    def test_rejects_unstaged_tracked_modification(self):
        (self.repo / "tools" / "new_gate.py").write_text("OK = False\n", encoding="utf-8")
        verdict = self.verify()
        self.assertIs(verdict["ok"], False)
        self.assertEqual(verdict["verdict"], "REJECT")
        self.assertIs(verdict["checks"]["worktree_clean"]["ok"], False)

    def test_rejects_staged_uncommitted_change(self):
        (self.repo / "tools" / "staged_only.py").write_text("X = 1\n", encoding="utf-8")
        _git(self.repo, "add", "tools/staged_only.py")
        verdict = self.verify()
        self.assertIs(verdict["ok"], False)
        self.assertEqual(verdict["verdict"], "REJECT")
        self.assertIs(verdict["checks"]["worktree_clean"]["ok"], False)


class TestCheck3Scope(HandbackFixtureBase):
    """Check 3: committed diff paths against non-empty declared scope globs."""

    def test_rejects_empty_scope_even_when_diff_is_empty(self):
        _git(self.repo, "checkout", "-q", "main")
        env_on_main = self.make_envelope()
        verdict = self.verify(scope=[], receipt_envelope=env_on_main)
        self.assertIs(verdict["ok"], False)
        self.assertEqual(verdict["verdict"], "REJECT")
        self.assertIs(verdict["checks"]["scope"]["ok"], False)

    def test_rejects_missing_scope(self):
        hb = self.make_handback()
        hb.pop("scope")
        verdict = self.verify(handback=hb, scope=None)
        self.assertIs(verdict["ok"], False)
        self.assertEqual(verdict["verdict"], "REJECT")
        self.assertIs(verdict["checks"]["scope"]["ok"], False)

    def test_rejects_missing_dispatched_scope_even_when_handback_supplies_scope(self):
        hb = self.make_handback(scope=["**"])
        verdict = self.verify(handback=hb, scope=None)
        self.assertIs(verdict["ok"], False)
        self.assertEqual(verdict["verdict"], "REJECT")
        self.assertIs(verdict["checks"]["scope"]["ok"], False)

    def test_rejects_out_of_scope_diff_path(self):
        _commit_files(self.repo, {"outside/locked.txt": "tampered\n"}, "touch outside scope")
        verdict = self.verify(receipt_envelope=self.make_envelope())
        self.assertIs(verdict["ok"], False)
        self.assertEqual(verdict["verdict"], "REJECT")
        self.assertIs(verdict["checks"]["scope"]["ok"], False)
        self.assertIn("outside/locked.txt", verdict["checks"]["scope"]["out_of_scope"])

    def test_single_star_does_not_cross_directory_boundary_while_double_star_does(self):
        _commit_files(self.repo, {"tools/nested/helper.py": "H = 1\n"}, "nested tool file")
        env = self.make_envelope()

        narrow = self.verify(
            scope=["tools/*.py", "tests/test_*.py"],
            receipt_envelope=env,
        )
        self.assertEqual(narrow["verdict"], "REJECT")
        self.assertIn("tools/nested/helper.py", narrow["checks"]["scope"]["out_of_scope"])

        recursive = self.verify(
            scope=["tools/**/*.py", "tests/test_*.py"],
            receipt_envelope=env,
        )
        self.assertEqual(recursive["verdict"], "ACCEPT")

        subtree = self.verify(
            scope=["tools/**", "tests/**"],
            receipt_envelope=env,
        )
        self.assertEqual(subtree["verdict"], "ACCEPT")

    def test_normalizes_backslash_scope_globs(self):
        verdict = self.verify(
            scope=["tools\\*.py", "tests\\test_*.py"],
        )
        self.assertEqual(verdict["verdict"], "ACCEPT")

    def test_scope_kwarg_overrides_handback_scope_and_empty_override_fails_closed(self):
        narrow_override = self.verify(scope=["tools/*.py"])
        self.assertEqual(narrow_override["verdict"], "REJECT")
        self.assertIn("tests/test_new_gate.py", narrow_override["checks"]["scope"]["out_of_scope"])

        empty_override = self.verify(scope=[])
        self.assertEqual(empty_override["verdict"], "REJECT")
        self.assertIs(empty_override["checks"]["scope"]["ok"], False)

    def test_rejects_rename_from_outside_scope_into_scope(self):
        _git(self.repo, "mv", "outside/locked.txt", "tools/smuggled.py")
        _git(self.repo, "commit", "-q", "-m", "rename outside file into tools")
        verdict = self.verify(receipt_envelope=self.make_envelope())
        self.assertEqual(verdict["verdict"], "REJECT")
        self.assertIn("outside/locked.txt", verdict["checks"]["scope"]["out_of_scope"])

    def test_nul_delimited_git_paths_preserve_unicode_line_separators(self):
        in_scope_name = "tools/line\u2028break.py"
        _commit_files(self.repo, {in_scope_name: "OK = 1\n"}, "path with U+2028")
        verdict = self.verify(receipt_envelope=self.make_envelope())
        self.assertEqual(verdict["verdict"], "ACCEPT", verdict["reasons"])
        self.assertIs(verdict["checks"]["scope"]["ok"], True)
        self.assertIn(in_scope_name, verdict["checks"]["scope"]["diff_paths"])

        dirty_name = "tools/dirty\u2028file.tmp"
        (self.repo / dirty_name).write_text("stray\n", encoding="utf-8")
        dirty_verdict = self.verify(receipt_envelope=self.make_envelope())
        self.assertEqual(dirty_verdict["verdict"], "REJECT")
        self.assertIn(dirty_name, dirty_verdict["checks"]["worktree_clean"]["dirty_paths"])
        (self.repo / dirty_name).unlink()

        out_name = "outside/line\u2028break.txt"
        _commit_files(self.repo, {out_name: "out\n"}, "outside path with U+2028")
        out_verdict = self.verify(receipt_envelope=self.make_envelope())
        self.assertEqual(out_verdict["verdict"], "REJECT")
        self.assertIn(out_name, out_verdict["checks"]["scope"]["out_of_scope"])


class TestCheck4RecordedTests(HandbackFixtureBase):
    """Check 4: recorded test_run command and strict int exit_code == 0."""

    def test_rejects_missing_test_run(self):
        hb = self.make_handback()
        hb.pop("test_run")
        verdict = self.verify(handback=hb)
        self.assertEqual(verdict["verdict"], "REJECT")
        self.assertIs(verdict["checks"]["tests"]["ok"], False)

    def test_rejects_empty_or_whitespace_command(self):
        for bad_cmd in ("", "   ", None, 123):
            hb = self.make_handback(test_run={"command": bad_cmd, "exit_code": 0})
            verdict = self.verify(handback=hb)
            self.assertEqual(verdict["verdict"], "REJECT", f"command={bad_cmd!r} must reject")
            self.assertIs(verdict["checks"]["tests"]["ok"], False)

    def test_rejects_boolean_exit_codes_false_and_true(self):
        for bad_code in (False, True):
            hb = self.make_handback(
                test_run={"command": "python -m unittest", "exit_code": bad_code}
            )
            verdict = self.verify(handback=hb)
            self.assertEqual(verdict["verdict"], "REJECT", f"exit_code={bad_code!r} must reject")
            self.assertIs(verdict["checks"]["tests"]["ok"], False)

    def test_rejects_nonzero_or_non_int_exit_codes(self):
        for bad_code in (1, 2, -1, "0", None, 0.0):
            hb = self.make_handback(
                test_run={"command": "python -m unittest", "exit_code": bad_code}
            )
            verdict = self.verify(handback=hb)
            self.assertEqual(verdict["verdict"], "REJECT", f"exit_code={bad_code!r} must reject")
            self.assertIs(verdict["checks"]["tests"]["ok"], False)

    def test_binds_reported_command_and_result_to_signed_runner_parts(self):
        unattested_parts = [
            {"name": name, "exit_code": 0, "test_count": 4, "duration_s": 0.5}
            for name in REQUIRED_PARTS
        ]
        unattested = self.verify(receipt_envelope=self.make_envelope(parts=unattested_parts))
        self.assertIs(unattested["checks"]["receipt"]["ok"], True)
        self.assertEqual(unattested["verdict"], "REJECT")
        self.assertIs(unattested["checks"]["tests"]["ok"], False)

        failing_cmd = "python -m unittest tests.failing_suite -v"
        parts_with_fail = list(unattested_parts) + [
            {"name": "lane-suite", "command_sha256": rc.command_digest(failing_cmd), "exit_code": 1, "duration_s": 0.2}
        ]
        claimed_green = self.make_handback(test_run={"command": failing_cmd, "exit_code": 0})
        falsified = self.verify(
            handback=claimed_green,
            receipt_envelope=self.make_envelope(parts=parts_with_fail),
        )
        self.assertIs(falsified["checks"]["receipt"]["ok"], True)
        self.assertEqual(falsified["verdict"], "REJECT")
        self.assertIs(falsified["checks"]["tests"]["ok"], False)

        dup_cmd = "python -m unittest tests.test_new_gate -v"
        conflicting_parts = list(unattested_parts) + [
            {"name": "run-1", "command_sha256": rc.command_digest(dup_cmd), "exit_code": 0, "duration_s": 0.1},
            {"name": "run-2", "command_sha256": rc.command_digest(dup_cmd), "exit_code": 1, "duration_s": 0.1},
        ]
        conflicting = self.verify(
            handback=self.make_handback(test_run={"command": dup_cmd, "exit_code": 0}),
            receipt_envelope=self.make_envelope(parts=conflicting_parts),
        )
        self.assertEqual(conflicting["verdict"], "REJECT")
        self.assertIs(conflicting["checks"]["tests"]["ok"], False)


class TestCheck4CountClaims(HandbackFixtureBase):
    """Check 4 count claims and self-reported exit codes.

    A tests_run count is accepted only when the signed runner part with the same command carries
    an equal test_count. Every other count-like field has no signed binding and is REJECTED.
    """

    def _claim(self, **counts):
        return self.make_handback(
            test_run={"command": "python -m unittest tests.test_new_gate -v", "exit_code": 0, **counts}
        )

    def test_count_claim_without_receipt_is_rejected_as_unverified(self):
        for field, value in (("tests_run", 500), ("passed", 31), ("failed", 0), ("tests_run", "31")):
            verdict = self.verify(handback=self._claim(**{field: value}), receipt_envelope=None)
            tests = verdict["checks"]["tests"]
            self.assertEqual(verdict["verdict"], "REJECT", f"{field}={value!r}")
            self.assertIs(tests["ok"], False)
            self.assertTrue(
                any(f"test_run.{field}" in r and "unverified count" in r for r in tests["reasons"]),
                tests["reasons"],
            )

    def test_count_claim_disagreeing_with_receipt_is_rejected(self):
        # The fixture's signed part for this command carries test_count 4.
        verdict = self.verify(handback=self._claim(tests_run=500))
        tests = verdict["checks"]["tests"]
        self.assertEqual(verdict["verdict"], "REJECT")
        self.assertIs(tests["ok"], False)
        self.assertTrue(
            any("test_run.tests_run" in r and "count disagrees with receipt" in r for r in tests["reasons"]),
            tests["reasons"],
        )

    def test_count_claim_matching_signed_part_is_accepted(self):
        verdict = self.verify(handback=self._claim(tests_run=4))
        tests = verdict["checks"]["tests"]
        self.assertEqual(verdict["verdict"], "ACCEPT", verdict["reasons"])
        self.assertIs(tests["ok"], True)
        self.assertEqual(tests["status"], "PASS")

    def test_non_tests_run_count_field_is_rejected_even_when_it_matches(self):
        verdict = self.verify(handback=self._claim(passed=4))
        tests = verdict["checks"]["tests"]
        self.assertEqual(verdict["verdict"], "REJECT")
        self.assertIs(tests["ok"], False)
        self.assertTrue(
            any("test_run.passed" in r and "unverified count" in r for r in tests["reasons"]),
            tests["reasons"],
        )

    def test_count_verdicts_are_deterministic(self):
        envelope = self.make_envelope()
        cases = [
            self._claim(tests_run=500),
            self._claim(tests_run=8),
            self._claim(tests_run=500, passed=31),
            self.make_handback(),
        ]
        for hb in cases:
            for env in (envelope, None):
                first = self.verify(handback=hb, receipt_envelope=env)
                second = self.verify(handback=hb, receipt_envelope=env)
                self.assertEqual(first, second)
                self.assertEqual(vh.exit_code_for_verdict(first), vh.exit_code_for_verdict(second))

    def test_exit_code_without_signed_receipt_is_not_accepted(self):
        verdict = self.verify(handback=self.make_handback(), receipt_envelope=None)
        tests = verdict["checks"]["tests"]
        self.assertEqual(verdict["verdict"], "REJECT")
        self.assertIs(tests["ok"], False)
        self.assertTrue(any("cannot attest test_run" in r for r in tests["reasons"]), tests["reasons"])

    def test_tests_check_passes_only_with_signed_runner_part_for_reported_command(self):
        tests = self.verify()["checks"]["tests"]
        self.assertEqual(tests["status"], "PASS")
        self.assertEqual(tests["command"], "python -m unittest tests.test_new_gate -v")
        self.assertEqual(tests["exit_code"], 0)


class TestSignedCountsNotesAndVersion(HandbackFixtureBase):
    """Signed count range, zero-test note, sum-versus-max, nonzero verify code, receipt version."""

    def _claim(self, **counts):
        return self.make_handback(test_run={"command": TEST_COMMAND, "exit_code": 0, **counts})

    def _two_parts(self, first, second):
        return self.make_envelope(
            parts=[
                {"name": "py-shard-0", "command_sha256": rc.command_digest(TEST_COMMAND), "exit_code": 0, "test_count": first, "duration_s": 0.5},
                {"name": "py-shard-1", "command_sha256": rc.command_digest(TEST_COMMAND), "exit_code": 0, "test_count": second, "duration_s": 0.5},
            ]
        )

    def test_claim_equal_to_sum_of_same_command_parts_is_accepted(self):
        verdict = self.verify(handback=self._claim(tests_run=7), receipt_envelope=self._two_parts(3, 4))
        self.assertEqual(verdict["verdict"], "ACCEPT", verdict["reasons"])

    def test_claim_equal_to_max_part_but_not_sum_is_rejected(self):
        verdict = self.verify(handback=self._claim(tests_run=4), receipt_envelope=self._two_parts(3, 4))
        self.assertEqual(verdict["verdict"], "REJECT")
        reasons = verdict["checks"]["tests"]["reasons"]
        self.assertTrue(any("count disagrees with receipt" in r for r in reasons), reasons)

    def test_negative_signed_test_counts_are_rejected_naming_the_part(self):
        verdict = self.verify(handback=self._claim(tests_run=-31), receipt_envelope=self._two_parts(-10, -21))
        self.assertEqual(verdict["verdict"], "REJECT")
        reasons = verdict["checks"]["tests"]["reasons"]
        self.assertTrue(any("py-shard-0" in r and "invalid test_count -10" in r for r in reasons), reasons)

    def test_bool_and_float_signed_test_counts_are_rejected_naming_the_part(self):
        for bad in (True, 2.5):
            verdict = self.verify(handback=self._claim(tests_run=4), receipt_envelope=self._two_parts(bad, 4))
            self.assertEqual(verdict["verdict"], "REJECT", repr(bad))
            reasons = verdict["checks"]["tests"]["reasons"]
            self.assertTrue(any("py-shard-0" in r and "invalid test_count" in r for r in reasons), reasons)

    def test_zero_test_claim_against_zero_signed_total_is_accepted_with_visible_note(self):
        verdict = self.verify(handback=self._claim(tests_run=0), receipt_envelope=self._two_parts(0, 0))
        self.assertEqual(verdict["verdict"], "ACCEPT", verdict["reasons"])
        self.assertTrue(any("zero tests ran" in r for r in verdict["reasons"]), verdict["reasons"])

    def test_nonzero_verify_code_without_reasons_still_rejects_receipt(self):
        with patch.object(vh.verify_receipt, "verify", return_value=(1, [])):
            verdict = self.verify()
        self.assertEqual(verdict["verdict"], "REJECT")
        self.assertIs(verdict["checks"]["receipt"]["ok"], False)
        self.assertIn("receipt: verification failed", verdict["checks"]["receipt"]["reasons"])

    def test_schema_version_1_receipt_still_verifies_but_cannot_attest_command_or_counts(self):
        old = self.make_envelope(schema_version=1)
        verdict = self.verify(handback=self._claim(tests_run=4), receipt_envelope=old)
        self.assertIs(verdict["checks"]["receipt"]["ok"], True, verdict["checks"]["receipt"]["reasons"])
        self.assertEqual(verdict["verdict"], "REJECT")
        reasons = verdict["checks"]["tests"]["reasons"]
        self.assertTrue(any("predates command binding" in r for r in reasons), reasons)


class TestFailClosedErrors(HandbackFixtureBase):
    """Exit-2 ERROR conditions: malformed inputs, unreadable repos, and git errors."""

    def test_non_dict_handback_returns_error(self):
        for bad_input in (None, [], "string", 42):
            verdict = self.verify(handback=bad_input)
            self.assertEqual(verdict["verdict"], "ERROR")
            self.assertIs(verdict["ok"], False)
            self.assertEqual(vh.exit_code_for_verdict(verdict), 2)

    def test_missing_or_non_git_repo_returns_error(self):
        absent = self.tmp_path / "does_not_exist"
        verdict_absent = self.verify(repo=absent)
        self.assertEqual(verdict_absent["verdict"], "ERROR")
        self.assertIs(verdict_absent["ok"], False)

        plain_dir = self.tmp_path / "plain_dir"
        plain_dir.mkdir()
        verdict_plain = self.verify(repo=plain_dir)
        self.assertEqual(verdict_plain["verdict"], "ERROR")
        self.assertIs(verdict_plain["ok"], False)

    def test_unresolvable_base_ref_or_main_ref_returns_error(self):
        bad_base = self.verify(base_ref="origin/no-such-branch")
        self.assertEqual(bad_base["verdict"], "ERROR")
        self.assertIs(bad_base["ok"], False)

        bad_main = self.verify(main_ref="origin/no-such-branch")
        self.assertEqual(bad_main["verdict"], "ERROR")
        self.assertIs(bad_main["ok"], False)

    def test_missing_key_material_and_malformed_envelope_return_error(self):
        no_key = self.verify(pubkey_path=self.tmp_path / "missing_pubkey.pub")
        self.assertEqual(no_key["verdict"], "ERROR")
        self.assertIs(no_key["ok"], False)

        signed_env = self.make_envelope()
        with patch.object(vh.receipt_common, "ed25519_available", return_value=False):
            no_crypto = self.verify(receipt_envelope=signed_env)
        self.assertEqual(no_crypto["verdict"], "ERROR")
        self.assertIs(no_crypto["ok"], False)

        bad_env = self.verify(receipt_envelope={"not_a_receipt": 1})
        self.assertEqual(bad_env["verdict"], "ERROR")
        self.assertIs(bad_env["ok"], False)

    def test_malformed_nul_paths_return_typed_error_verdict(self):
        script = TOOLS_DIR / "verify_handback.py"
        proc = subprocess.run(
            [sys.executable, "-B", str(script), "--json", "--handback", "-"],
            input=json.dumps({"repo": "invalid\x00path"}),
            cwd=str(self.tmp_path),
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        self.assertEqual(proc.returncode, 2, proc.stderr)
        cli_payload = json.loads(proc.stdout)
        self.assertEqual(cli_payload["verdict"], "ERROR")
        self.assertIs(cli_payload["ok"], False)

        for kwargs in (
            {"repo": "invalid\x00path"},
            {"handback": self.make_handback(receipt="invalid\x00receipt.json"), "receipt_envelope": None},
            {"pubkey_path": "invalid\x00pubkey.pub"},
            {"keyring": "invalid\x00keyring"},
        ):
            verdict = self.verify(**kwargs)
            self.assertEqual(verdict["verdict"], "ERROR", f"expected ERROR for {kwargs!r}")
            self.assertEqual(vh.exit_code_for_verdict(verdict), 2)

        hb_file = self.tmp_path / "valid_hb.json"
        hb_file.write_text(json.dumps(self.make_handback()), encoding="utf-8")
        for bad_argv in (
            ["--handback", "invalid\x00handback.json", "--json"],
            ["--handback", str(hb_file), "--receipt", "invalid\x00receipt.json", "--json"],
        ):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc_code = vh.main(bad_argv, environ={})
            self.assertEqual(rc_code, 2)
            self.assertEqual(json.loads(buf.getvalue())["verdict"], "ERROR")


class TestCli(HandbackFixtureBase):
    """CLI end-to-end tests via both main() and subprocess invocation."""

    def _write_json(self, name: str, data: dict) -> Path:
        path = self.tmp_path / name
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def test_cli_accept_reject_and_error_via_subprocess(self):
        hb_path = self._write_json("handback.json", self.make_handback())
        rc_path = self._write_json("receipt.json", self.make_envelope())
        script = TOOLS_DIR / "verify_handback.py"
        env = dict(os.environ)

        accept_proc = subprocess.run(
            [
                sys.executable,
                str(script),
                "--handback",
                str(hb_path),
                "--receipt",
                str(rc_path),
                "--repo",
                str(self.repo),
                "--event-store",
                str(self.store_dir),
                "--pubkey",
                str(self.pubkey_path),
                "--scope",
                ",".join(DISPATCHED_SCOPE),
                "--required",
                ",".join(REQUIRED_PARTS),
                "--json",
            ],
            cwd=str(self.tmp_path),
            env=env,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        self.assertEqual(accept_proc.returncode, 0, accept_proc.stderr)
        accept_payload = json.loads(accept_proc.stdout)
        self.assertEqual(accept_payload["verdict"], "ACCEPT")
        self.assertIs(accept_payload["ok"], True)

        reject_proc = subprocess.run(
            [
                sys.executable,
                str(script),
                "--handback",
                str(hb_path),
                "--receipt",
                str(rc_path),
                "--repo",
                str(self.repo),
                "--event-store",
                str(self.store_dir),
                "--pubkey",
                str(self.pubkey_path),
                "--scope",
                "tools/*.py",
                "--required",
                ",".join(REQUIRED_PARTS),
                "--json",
            ],
            cwd=str(self.tmp_path),
            env=env,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        self.assertEqual(reject_proc.returncode, 1, reject_proc.stderr)
        reject_payload = json.loads(reject_proc.stdout)
        self.assertEqual(reject_payload["verdict"], "REJECT")
        self.assertIs(reject_payload["ok"], False)

        bad_hb_path = self.tmp_path / "broken.json"
        bad_hb_path.write_text("{not valid json", encoding="utf-8")
        error_proc = subprocess.run(
            [
                sys.executable,
                str(script),
                "--handback",
                str(bad_hb_path),
                "--repo",
                str(self.repo),
                "--json",
            ],
            cwd=str(self.tmp_path),
            env=env,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        self.assertEqual(error_proc.returncode, 2)
        error_payload = json.loads(error_proc.stdout)
        self.assertEqual(error_payload["verdict"], "ERROR")
        self.assertIs(error_payload["ok"], False)

    def test_cli_reads_handback_from_stdin(self):
        hb_with_receipt = self.make_handback(receipt=self.make_envelope())
        script = TOOLS_DIR / "verify_handback.py"
        env = dict(os.environ)
        env["AESOP_EVENT_STORE"] = str(self.store_dir)

        proc = subprocess.run(
            [
                sys.executable,
                str(script),
                "--handback",
                "-",
                "--repo",
                str(self.repo),
                "--pubkey",
                str(self.pubkey_path),
                "--scope",
                ",".join(DISPATCHED_SCOPE),
                "--required",
                ",".join(REQUIRED_PARTS),
                "--json",
            ],
            input=json.dumps(hb_with_receipt),
            cwd=str(self.tmp_path),
            env=env,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["verdict"], "ACCEPT")

    def test_main_missing_handback_argument_exits_2(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = vh.main(["--repo", str(self.repo), "--json"], environ={})
        self.assertEqual(code, 2)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["verdict"], "ERROR")


class TestCheck5EventChain(HandbackFixtureBase):
    """Check 5: hash-chained event store verification (ERROR on missing/unreadable, REJECT on broken)."""

    def _make_populated_store(self, name="chain-store") -> tuple[Path, Store]:
        store_dir = self.tmp_path / name
        store_dir.mkdir(parents=True, exist_ok=True)
        (store_dir / "store.json").write_text(
            json.dumps({"project": "aesop", "schema": 2}), encoding="utf-8"
        )
        st = Store(store_dir)
        st.append("dispatch", "orchestrator", "dispatched handback-verifier", refs={"lane": "handback-verifier"})
        return store_dir, st

    def test_missing_or_unreadable_event_chain_returns_error(self):
        store_dir, _ = self._make_populated_store()
        missing = self.verify(event_store=None)
        self.assertEqual(missing["verdict"], "ERROR")
        self.assertEqual(vh.exit_code_for_verdict(missing), 2)

        worker_spoof = self.verify(
            handback=self.make_handback(event_store=str(store_dir)),
            event_store=None,
        )
        self.assertEqual(worker_spoof["verdict"], "ERROR")

        empty_dir = self.tmp_path / "empty-store"
        empty_dir.mkdir()
        (empty_dir / "store.json").write_text('{"project":"aesop","schema":2}', encoding="utf-8")
        empty_verdict = self.verify(event_store=empty_dir)
        self.assertEqual(empty_verdict["verdict"], "ERROR")

        for bad_store in (
            self.tmp_path / "no-such-store",
            "invalid\x00store",
            123,
        ):
            bad_verdict = self.verify(event_store=bad_store)
            self.assertEqual(bad_verdict["verdict"], "ERROR")

    def test_tampered_event_chain_or_head_returns_reject(self):
        store_dir, st = self._make_populated_store()
        st.append("note", "worker", "running tests", refs={"lane": "handback-verifier"})
        day_file = st.day_files()[0]
        original = day_file.read_bytes()
        day_file.write_bytes(original.replace(b"dispatched", b"tampered!!", 1))

        verdict = self.verify(event_store=store_dir)
        self.assertIs(verdict["checks"]["receipt"]["ok"], True)
        self.assertEqual(verdict["verdict"], "REJECT")
        self.assertIs(verdict["checks"]["event_chain"]["ok"], False)
        self.assertEqual(verdict["checks"]["event_chain"]["status"], "FAIL")
        self.assertTrue(any("prev mismatch" in r for r in verdict["reasons"]), verdict["reasons"])

        day_file.write_bytes(original)
        meta_path = store_dir / "store.json"
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        meta["head"] = "0" * 64
        meta_path.write_text(json.dumps(meta), encoding="utf-8")
        head_verdict = self.verify(event_store=store_dir)
        self.assertEqual(head_verdict["verdict"], "REJECT")
        self.assertIs(head_verdict["checks"]["event_chain"]["ok"], False)


class TestAcceptanceContractAudit(HandbackFixtureBase):
    """Rebuild reviewer acceptance-contract audit and cross-lane replay checks."""

    def test_acceptance_fixture_enforces_ed25519_chain_scope_and_signed_test_evidence(self):
        observation = {}

        def profile(frame, event, value):
            name = frame.f_code.co_name
            source = Path(frame.f_code.co_filename).name
            if source == "verify_handback.py" and name == "verify_handback" and event in ("call", "return"):
                if event == "call":
                    observation["dispatch_scope"] = frame.f_locals.get("scope")
                    observation["event_store"] = frame.f_locals.get("event_store")
                elif value is not None:
                    observation["checks"] = list(value["checks"])
                    observation["verdict"] = value["verdict"]
                    observation["chain_check"] = value["checks"].get("event_chain")
            if event == "call" and source == "verify_receipt.py" and name == "verify":
                envelope = frame.f_locals["envelope"]
                observation["scheme"] = envelope["sig"]["scheme"]
                observation["signed_parts"] = envelope["receipt"]["parts"]
            if event == "return" and source == "verify_handback.py" and name == "_check_recorded_tests":
                observation["result"] = value[0]

        case = TestVerifyHandbackAccept("test_accepts_when_all_four_checks_pass")
        stream = io.StringIO()
        sys.setprofile(profile)
        try:
            run = unittest.TextTestRunner(stream=stream).run(case)
        finally:
            sys.setprofile(None)
        self.assertTrue(run.wasSuccessful(), stream.getvalue())
        self.assertEqual(observation.get("verdict"), "ACCEPT")
        self.assertEqual(observation.get("scheme"), "ed25519")
        self.assertIsNotNone(observation.get("dispatch_scope"))
        self.assertIsNotNone(observation.get("event_store"))
        self.assertTrue(any("chain" in field for field in observation.get("checks", [])))
        self.assertIs(observation["chain_check"]["ok"], True)
        cmd = observation["result"]["command"]
        self.assertTrue(
            any(
                part.get("command_sha256") == rc.command_digest(cmd) and part.get("exit_code") == 0
                for part in observation["signed_parts"]
            )
        )

    def test_cross_lane_receipt_replay_is_rejected(self):
        other_wt = self.tmp_path / "other_wt"
        _git(self.repo, "worktree", "add", "-q", "-b", "feat/other-lane", str(other_wt), "origin/main")
        self.addCleanup(lambda: subprocess.run(["git", "-C", str(self.repo), "worktree", "remove", "--force", str(other_wt)], capture_output=True, encoding="utf-8", errors="replace"))
        _commit_files(other_wt, {"tools/other.py": "X = 2\n"}, "other lane commit")
        with patch.dict(os.environ, {**HANDBACK_ACTOR_ENV, "AESOP_LANE": "other-lane"}):
            other_receipt = emit.build_receipt(
                other_wt, _good_parts(), skipped=[], slug="owner/repo", main_ref="origin/main", profile="full"
            )
        other_sig = rc.sign(
            rc.canonical_json(other_receipt), scheme="ed25519", private_key_path=self.privkey_path
        )
        replayed = self.verify(receipt_envelope={"receipt": other_receipt, "sig": other_sig})
        self.assertEqual(replayed["verdict"], "REJECT")
        self.assertIs(replayed["checks"]["receipt"]["ok"], False)

        lane_mismatch_env = self.make_envelope(lane="other-lane")
        mismatch = self.verify(receipt_envelope=lane_mismatch_env)
        self.assertEqual(mismatch["verdict"], "REJECT")
        self.assertIs(mismatch["checks"]["receipt"]["ok"], False)


if __name__ == "__main__":
    unittest.main()
