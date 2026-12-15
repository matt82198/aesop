"""Standalone deterministic wave check facts, CLI, and ACR regression tests."""
import json, os, subprocess, sys, tempfile, unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from driver.proc_util import run_shell_bounded
from driver.wave_checks import SHARD_COMMAND, batch_self_checks, git_facts, owner_paths, repo_head, run_item_gate, self_check_passed, shard_facts
REPO_ROOT = Path(__file__).resolve().parent.parent
WAVE_CHECKS_SCRIPT = str(REPO_ROOT / "driver" / "wave_checks.py")
PY, SHARD_PY = f'"{sys.executable}"', (f'"{sys.executable}"' if " " not in sys.executable else Path(sys.executable).name)
class WaveChecksTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = self.root / "work"
        self.repo.mkdir()
    def _git(self, repo, *args):
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        return subprocess.check_output(["git", *args], cwd=repo, env=env, encoding="utf-8", errors="replace", timeout=20).strip()
    def _init_repo(self, repo, *init_args):
        repo.mkdir(exist_ok=True)
        for cmd in (["init", *init_args, "-b", "fixture"], ["config", "user.name", "Fixture"], ["config", "user.email", "fixture@example.invalid"], ["commit", "--allow-empty", "-m", "baseline"]):
            self._git(repo, *cmd)
        return self._git(repo, "rev-parse", "HEAD")
    def _cli(self, *args):
        return subprocess.run([sys.executable, WAVE_CHECKS_SCRIPT, *args], capture_output=True, encoding="utf-8", errors="replace", timeout=20)
    def _json(self, name, obj):
        p = self.root / name
        p.write_text(json.dumps(obj), encoding="utf-8")
        return p
    def test_git_facts_and_repo_head_scrub_inherited_git_env(self):
        base = self._init_repo(self.repo)
        (self.repo / "one.txt").write_text("a\n", encoding="utf-8")
        (self.repo / "two words.txt").write_text("b\n", encoding="utf-8")
        self._git(self.repo, "add", "one.txt", "two words.txt")
        self._git(self.repo, "commit", "-m", "add two files")
        head = self._git(self.repo, "rev-parse", "HEAD")
        decoy = self.root / "decoy"
        self.assertNotEqual(self._init_repo(decoy), head)
        poisoned = {"GIT_DIR": str(decoy / ".git"), "GIT_WORK_TREE": str(decoy), "GIT_INDEX_FILE": str(decoy / ".git" / "index")}
        with patch.dict(os.environ, poisoned):
            self.assertEqual(repo_head(self.repo), head)
            facts = git_facts(self.repo, base, head)
        self.assertEqual(facts, {"base": base, "sha": head, "fileCount": 2, "newCommitCount": 1, "oneCommit": True})
        self._git(self.repo, "commit", "--allow-empty", "-m", "second")
        later = git_facts(self.repo, base, self._git(self.repo, "rev-parse", "HEAD"))
        self.assertEqual((later["fileCount"], later["newCommitCount"], later["oneCommit"]), (0, 2, False))
        self._git(self.repo, "tag", "-a", "v0", "-m", "tag", base); tag_oid = self._git(self.repo, "rev-parse", "v0"); self.assertEqual(self._git(self.repo, "cat-file", "-t", tag_oid), "tag"); self.assertRaises(ValueError, git_facts, self.repo, tag_oid, head)
        s256 = self.root / "s256"; b64 = self._init_repo(s256, "--object-format=sha256")
        self._git(s256, "commit", "--allow-empty", "-m", "h"); h64 = self._git(s256, "rev-parse", "HEAD"); self.assertEqual((len(b64), len(h64)), (64, 64)); self.assertIs(git_facts(s256, b64, h64)["oneCommit"], True); self.assertRaises(ValueError, git_facts, s256, b64, h64[:40]); self.assertRaises(ValueError, git_facts, s256, b64[:40], h64)
    def test_git_facts_ignores_inherited_ancestry_overrides(self):
        base = self._init_repo(self.repo)
        tree = self._git(self.repo, "rev-parse", "HEAD^{tree}")
        middle = self._git(self.repo, "commit-tree", tree, "-p", base, "-m", "B")
        head = self._git(self.repo, "commit-tree", tree, "-p", middle, "-m", "C")
        for key, contents in (("GIT_GRAFT_FILE", f"{head} {base}\n"), ("GIT_SHALLOW_FILE", f"{middle}\n")):
            override = self.root / key
            override.write_bytes(contents.encode("ascii"))
            with self.subTest(key=key), patch.dict(os.environ, {key: str(override), "GIT_FUTURE_OVERRIDE": "1"}):
                with patch("driver.wave_checks.subprocess.run", wraps=subprocess.run) as run:
                    facts = git_facts(self.repo, base, head)
                self.assertEqual(facts["newCommitCount"], 2)
                run.assert_called()
                for call in run.call_args_list:
                    self.assertFalse([k for k in call.kwargs["env"] if k.startswith("GIT_")])
    def test_singular_integration_cmd_failure_without_owners_returns_exit_1_not_keyerror(self):
        manifest = {"workDir": str(self.repo),
                    "items": [{"slug": "one", "selfCheckCmd": f'{PY} -c "pass"', "filesWritten": [], "ownsFiles": ["tests/test_ex.py"]}],
                    "integrationCmd": f"{PY} -c \"import sys; print('FAILED tests/test_ex.py::test_a'); sys.exit(1)\""}
        res = batch_self_checks(manifest)
        self.assertFalse(res["integration"]["green"])
        self.assertEqual((res["integration"]["exitCode"], res["integration"]["failingItems"]), (1, ["one"]))
        proc = self._cli("self", "--manifest", str(self._json("manifest.json", manifest)))
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertFalse(json.loads(proc.stdout)["integration"]["green"])
    def test_batch_keeps_shard_and_item_receipts_independent(self):
        (self.repo / "tools").mkdir()
        runner = self.repo / "tools" / "ci_shard_runner.py"
        packet = {"workDir": str(self.repo), "items": [{"slug": "one", "selfCheckCmd": f'{PY} -c "pass"', "filesWritten": []}],
                  "owners": [{"slug": "another", "ownsFiles": ["tests/test_example.py"]}], "integrationCmd": f"{SHARD_PY} tools/ci_shard_runner.py 0 1"}
        for expected, green in [(2, True), (3, False)]:
            runner.write_text(f"print('FAILED tests/test_example.py::test_example')\nprint('AESOP_SHARD_COUNT mode=unittest expected={expected} ran=1 skipped=1')\n", encoding="utf-8")
            with patch.dict(os.environ):
                os.environ.pop("PYTEST_TIMEOUT", None)
                batch = batch_self_checks(packet)
                multi = {k: v for k, v in packet.items() if k != "integrationCmd"}
                multi["integrationCmds"] = [f'{PY} -c "pass"', packet["integrationCmd"]]
                rows = batch_self_checks(multi)["integrations"]
            self.assertEqual(rows[1], {"index": 1, "command": packet["integrationCmd"], **batch["integration"]})
            self.assertEqual((rows[0]["green"], rows[0]["passed"], rows[0]["failed"]), (True, None, None))
            suite = batch["integration"]
            self.assertEqual((suite["green"], suite["exitCode"], suite["failingItems"]), (green, 0, [] if green else ["another"]))
    def test_shard_gate_and_owner_boundaries(self):
        line = "AESOP_SHARD_COUNT mode=pytest expected=3 ran=2 skipped=1"
        with self.assertRaises(ValueError):
            shard_facts(line, 0, "pytest", True)
        for log, rc, mode, expected in [(line, 3, "pytest", 3), (line, 0, "unittest", 3), (line, 0, "pytest", 2), (line + "\nlate", 0, "pytest", 3)]:
            self.assertFalse(shard_facts(log, rc, mode, expected)["green"])
        fake_driver = SimpleNamespace(run_command=lambda cmd, cwd=None: SimpleNamespace(stdout=line, exit_code=0))
        self.assertTrue(run_item_gate(fake_driver, {"testCmd": "python x.py", "shardMode": "pytest", "expectedTests": 3}, str(self.repo))[1]["green"])
        for bad_item in ({"testCmd": "python x.py", "shardMode": "bad"}, {"testCmd": "python x.py", "expectedTests": -1}, {"testCmd": "python x.py", "expectedTests": "2"}, {"testCmd": "python x.py", "expectedTests": True}):
            with self.subTest(bad_item=bad_item), self.assertRaises(ValueError): run_item_gate(SimpleNamespace(run_command=lambda c, cwd=None: (_ for _ in ()).throw(AssertionError("should not run"))), bad_item, str(self.repo))
        log = "src/lib.py:7: ValueError\nFAILED tests/common.py::test_value"
        items = [{"slug": "a", "ownsFiles": ["src/lib.py", "tests/common.py"]}, {"slug": "b", "ownsFiles": ["tests/common.py"]}]
        self.assertEqual((owner_paths(log, items), owner_paths(log.splitlines()[-1], items), owner_paths(log + "\nFAILED tests/other.py::test_two", items)), (["a"], [], []))
    def test_owner_paths_rejects_unparsed_failed_record(self):
        items = [{"slug": "a", "ownsFiles": ["tests/test_value.py"]}]
        failure = "FAILED tests/test_value.py::test_value"
        self.assertEqual(owner_paths(f"{failure}\n{failure}", items), ["a"])
        self.assertEqual(owner_paths(f"{failure}\nFAILED tests/test_parse.py::test_parse[[]", items), [])
    def test_owner_paths_ignores_unrelated_stderr_warning(self):
        items = [{"slug": "other", "ownsFiles": ["src/other.py"]}]
        failure = "FAILED tests/common.py::test_value - AssertionError"
        warning = "src/other.py:12: DeprecationWarning"
        self.assertEqual(owner_paths(f"{failure}\n{warning}", items), [])
        self.assertEqual(owner_paths(f"{warning}\n{failure}", items), [])
    def test_owner_paths_only_uses_matching_pytest_traceback(self):
        items = [{"slug": "other", "ownsFiles": ["src/other.py"]},
                 {"slug": "lib", "ownsFiles": ["src/lib.py"]}]
        log = ("==== FAILURES ====\n"
               "____ TestCase.test_value[other] ____\nsrc/other.py:3: ValueError\n"
               "____ TestCase.test_value[one] ____\n"
               "tests/common.py:5: in test_value\n"
               "_ _ _ _ _ _ _ _ _ _\n"
               "src/lib.py:7: ValueError\n"
               "---- Captured stdout call ----\nsrc/other.py:8: AssertionError\n"
               "==== PASSES ====\n____ TestCase.test_value[one] ____\nsrc/other.py:2: ValueError\n"
               "==== warnings summary ====\nsrc/other.py:12: DeprecationWarning\n"
               "==== short test summary info ====\nsrc/other.py:9: ValueError\n"
               "FAILED tests/common.py::TestCase::test_value[one] - ValueError")
        self.assertEqual(owner_paths(log, items), ["lib"])
        self.assertEqual(owner_paths(log, items[:1]), [])
    def test_postbuild_validation_exit_blank_integration_and_owners_cli(self):
        base = {"workDir": str(self.repo), "items": [{"slug": "one", "selfCheckCmd": f'{PY} -c "pass"', "filesWritten": []}]}
        for bad in ({"integrationCmd": ""}, {"integrationCmd": "   "}, {"integrationCmd": None},
                    {"postBuild": {"cmd": f'{PY} -c "pass"', "afterItems": ["typo"]}},
                    {"postBuild": {"cmd": "", "afterItems": ["one"]}}, {"postBuild": {"cmd": f'{PY} -c "pass"', "afterItems": []}}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                batch_self_checks({**base, **bad})
        proc = self._cli("self", "--manifest", str(self._json("pb.json", {**base, "postBuild": {"cmd": f'{PY} -c "import sys; sys.exit(3)"', "afterItems": ["one"]}})))
        self.assertEqual((proc.returncode, json.loads(proc.stdout)["postBuildExit"]), (1, 3), proc.stderr)
        lp = self.root / "f.log"
        lp.write_text("FAILED tests/x.py::test_a\n", encoding="utf-8")
        omp = self._json("o.json", {**base, "owners": [{"slug": "own1", "ownsFiles": ["tests/x.py"]}]})
        op = self._cli("owners", "--log", str(lp), "--manifest", str(omp))
        self.assertEqual((op.returncode, json.loads(op.stdout)["failingItems"]), (0, ["own1"]), op.stderr)
    def test_bash_uses_shell_false_and_validates_nonempty(self):
        self.assertEqual(run_shell_bounded([sys.executable, "-c", "import sys; sys.exit(2)"], shell=False).exit_code, 2)
        for bad_bash in ("", "   ", 123):
            with self.subTest(bad_bash=bad_bash), self.assertRaises(ValueError):
                batch_self_checks({"workDir": str(self.repo), "items": [{"slug": "one", "selfCheckCmd": f'{PY} -c "pass"', "filesWritten": []}]}, bash=bad_bash)
        m = {"workDir": str(self.repo), "items": [{"slug": "fail", "selfCheckCmd": "import sys; sys.exit(2)", "filesWritten": []}, {"slug": "ok", "selfCheckCmd": 'import sys; sys.exit(0 if "a b" == "a b" else 1)', "filesWritten": []}]}
        with patch("driver.wave_checks.run_shell_bounded", wraps=run_shell_bounded) as spy:
            res = batch_self_checks(m, bash=sys.executable)
        self.assertEqual((res["checks"]["fail"]["exitCode"], res["checks"]["ok"]["exitCode"]), (2, 0))
        self.assertTrue(all(call.kwargs.get("shell") is False for call in spy.call_args_list))
        m_env1 = {"workDir": str(self.repo), "items": [{"slug": "env", "selfCheckCmd": f'{PY} -c "import os, sys; sys.exit(0 if not os.environ.get(\'GIT_DIR\') and not os.environ.get(\'GIT_INDEX_FILE\') else 1)"', "filesWritten": []}]}
        m_env2 = {"workDir": str(self.repo), "items": [{"slug": "env", "selfCheckCmd": "import os, sys; sys.exit(0 if not os.environ.get('GIT_DIR') and not os.environ.get('GIT_INDEX_FILE') else 1)", "filesWritten": []}]}
        with patch.dict(os.environ, {"GIT_DIR": str(self.root / "decoy.git"), "GIT_INDEX_FILE": str(self.root / "decoy.idx")}), patch("driver.wave_checks.run_shell_bounded", wraps=run_shell_bounded) as spy:
            self.assertEqual(batch_self_checks(m_env1, bash=None)["checks"]["env"]["exitCode"], 0)
            self.assertEqual(batch_self_checks(m_env2, bash=sys.executable)["checks"]["env"]["exitCode"], 0)
        self.assertTrue(all("GIT_DIR" not in (call.kwargs.get("env") or {}) for call in spy.call_args_list))
    def test_compact_shard_module_requires_receipt_for_self_check_and_integration(self):
        tools = self.repo / "tools"
        tools.mkdir()
        (tools / "ci_shard_runner.py").write_text("print('no receipt')\n", encoding="utf-8")
        cmd = f"{SHARD_PY} -mci_shard_runner 0 1"
        manifest = {"workDir": str(tools), "items": [{"slug": "one", "selfCheckCmd": cmd, "filesWritten": []}],
                    "integrationCmd": cmd}
        batch = batch_self_checks(manifest)
        check, suite = batch["checks"]["one"], batch["integration"]
        self.assertEqual((check["exitCode"], suite["exitCode"]), (0, 0))
        self.assertEqual((self_check_passed(check), suite["green"]), (False, False))
        self.assertIn("AESOP_SHARD_COUNT", check["error"])
        self.assertIn("AESOP_SHARD_COUNT", suite["reason"])
        mention = f'{PY} -c "print(\'-mci_shard_runner 0 1\')"'
        self.assertTrue(batch_self_checks({**manifest, "integrationCmd": mention})["integration"]["green"])
    def test_compact_shard_pipeline_requires_mode_for_self_check_and_integration(self):
        cmd = "python -mci_shard_runner 0 1 | tee log"
        item = {"slug": "one", "selfCheckCmd": cmd, "filesWritten": []}
        result = SimpleNamespace(stdout="no receipt\n", stderr="", exit_code=0)
        with patch("driver.wave_checks.run_shell_bounded", return_value=result) as run:
            for checks in ({"items": [item]}, {"items": [], "integrationCmd": cmd}):
                with self.subTest(checks=checks), self.assertRaisesRegex(ValueError, "ambiguous ci_shard_runner"):
                    batch_self_checks({"workDir": str(self.repo), **checks})
            run.assert_not_called()
    def test_combined_shard_options_require_mode_before_self_check_and_integration(self):
        result = SimpleNamespace(stdout="no receipt\n", stderr="", exit_code=0)
        commands = ("python -umci_shard_runner 1 2",
                    "cd tools && python -umci_shard_runner 1 2",
                    "python -umci_shard_runner 1 2 | tee result.log",
                    "cd tools && python -umci_shard_runner 1 2 | tee result.log",
                    'python3 -BIumCI_SHARD_RUNNER 1 2',
                    f'{PY} -c "print(\'-mci_shard_runner 0 1\')" && python -umci_shard_runner 1 2')
        for cmd in commands:
            item = {"slug": "one", "selfCheckCmd": cmd, "filesWritten": []}
            for checks in ({"items": [item]}, {"items": [], "integrationCmd": cmd}):
                with self.subTest(checks=checks), patch("driver.wave_checks.run_shell_bounded", return_value=result) as run:
                    with self.assertRaisesRegex(ValueError, "ambiguous ci_shard_runner"):
                        batch_self_checks({"workDir": str(self.repo), **checks})
                    run.assert_not_called()
            with self.subTest(testCmd=cmd), self.assertRaisesRegex(ValueError, "ambiguous ci_shard_runner"):
                run_item_gate(SimpleNamespace(run_command=lambda *a, **kw: result), {"testCmd": cmd}, str(self.repo))
    def test_combined_shard_options_with_explicit_modes_still_require_receipts(self):
        cmd = "cd tools && python -umci_shard_runner 1 2 | tee result.log"
        item = {"slug": "one", "selfCheckCmd": cmd, "filesWritten": [], "shardMode": "unittest"}
        result = SimpleNamespace(stdout="no receipt\n", stderr="", exit_code=0)
        with patch("driver.wave_checks.run_shell_bounded", return_value=result):
            batch = batch_self_checks({"workDir": str(self.repo), "items": [item],
                                       "integrationCmd": cmd, "integrationShardMode": "unittest"})
        self.assertIn("AESOP_SHARD_COUNT", batch["checks"]["one"]["error"])
        self.assertFalse(batch["integration"]["green"])
        self.assertIn("AESOP_SHARD_COUNT", batch["integration"]["reason"])
    def test_quoted_shard_commands_and_integration_shard_mode(self):
        case_cmds = ('python tools/CI_SHARD_RUNNER.py 0 1', 'PYTHON.EXE TOOLS/Ci_Shard_Runner.PY 0 1', 'python -m tools.CI_SHARD_RUNNER 0 1')
        for ok_cmd in ('python "tools/ci_shard_runner.py" 0 1', "python 'tools/ci_shard_runner.py' 0 1", 'python -u tools/ci_shard_runner.py 0 1', 'python -X utf8 -B "tools/ci_shard_runner.py" 0 1',
                       'python -m tools.ci_shard_runner 0 1', 'python -u -m tools.ci_shard_runner 0 1', 'python "-m" "tools.ci_shard_runner" 0 1', 'python -mtools.ci_shard_runner 0 1', *case_cmds):
            self.assertIsNotNone(SHARD_COMMAND.fullmatch(ok_cmd), ok_cmd)
        for bad_cmd in ('python "tools/ci_shard_runner.py" 0 1 && echo ok', 'python "tools/ci_shard_runner.py" 0 1 | cat', 'python "tools/ci_shard_runner.py" 0 1\necho ok', 'python -m tools.ci_shard_runner 0 1 && echo ok'):
            self.assertIsNone(SHARD_COMMAND.fullmatch(bad_cmd), bad_cmd)
        (self.repo / "tools").mkdir(exist_ok=True)
        (self.repo / "tools" / "ci_shard_runner.py").write_text("print('no receipt')\n", encoding="utf-8")
        base = {"workDir": str(self.repo), "items": [{"slug": "one", "selfCheckCmd": f'{PY} -c "pass"', "filesWritten": []}]}
        for extra in ({"integrationCmd": f'{SHARD_PY} "tools/ci_shard_runner.py" 0 1'}, {"integrationCmd": f'{PY} -c "print(1)"', "integrationShardMode": "unittest"}, {"integrationCmd": f"{SHARD_PY} -u tools/ci_shard_runner.py 0 1"}, {"integrationCmd": f"{SHARD_PY} -m tools.ci_shard_runner 0 1"}, {"integrationCmd": f"{SHARD_PY} tools/CI_SHARD_RUNNER.py 0 1"}):
            self.assertFalse(batch_self_checks({**base, **extra})["integration"]["green"])
        with patch("driver.wave_checks.run_shell_bounded", return_value=SimpleNamespace(stdout="no receipt\n", stderr="", exit_code=0, timed_out=False)): self.assertTrue(all(not batch_self_checks({**base, "integrationCmd": c})["integration"]["green"] for c in case_cmds))
        with self.assertRaises(ValueError):
            batch_self_checks({**base, "integrationCmd": f'{PY} -c "pass"', "integrationShardMode": "bad"})
        for ambig in (f'{SHARD_PY} "tools/ci_shard_runner.py" 0 1 && echo ok', f'{SHARD_PY} -m tools.ci_shard_runner 0 1 && echo ok', 'python tools/CI_SHARD_RUNNER.py 0 1 && echo ok'):
            with patch("driver.wave_checks.run_shell_bounded") as spy:
                for extra in ({"integrationCmd": ambig}, {"owners": [], "integrationCmds": [f'{PY} -c "pass"', ambig]}, {"items": [{"slug": "one", "selfCheckCmd": ambig, "filesWritten": []}]}):
                    with self.assertRaises(ValueError): batch_self_checks({**base, **extra})
                spy.assert_not_called()
            with self.assertRaises(ValueError):
                run_item_gate(SimpleNamespace(run_command=lambda c, cwd=None: (_ for _ in ()).throw(AssertionError("should not run"))), {"testCmd": ambig}, str(self.repo))
        sc_m = {"workDir": str(self.repo), "items": [{"slug": "one", "selfCheckCmd": f"{SHARD_PY} tools/ci_shard_runner.py 0 1", "filesWritten": []}], "postBuild": {"cmd": f'{PY} -c "pass"', "afterItems": ["one"]}}
        for body, ok in (("print('no receipt')\n", False), ("print('AESOP_SHARD_COUNT mode=unittest expected=2 ran=1 skipped=0')\n", False), ("print('AESOP_SHARD_COUNT mode=unittest expected=2 ran=1 skipped=1')\n", True)):
            (self.repo / "tools" / "ci_shard_runner.py").write_text(body, encoding="utf-8")
            with patch.dict(os.environ):
                os.environ.pop("PYTEST_TIMEOUT", None); proc = self._cli("self", "--manifest", str(self._json("sc.json", sc_m)))
            out = json.loads(proc.stdout)
            self.assertEqual((proc.returncode, self_check_passed(out["checks"]["one"]), out["checks"]["one"]["error"] is None, out["postBuildExit"]), (0 if ok else 1, ok, ok, 0 if ok else None), proc.stderr)
        with patch("driver.wave_checks.run_shell_bounded") as spy: [self.assertRaises(ValueError, batch_self_checks, {**sc_m, "items": [{"slug": "one", "selfCheckCmd": f'{PY} -c "pass"', "filesWritten": [], "expectedTests": e}]}) for e in (0, 2)]; spy.assert_not_called()
        for cmd, ok in ((f'{PY} -c "pass"', False), (f'{PY} -c "print(\'AESOP_SHARD_COUNT mode=unittest expected=2 ran=2 skipped=0\')"', True)): out = batch_self_checks({**sc_m, "items": [{"slug": "one", "selfCheckCmd": cmd, "filesWritten": [], "shardMode": "unittest", "expectedTests": 2}]}); self.assertEqual((self_check_passed(out["checks"]["one"]), out["postBuildExit"]), (ok, 0 if ok else None))
    def test_malformed_manifests_and_parametrized_pytest_nodes(self):
        for bad in ({"workDir": None, "items": []}, {"workDir": "", "items": []}, {"workDir": str(self.repo), "items": {}},
                    {"workDir": str(self.repo), "items": ""}, {"workDir": str(self.repo), "items": []},
                    {"workDir": str(self.repo), "items": ["bad"]}, {"workDir": str(self.repo), "items": [{"slug": "a"}]},
                    {"workDir": str(self.repo), "items": [{"slug": "a", "selfCheckCmd": "pass", "workDir": None}]},
                    {"workDir": str(self.repo), "items": [{"slug": "a", "selfCheckCmd": "pass", "workDir": "  "}]}, {"workDir": str(self.repo), "items": [{"slug": "a", "selfCheckCmd": "pass", "shardMode": "bad"}]}, {"workDir": str(self.repo), "items": [{"slug": "a", "selfCheckCmd": "pass", "expectedTests": True}]}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                batch_self_checks(bad)
        self.assertTrue(batch_self_checks({"workDir": str(self.repo), "items": [], "integrationCmd": f'{PY} -c "pass"'})["integration"]["green"])
        for bad_owners in ("bad", ["bad"], [{"slug": "a", "ownsFiles": "not-list"}]):
            with self.subTest(bad_owners=bad_owners), self.assertRaises(ValueError):
                owner_paths("FAILED tests/x.py::test_a", bad_owners)
        self.assertEqual(self._cli("self", "--manifest", str(self._json("bad.json", {"workDir": None, "items": []}))).returncode, 2)
        items = [{"slug": "a", "ownsFiles": ["src/lib.py", "tests/common.py"]}, {"slug": "b", "ownsFiles": ["tests/common.py"]}]
        two = "src/lib.py:7: ValueError\nFAILED tests/common.py::test_value[case - one] - AssertionError: [1] != [2]\nFAILED tests/common.py::test_value[case - two] - AssertionError: [1] != [2]"
        self.assertEqual((owner_paths(two, items), owner_paths("src/lib.py:7: ValueError\nFAILED tests/common.py::test_value[case one] - AssertionError", items)), ([], ["a"]))
    def test_git_facts_counts_whole_repo_from_subdirectory(self):
        self._init_repo(self.repo)
        self._git(self.repo, "config", "diff.relative", "true")
        subdir = self.repo / "left"
        files = [subdir / "one.txt", self.repo / "right" / "two.txt"]
        for path in files:
            path.parent.mkdir()
            path.write_text("initial\n", encoding="utf-8")
        self._git(self.repo, "add", "left", "right")
        self._git(self.repo, "commit", "--amend", "--no-edit")
        root = self._git(self.repo, "rev-parse", "HEAD")
        files[1].write_text("outside\n", encoding="utf-8")
        self._git(self.repo, "commit", "-am", "change only right")
        for path in files:
            path.write_text("updated\n", encoding="utf-8")
        self._git(self.repo, "commit", "-am", "change both directories")
        head = self._git(self.repo, "rev-parse", "HEAD")
        initial = git_facts(subdir, None, root)
        later = git_facts(subdir, root, head)
        self.assertEqual((initial["fileCount"], later["fileCount"]), (2, 2))
        self.assertEqual((later["newCommitCount"], later["oneCommit"]), (2, False))
    def test_git_facts_counts_gitlink_update_when_diff_ignores_submodules(self):
        initial = self._init_repo(self.repo)
        self._git(self.repo, "update-index", "--add", "--cacheinfo", f"160000,{initial},module")
        self._git(self.repo, "commit", "-m", "add gitlink")
        base = self._git(self.repo, "rev-parse", "HEAD")
        self._git(self.repo, "update-index", "--cacheinfo", f"160000,{base},module")
        self._git(self.repo, "commit", "-m", "update gitlink")
        head = self._git(self.repo, "rev-parse", "HEAD")
        self._git(self.repo, "config", "diff.ignoreSubmodules", "all")
        self.assertEqual(git_facts(self.repo, base, head)["fileCount"], 1)
    def test_git_facts_rejects_shallow_base_hiding_shared_ancestor(self):
        root = self._init_repo(self.repo)
        tree = self._git(self.repo, "rev-parse", "HEAD^{tree}")
        base = self._git(self.repo, "commit-tree", tree, "-p", root, "-m", "base")
        side = self._git(self.repo, "commit-tree", tree, "-p", root, "-m", "side")
        head = self._git(self.repo, "commit-tree", tree, "-p", base, "-p", side, "-m", "merge")
        self.assertEqual(git_facts(self.repo, base, head)["newCommitCount"], 2)
        (self.repo / ".git" / "shallow").write_bytes(f"{base}\n".encode("ascii"))
        self.assertEqual(self._git(self.repo, "rev-list", "--count", f"{base}..{head}"), "3")
        with self.assertRaisesRegex(ValueError, "incomplete history"):
            git_facts(self.repo, base, head)
    def test_git_facts_rejects_shallow_second_parent_in_range(self):
        root = self._init_repo(self.repo)
        tree = self._git(self.repo, "rev-parse", "HEAD^{tree}")
        base = self._git(self.repo, "commit-tree", tree, "-p", root, "-m", "base")
        hidden = self._git(self.repo, "commit-tree", tree, "-p", base, "-m", "hidden")
        side = self._git(self.repo, "commit-tree", tree, "-p", hidden, "-m", "side")
        head = self._git(self.repo, "commit-tree", tree, "-p", base, "-p", side, "-m", "merge")
        shallow = self.repo / ".git" / "shallow"
        shallow.write_bytes(f"{base}\n".encode("ascii"))
        self.assertEqual(git_facts(self.repo, base, head)["newCommitCount"], 3)
        shallow.write_bytes(f"{side}\n".encode("ascii"))
        self._git(self.repo, "merge-base", "--is-ancestor", base, head)
        self.assertEqual(self._git(self.repo, "rev-list", "--count", f"{base}..{head}"), "2")
        with self.assertRaisesRegex(ValueError, "incomplete history"):
            git_facts(self.repo, base, head)
    def test_git_facts_ignores_replace_refs(self):
        base = self._init_repo(self.repo); (self.repo / "one.txt").write_text("a\n", encoding="utf-8"); (self.repo / "two.txt").write_text("b\n", encoding="utf-8"); self._git(self.repo, "add", "one.txt", "two.txt"); self._git(self.repo, "commit", "-m", "two"); head = self._git(self.repo, "rev-parse", "HEAD")
        self._git(self.repo, "rm", "--cached", "two.txt"); tree = self._git(self.repo, "write-tree"); repl = self._git(self.repo, "commit-tree", tree, "-p", base, "-m", "one"); self._git(self.repo, "replace", head, repl)
        self.assertEqual(len(self._git(self.repo, "diff", "--name-only", base, head).splitlines()), 1); self.assertEqual((git_facts(self.repo, base, head)["fileCount"], repo_head(self.repo)), (2, head))
if __name__ == "__main__": unittest.main()
