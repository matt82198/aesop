"""Wave facts at the public wave entry point, with real processes and local Git."""
import os
import subprocess
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from tests.test_wave_loop_cli import FakeDriver, wave_loop_mod, WorkerResult
from driver.claude_code_driver import ClaudeCodeDriver
from driver.wave_checks import batch_self_checks, git_facts, owner_paths, shard_facts


class FixtureWorker(FakeDriver):
    def __init__(self):
        super().__init__()
        self.commands = ClaudeCodeDriver(timeout_s=20)

    def probe_capabilities(self):
        return replace(super().probe_capabilities(), worker_filesystem_access=False)

    def dispatch_worker(self, request):
        self.dispatch_count += 1
        files = [{"path": path, "contents": "built\n"} for path in request.owned_files]
        for f in files:
            (Path(request.workdir) / f["path"]).write_text(f["contents"], encoding="utf-8")
        return WorkerResult(worker_id="fixture", ok=True, files_written=request.owned_files,
                            structured={"done": True, "summary": "fixture output", "files": files})

    def run_command(self, command, cwd=None, shell=None):
        return self.commands.run_command(command, cwd, shell)


class WaveFactsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = self.root / "work"
        self.repo.mkdir()
        self.driver = FixtureWorker()

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.repo, encoding="utf-8", timeout=20).strip()

    def wave(self, record, ship=False, expected=3):
        # A child process supplies the runner-shape boundary, independently of the worker.
        (self.repo / "fixture.py").write_text("print(" + repr(record) + ")\n", encoding="utf-8")
        item = {"slug": "one", "ownsFiles": ["one.txt","two words.txt"], "prompt": "Write the output files.",
                "repo": str(self.repo), "workDir": str(self.repo), "testCmd": "python fixture.py",
                "shardMode": "unittest", "expectedTests": expected}
        manifest = {"items": [item], "pre_dispatch_repro_enabled": False}
        with patch.dict(os.environ, {"AESOP_STATE_ROOT": str(self.root / "state")}):
            result = wave_loop_mod.run_wave(self.driver, manifest, state_dir=str(self.root/"state"),
                                            git={"expectTopLevel": str(self.repo)} if ship else None)
        return wave_loop_mod.result_to_report(result)

    def _init_repo(self):
        self.git("init", "-b", "fixture")
        self.git("config", "user.name", "Fixture")
        self.git("config", "user.email", "fixture@example.invalid")
        self.git("commit", "--allow-empty", "-m", "baseline")

    def test_build_verify_ship(self):
        self._init_repo()
        base = self.git("rev-parse", "HEAD")
        remote = self.root / "remote.git"
        self.git("init", "--bare", str(remote))
        self.git("remote", "add", "origin", str(remote))
        self.git("push", "-u", "origin", "fixture")
        report = self.wave("AESOP_SHARD_COUNT mode=unittest expected=3 ran=2 skipped=1", ship=True)
        self.assertEqual(report["integration"], {"green":True,"passed":2,"skipped":1,"failed":0}, report)
        self.assertEqual(self.driver.dispatch_count, 1)
        facts = report["built"][0]["shard"]
        self.assertEqual((facts["passed"], facts["skipped"], facts["failed"]), (2,1,0))
        head = self.git("rev-parse","HEAD")
        self.assertEqual(self.git("ls-remote","origin","refs/heads/fixture").split()[0], head)
        self.assertEqual(report["shipped_repos"][0]["gitFacts"], {"base":base,"sha":head,"fileCount":2,"newCommitCount":1,"oneCommit":True})
        self.git("commit","--allow-empty","-m","second")
        later = git_facts(self.repo,base,self.git("rev-parse","HEAD"))
        self.assertEqual((later["fileCount"],later["newCommitCount"],later["oneCommit"]),(0,2,False))

    def test_zero_exit_with_incomplete_shard_stays_red(self):
        result = self.wave("AESOP_SHARD_COUNT mode=unittest expected=3 ran=1 skipped=0")
        self.assertFalse(result["integration"]["green"], result)
        self.assertEqual(result["built"][0]["testExit"], 0)
        self.assertIsNone(result["built"][0]["shard"]["passed"])
        self.assertEqual(result["integration"], {"green":False,"passed":None,"skipped":None,"failed":None})

    def test_native_wave_attributes_self_checks_after_build(self):
        (self.repo / "probe.py").write_text(
            "import sys\nfrom pathlib import Path\n"
            "if sys.argv[1] == 'absent': Path('absent.txt').unlink(missing_ok=True)\n"
            "raise SystemExit(7 if sys.argv[1] == 'seven' else 0)\n", encoding="utf-8")
        slugs = ["seven", "absent", "control"]
        items = [{"slug": slug, "ownsFiles": [slug + ".txt"], "prompt": "Write the file.",
                  "repo": str(self.repo), "workDir": str(self.repo),
                  "testCmd": 'python -c "pass"', "selfCheckCmd": "python probe.py " + slug}
                 for slug in slugs]
        with patch.dict(os.environ, {"AESOP_STATE_ROOT": str(self.root / "state")}):
            result = wave_loop_mod.run_wave(
                self.driver, {"items": items, "pre_dispatch_repro_enabled": False})
        report = wave_loop_mod.result_to_report(result)
        self.assertFalse(report["integration"]["green"])
        by_slug = {item["slug"]: item for item in report["built"]}
        for slug, code, missing, passed in [("seven", 7, [], False),
                                            ("absent", 0, ["absent.txt"], False),
                                            ("control", 0, [], True)]:
            with self.subTest(slug=slug):
                self.assertEqual(by_slug[slug]["verified"], passed)
                self.assertEqual(by_slug[slug]["selfCheck"],
                                 {"exitCode": code, "missingFiles": missing, "error": None, "passed": passed})
        self.assertEqual(by_slug["control"]["repairs"], 0)

    def test_batch_keeps_shard_and_item_receipts_independent(self):
        tools_dir = self.repo / "tools"
        tools_dir.mkdir()
        runner = tools_dir / "ci_shard_runner.py"
        packet = {"workDir": str(self.repo),
                  "items": [{"slug": "one", "selfCheckCmd": 'python -c "pass"', "filesWritten": []}],
                  "owners": [{"slug": "another", "ownsFiles": ["tests/test_example.py"]}],
                  "integrationCmd": "python tools/ci_shard_runner.py 0 1"}
        for expected, green in [(2, True), (3, False)]:
            runner.write_text(
                "print('FAILED tests/test_example.py::test_example')\n"
                f"print('AESOP_SHARD_COUNT mode=unittest expected={expected} ran=1 skipped=1')\n",
                encoding="utf-8")
            with patch.dict(os.environ):
                os.environ.pop("PYTEST_TIMEOUT", None)
                batch = batch_self_checks(packet)
                multi = {k: v for k, v in packet.items() if k != "integrationCmd"}
                multi["integrationCmds"] = ['python -c "pass"', packet["integrationCmd"]]
                rows = batch_self_checks(multi)["integrations"]
            self.assertEqual(rows[1], {"index": 1, "command": packet["integrationCmd"], **batch["integration"]})
            self.assertEqual((rows[0]["green"], rows[0]["passed"], rows[0]["failed"]), (True, None, None))
            self.assertEqual(batch["checks"]["one"]["exitCode"], 0)
            suite = batch["integration"]
            self.assertEqual((suite["green"], suite["exitCode"]), (green, 0))
            self.assertEqual(suite["failingItems"], [] if green else ["another"])
            self.assertEqual(suite["passed"], 1 if green else None)
            self.assertEqual(suite["skipped"], 1 if green else None)

    def test_failed_repair_preserves_observed_missing_file(self):
        missing = {"passed": False, "exitCode": 0, "missingFiles": ["lost.txt"], "error": None}
        built = {"verified": False, "filesWritten": [], "error": "repair could not read lost.txt",
                 "selfCheck": missing}
        wave_loop_mod._check_built_item({"selfCheckCmd": "unused"}, built, self.driver, ["lost.txt"])
        self.assertEqual(built["selfCheck"], missing)
        self.assertEqual(built["filesWritten"], ["lost.txt"])
        self.assertEqual(built["error"], "repair could not read lost.txt")

    def test_grader_boundaries(self):
        line = "AESOP_SHARD_COUNT mode=pytest expected=3 ran=2 skipped=1"
        with self.assertRaises(ValueError):
            shard_facts(line, 0, "pytest", True)
        for log, rc, mode, expected in [(line,3,"pytest",3),(line,0,"unittest",3),
                                         (line,0,"pytest",2),(line+"\nlate",0,"pytest",3)]:
            self.assertFalse(shard_facts(log,rc,mode,expected)["green"])

    def test_owner_requires_unique_path_and_single_failure(self):
        log = "src/lib.py:7: ValueError\nFAILED tests/common.py::test_value"
        items = [{"slug":"a","ownsFiles":["src/lib.py","tests/common.py"]},
                 {"slug":"b","ownsFiles":["tests/common.py"]}]
        self.assertEqual(owner_paths(log,items),["a"])
        self.assertEqual(owner_paths(log.splitlines()[-1],items),[])
        self.assertEqual(owner_paths(log+"\nFAILED tests/other.py::test_two",items),[])
