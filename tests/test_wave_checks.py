"""Standalone deterministic wave check facts, CLI, and ACR P1 regression tests."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from driver.wave_checks import batch_self_checks, git_facts, owner_paths, repo_head, run_item_gate, shard_facts

REPO_ROOT = Path(__file__).resolve().parent.parent
WAVE_CHECKS_SCRIPT = str(REPO_ROOT / "driver" / "wave_checks.py")


class WaveChecksTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = self.root / "work"
        self.repo.mkdir()

    def _git(self, repo, *args):
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        return subprocess.check_output(
            ["git", *args], cwd=repo, env=env, encoding="utf-8", errors="replace", timeout=20
        ).strip()

    def _init_repo(self, repo):
        repo.mkdir(exist_ok=True)
        self._git(repo, "init", "-b", "fixture")
        self._git(repo, "config", "user.name", "Fixture")
        self._git(repo, "config", "user.email", "fixture@example.invalid")
        self._git(repo, "commit", "--allow-empty", "-m", "baseline")
        return self._git(repo, "rev-parse", "HEAD")

    def test_git_facts_and_repo_head_scrub_inherited_git_env(self):
        base = self._init_repo(self.repo)
        (self.repo / "one.txt").write_text("a\n", encoding="utf-8")
        (self.repo / "two words.txt").write_text("b\n", encoding="utf-8")
        self._git(self.repo, "add", "one.txt", "two words.txt")
        self._git(self.repo, "commit", "-m", "add two files")
        head = self._git(self.repo, "rev-parse", "HEAD")
        # Decoy repo whose GIT_DIR/GIT_WORK_TREE/GIT_INDEX_FILE would hijack git -C
        decoy = self.root / "decoy"
        decoy_head = self._init_repo(decoy)
        self.assertNotEqual(decoy_head, head)
        poisoned = {"GIT_DIR": str(decoy / ".git"), "GIT_WORK_TREE": str(decoy), "GIT_INDEX_FILE": str(decoy / ".git" / "index")}
        with patch.dict(os.environ, poisoned):
            self.assertEqual(repo_head(self.repo), head)
            facts = git_facts(self.repo, base, head)
        self.assertEqual(facts, {"base": base, "sha": head, "fileCount": 2, "newCommitCount": 1, "oneCommit": True})
        self._git(self.repo, "commit", "--allow-empty", "-m", "second")
        later = git_facts(self.repo, base, self._git(self.repo, "rev-parse", "HEAD"))
        self.assertEqual((later["fileCount"], later["newCommitCount"], later["oneCommit"]), (0, 2, False))

    def test_singular_integration_cmd_failure_without_owners_returns_exit_1_not_keyerror(self):
        manifest = {
            "workDir": str(self.repo),
            "items": [{"slug": "one", "selfCheckCmd": 'python -c "pass"', "filesWritten": [], "ownsFiles": ["tests/test_ex.py"]}],
            "integrationCmd": "python -c \"import sys; print('FAILED tests/test_ex.py::test_a'); sys.exit(1)\"",
        }
        res = batch_self_checks(manifest)
        self.assertFalse(res["integration"]["green"])
        self.assertEqual(res["integration"]["exitCode"], 1)
        self.assertEqual(res["integration"]["failingItems"], ["one"])
        manifest_path = self.root / "manifest.json"
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        proc = subprocess.run(
            [sys.executable, WAVE_CHECKS_SCRIPT, "self", "--manifest", str(manifest_path)],
            capture_output=True, encoding="utf-8", errors="replace", timeout=20,
        )
        self.assertEqual(proc.returncode, 1, proc.stderr)
        parsed = json.loads(proc.stdout)
        self.assertFalse(parsed["integration"]["green"])

    def test_batch_keeps_shard_and_item_receipts_independent(self):
        tools_dir = self.repo / "tools"
        tools_dir.mkdir()
        runner = tools_dir / "ci_shard_runner.py"
        packet = {
            "workDir": str(self.repo),
            "items": [{"slug": "one", "selfCheckCmd": 'python -c "pass"', "filesWritten": []}],
            "owners": [{"slug": "another", "ownsFiles": ["tests/test_example.py"]}],
            "integrationCmd": "python tools/ci_shard_runner.py 0 1",
        }
        for expected, green in [(2, True), (3, False)]:
            runner.write_text(
                "print('FAILED tests/test_example.py::test_example')\n"
                f"print('AESOP_SHARD_COUNT mode=unittest expected={expected} ran=1 skipped=1')\n",
                encoding="utf-8",
            )
            with patch.dict(os.environ):
                os.environ.pop("PYTEST_TIMEOUT", None)
                batch = batch_self_checks(packet)
                multi = {k: v for k, v in packet.items() if k != "integrationCmd"}
                multi["integrationCmds"] = ['python -c "pass"', packet["integrationCmd"]]
                rows = batch_self_checks(multi)["integrations"]
            self.assertEqual(rows[1], {"index": 1, "command": packet["integrationCmd"], **batch["integration"]})
            self.assertEqual((rows[0]["green"], rows[0]["passed"], rows[0]["failed"]), (True, None, None))
            suite = batch["integration"]
            self.assertEqual((suite["green"], suite["exitCode"]), (green, 0))
            self.assertEqual(suite["failingItems"], [] if green else ["another"])

    def test_shard_gate_and_owner_boundaries(self):
        line = "AESOP_SHARD_COUNT mode=pytest expected=3 ran=2 skipped=1"
        with self.assertRaises(ValueError):
            shard_facts(line, 0, "pytest", True)
        for log, rc, mode, expected in [(line, 3, "pytest", 3), (line, 0, "unittest", 3), (line, 0, "pytest", 2), (line + "\nlate", 0, "pytest", 3)]:
            self.assertFalse(shard_facts(log, rc, mode, expected)["green"])
        fake_driver = SimpleNamespace(run_command=lambda cmd, cwd=None: SimpleNamespace(stdout=line, exit_code=0))
        _res, facts = run_item_gate(fake_driver, {"testCmd": "python x.py", "shardMode": "pytest", "expectedTests": 3}, str(self.repo))
        self.assertTrue(facts["green"])
        log = "src/lib.py:7: ValueError\nFAILED tests/common.py::test_value"
        items = [{"slug": "a", "ownsFiles": ["src/lib.py", "tests/common.py"]}, {"slug": "b", "ownsFiles": ["tests/common.py"]}]
        self.assertEqual(owner_paths(log, items), ["a"])
        self.assertEqual(owner_paths(log.splitlines()[-1], items), [])
        self.assertEqual(owner_paths(log + "\nFAILED tests/other.py::test_two", items), [])

    def test_postbuild_validation_exit_blank_integration_and_owners_cli(self):
        base = {"workDir": str(self.repo), "items": [{"slug": "one", "selfCheckCmd": 'python -c "pass"', "filesWritten": []}]}
        for bad in ({"integrationCmd": ""}, {"integrationCmd": "   "}, {"integrationCmd": None},
                    {"postBuild": {"cmd": 'python -c "pass"', "afterItems": ["typo"]}},
                    {"postBuild": {"cmd": "", "afterItems": ["one"]}}, {"postBuild": {"cmd": 'python -c "pass"', "afterItems": []}}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                batch_self_checks({**base, **bad})
        mp = self.root / "pb.json"
        mp.write_text(json.dumps({**base, "postBuild": {"cmd": 'python -c "import sys; sys.exit(3)"', "afterItems": ["one"]}}), encoding="utf-8")
        proc = subprocess.run([sys.executable, WAVE_CHECKS_SCRIPT, "self", "--manifest", str(mp)], capture_output=True, encoding="utf-8", errors="replace", timeout=20)
        self.assertEqual((proc.returncode, json.loads(proc.stdout)["postBuildExit"]), (1, 3), proc.stderr)
        lp, omp = self.root / "f.log", self.root / "o.json"
        lp.write_text("FAILED tests/x.py::test_a\n", encoding="utf-8")
        omp.write_text(json.dumps({**base, "owners": [{"slug": "own1", "ownsFiles": ["tests/x.py"]}]}), encoding="utf-8")
        op = subprocess.run([sys.executable, WAVE_CHECKS_SCRIPT, "owners", "--log", str(lp), "--manifest", str(omp)], capture_output=True, encoding="utf-8", errors="replace", timeout=20)
        self.assertEqual((op.returncode, json.loads(op.stdout)["failingItems"]), (0, ["own1"]), op.stderr)


if __name__ == "__main__":
    unittest.main()
