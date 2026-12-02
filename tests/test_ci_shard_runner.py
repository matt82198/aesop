#!/usr/bin/env python3
"""Tests for tools/ci_shard_runner.py."""
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import types
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tools.ci_shard_runner import (
    distribute_shards,
    distribute_shards_by_timing,
    load_timing_data,
    build_pytest_args,
)


class TestDistributeShards(unittest.TestCase):
    """Round-robin distribution tests."""

    def test_round_robin_distribution(self):
        files = ["test_a", "test_b", "test_c", "test_d"]
        self.assertEqual(distribute_shards(files, 0, 2), ["test_a", "test_c"])
        self.assertEqual(distribute_shards(files, 1, 2), ["test_b", "test_d"])

    def test_single_shard_gets_all(self):
        files = ["test_a", "test_b", "test_c"]
        self.assertEqual(distribute_shards(files, 0, 1), files)

    def test_more_shards_than_files(self):
        files = ["test_a", "test_b"]
        self.assertEqual(distribute_shards(files, 0, 4), ["test_a"])
        self.assertEqual(distribute_shards(files, 1, 4), ["test_b"])
        self.assertEqual(distribute_shards(files, 2, 4), [])
        self.assertEqual(distribute_shards(files, 3, 4), [])

    def test_empty_input(self):
        self.assertEqual(distribute_shards([], 0, 2), [])

    def test_empty_shard(self):
        files = ["test_a"]
        self.assertEqual(distribute_shards(files, 0, 4), ["test_a"])
        self.assertEqual(distribute_shards(files, 1, 4), [])

    def test_four_shard_assignment(self):
        files = [f"test_{i}" for i in range(8)]
        for shard in range(4):
            result = distribute_shards(files, shard, 4)
            self.assertEqual(len(result), 2)

    def test_four_way_split(self):
        files = [f"test_{i}" for i in range(8)]
        for shard_id in range(4):
            result = distribute_shards(files, shard_id, 4)
            self.assertEqual(len(result), 2)


class TestDistributeShardsByTiming(unittest.TestCase):
    """Greedy bin-packing distribution using timing data."""

    def test_balances_by_time(self):
        files = ["test_slow", "test_medium", "test_fast"]
        timing = {"test_slow": 30.0, "test_medium": 15.0, "test_fast": 5.0}
        result = distribute_shards_by_timing(files, 2, timing)
        self.assertEqual(len(result), 2)
        shard_0_time = sum(timing[f] for f in result[0])
        shard_1_time = sum(timing[f] for f in result[1])
        self.assertLessEqual(abs(shard_0_time - shard_1_time), 20.0)
        all_assigned = sorted(f for shard in result for f in shard)
        self.assertEqual(all_assigned, sorted(files))

    def test_single_shard_gets_all(self):
        files = ["test_a", "test_b"]
        timing = {"test_a": 10.0, "test_b": 5.0}
        result = distribute_shards_by_timing(files, 1, timing)
        self.assertEqual(len(result), 1)
        self.assertEqual(sorted(result[0]), sorted(files))

    def test_unknown_files_get_default_weight(self):
        files = ["test_known", "test_unknown"]
        timing = {"test_known": 20.0}
        result = distribute_shards_by_timing(files, 2, timing)
        all_assigned = sorted(f for shard in result for f in shard)
        self.assertEqual(all_assigned, sorted(files))

    def test_empty_timing_still_distributes(self):
        files = ["test_a", "test_b", "test_c"]
        result = distribute_shards_by_timing(files, 2, {})
        all_assigned = sorted(f for shard in result for f in shard)
        self.assertEqual(all_assigned, sorted(files))

    def test_greedy_assigns_heaviest_first(self):
        files = ["test_10", "test_20", "test_30", "test_40"]
        timing = {"test_10": 10, "test_20": 20, "test_30": 30, "test_40": 40}
        result = distribute_shards_by_timing(files, 2, timing)
        shard_times = []
        for shard in result:
            shard_times.append(sum(timing.get(f, 1.0) for f in shard))
        self.assertLessEqual(abs(shard_times[0] - shard_times[1]), 10.0)

    def test_returns_correct_shard_count(self):
        files = ["test_a", "test_b", "test_c", "test_d"]
        timing = {"test_a": 5, "test_b": 10, "test_c": 15, "test_d": 20}
        result = distribute_shards_by_timing(files, 4, timing)
        self.assertEqual(len(result), 4)


class TestTimingFileFallback(unittest.TestCase):
    """Loading timing data from a file with fallback to round-robin."""

    def test_valid_timing_file(self):
        with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as f:
            json.dump({"tests/test_foo.py": 12.5, "tests/test_bar.py": 8.3}, f)
            f.flush()
            path = f.name
        try:
            data = load_timing_data(path)
            self.assertEqual(data["test_foo"], 12.5)
            self.assertEqual(data["test_bar"], 8.3)
        finally:
            os.unlink(path)

    def test_empty_timing_file(self):
        with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as f:
            json.dump({}, f)
            f.flush()
            path = f.name
        try:
            data = load_timing_data(path)
            self.assertEqual(data, {})
        finally:
            os.unlink(path)

    def test_missing_timing_file(self):
        data = load_timing_data("/nonexistent/path/timing.json")
        self.assertIsNone(data)

    def test_malformed_timing_file(self):
        with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as f:
            f.write("not valid json{{{")
            f.flush()
            path = f.name
        try:
            data = load_timing_data(path)
            self.assertIsNone(data)
        finally:
            os.unlink(path)


class TestBuildPytestArgs(unittest.TestCase):
    """Tests for pytest command-line argument building."""

    def test_without_timeout(self):
        shard_files = ["test_foo", "test_bar"]
        args = build_pytest_args(shard_files, timeout=None)
        self.assertEqual(args, [
            sys.executable, "-m", "pytest", "-v",
            "tests/test_foo.py", "tests/test_bar.py",
        ])

    def test_with_timeout(self):
        shard_files = ["test_foo", "test_bar"]
        args = build_pytest_args(shard_files, timeout=120)
        self.assertEqual(args, [
            sys.executable, "-m", "pytest", "-v",
            "--timeout=120",
            "tests/test_foo.py", "tests/test_bar.py",
        ])

    def test_single_file(self):
        args = build_pytest_args(["test_solo"], timeout=60)
        self.assertEqual(args, [
            sys.executable, "-m", "pytest", "-v",
            "--timeout=60",
            "tests/test_solo.py",
        ])

    def test_timeout_zero_omitted(self):
        """Timeout of 0 means disabled -- should not pass --timeout flag."""
        args = build_pytest_args(["test_x"], timeout=0)
        self.assertNotIn("--timeout=0", args)

    def test_timeout_none_omitted(self):
        args = build_pytest_args(["test_x"], timeout=None)
        for a in args:
            self.assertFalse(a.startswith("--timeout"))


class TestPytestModeExpectedCount(unittest.TestCase):
    """Pytest mode (PYTEST_TIMEOUT set) prints the expected count before delegating.

    emit_receipt judges the pytest summary against this line; without it a short pytest run
    cannot be told apart from a complete one.
    """

    def test_expected_count_printed_then_pytest_delegated(self):
        import tools.ci_shard_runner as csr

        class _Case(unittest.TestCase):
            def test_a(self):
                pass

            def test_b(self):
                pass

        module = types.ModuleType("tests.test_a")
        module.Case = _Case
        ls_result = unittest.mock.Mock(returncode=0, stdout="tests/test_a.py\n")
        pytest_result = unittest.mock.Mock(returncode=0)
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            if cmd[:2] == ["git", "ls-files"]:
                return ls_result
            path = next(a.split("=", 1)[1] for a in cmd if a.startswith("--junitxml="))
            Path(path).write_text('<testsuite tests="2" failures="0" errors="0" skipped="0"/>',
                                  encoding="utf-8")
            Path(path).with_suffix(".counts").write_text("0 0", encoding="ascii")
            return pytest_result

        out = io.StringIO()
        with unittest.mock.patch.dict(os.environ, {"PYTEST_TIMEOUT": "120"}), \
                unittest.mock.patch.object(sys, "argv", ["ci_shard_runner.py", "0", "1"]), \
                unittest.mock.patch("tools.ci_shard_runner._arm_isolation_tripwire", return_value=""), \
                unittest.mock.patch("test_network_isolation.apply_test_isolation_env"), \
                unittest.mock.patch("tools.ci_shard_runner.subprocess.run", side_effect=fake_run), \
                unittest.mock.patch.dict(sys.modules, {"tests": types.ModuleType("tests"),
                                                       "tests.test_a": module}), \
                contextlib.redirect_stdout(out):
            with self.assertRaises(SystemExit) as cm:
                csr.main()
        self.assertEqual(cm.exception.code, 0)
        self.assertIn("Shard 0: expected 2 test(s)", out.getvalue())
        pytest_cmds = [c for c in calls if c[:2] != ["git", "ls-files"]]
        self.assertEqual(len(pytest_cmds), 1)
        self.assertIn("tests/test_a.py", " ".join(pytest_cmds[0]))

    def test_pytest_checks_its_own_collection_against_preflight(self):
        import tools.ci_shard_runner as csr

        with tempfile.TemporaryDirectory(dir=csr._REPO_ROOT) as tmp:
            path = Path(tmp, "test_sample.py")
            path.write_text("import unittest\nclass T(unittest.TestCase):\n"
                            "    def test_one(self):\n        with self.subTest(): pass\n"
                            "    def test_two(self): pass\n", encoding="utf-8")
            junit = Path(tmp, "suite.xml")
            args = [*csr.build_pytest_args([], expected=2), f"--junitxml={junit}", str(path)]
            env = dict(os.environ, PYTEST_DISABLE_PLUGIN_AUTOLOAD="1")
            for extra, want in (([], 0), (["-k", "test_one"], 4)):
                with self.subTest(extra=extra):
                    result = subprocess.run([*args, *extra], cwd=csr._REPO_ROOT, env=env,
                                            stdin=subprocess.DEVNULL, capture_output=True,
                                            encoding="utf-8", errors="replace", timeout=60)
                    self.assertEqual(result.returncode, want, result.stderr)
                    if want:
                        self.assertIn("collected 1", result.stderr)
                    else:
                        self.assertEqual(csr.read_junit_counts(junit), (2, 0))


class TestPytestTimeoutEnv(unittest.TestCase):
    """Tests for PYTEST_TIMEOUT environment variable handling."""

    def test_env_var_parsed_correctly(self):
        with unittest.mock.patch.dict(os.environ, {"PYTEST_TIMEOUT": "120"}):
            val = os.environ.get("PYTEST_TIMEOUT")
            self.assertEqual(int(val), 120)
            args = build_pytest_args(["test_a"], timeout=int(val))
            self.assertIn("--timeout=120", args)

    def test_env_var_absent_means_no_timeout(self):
        env = os.environ.copy()
        env.pop("PYTEST_TIMEOUT", None)
        with unittest.mock.patch.dict(os.environ, env, clear=True):
            val = os.environ.get("PYTEST_TIMEOUT")
            self.assertIsNone(val)


class TestSilentExitFailClosed(unittest.TestCase):
    """Shard runner must fail closed when output lacks 'Ran N tests' or ran fewer than expected."""

    def test_exit_0_without_summary_fails_closed_naming_last_test(self):
        from tools.ci_shard_runner import judge_shard_output

        out = (
            "Shard 1: expected 12 test(s)\n"
            "test_first (tests.test_a.T.test_first) ... ok\n"
            "test_imports_humanize_lint (tests.test_tools_importable.TestToolsImportable.test_imports_humanize_lint) ... "
        )
        rc, reason = judge_shard_output(out, exit_code=0)
        self.assertNotEqual(rc, 0)
        self.assertIsNotNone(reason)
        self.assertIn("test_imports_humanize_lint", reason)

    def test_exit_0_with_fewer_tests_than_expected_fails_closed(self):
        from tools.ci_shard_runner import judge_shard_output

        out = (
            "Shard 1: expected 10 test(s)\n"
            "test_alpha (tests.test_a.T.test_alpha) ... ok\n"
            "Ran 3 tests in 0.05s\n"
            "OK\n"
            "AESOP_SHARD_COUNT mode=unittest expected=10 ran=3 skipped=0\n"
        )
        rc, reason = judge_shard_output(out, exit_code=0)
        self.assertNotEqual(rc, 0)
        self.assertIn("test_alpha", reason)

    def test_exit_0_with_complete_summary_passes(self):
        from tools.ci_shard_runner import judge_shard_output

        out = (
            "Shard 1: expected 3 test(s)\n"
            "test_alpha (tests.test_a.T.test_alpha) ... ok\n"
            "Ran 3 tests in 0.05s\n"
            "OK\n"
            "AESOP_SHARD_COUNT mode=unittest expected=3 ran=3 skipped=0\n"
        )
        rc, reason = judge_shard_output(out, exit_code=0)
        self.assertEqual(rc, 0)
        self.assertIsNone(reason)

    def test_exit_0_with_class_skipped_accounting_passes(self):
        from tools.ci_shard_runner import judge_shard_output

        out = (
            "Shard 1: expected 5 test(s)\n"
            "Shard 1: class_skipped=3\n"
            "test_alpha (tests.test_a.T.test_alpha) ... ok\n"
            "Ran 2 tests in 0.05s\n"
            "OK (skipped=1)\n"
            "AESOP_SHARD_COUNT mode=unittest expected=5 ran=2 skipped=3\n"
        )
        rc, reason = judge_shard_output(out, exit_code=0)
        self.assertEqual(rc, 0)
        self.assertIsNone(reason)

    def test_missing_or_malformed_collection_record_fails(self):
        from tools.ci_shard_runner import judge_shard_output

        for record in ("", "AESOP_SHARD_COUNT mode=unittest expected=? ran=2 skipped=0"):
            with self.subTest(record=record):
                rc, _ = judge_shard_output("Ran 2 tests in 0.01s\n" + record, 0)
                self.assertNotEqual(rc, 0)

    def test_outer_record_decides_despite_nested_unittest_summary(self):
        from tools.ci_shard_runner import judge_shard_output

        out = ("Shard 1: expected 3 test(s)\nRan 1 test in 0.01s\nRan 3 tests in 0.03s\n"
               "AESOP_SHARD_COUNT mode=unittest expected=3 ran=3 skipped=0\n")
        self.assertEqual(judge_shard_output(out, 0), (0, None))

    def test_tripwire_requires_own_completion_in_both_modes(self):
        import tools.ci_shard_runner as csr

        for mode in ("unittest", "pytest"):
            with self.subTest(mode=mode), unittest.mock.patch.dict(os.environ, clear=False):
                os.environ.pop(csr._ISOLATION_ARMED_ENV, None)
                os.environ.pop("PYTEST_TIMEOUT", None)
                if mode == "pytest":
                    os.environ["PYTEST_TIMEOUT"] = "120"
                nested = f"AESOP_SHARD_COUNT mode={mode} expected=2 ran=2 skipped=0\n"
                child = unittest.mock.Mock(stdout=io.StringIO(nested),
                                           stderr=io.StringIO("Ran 2 tests in 0.01s\n"))
                child.wait.return_value = 0
                with unittest.mock.patch.object(csr.subprocess, "Popen", return_value=child), \
                        self.assertRaises(SystemExit) as stopped:
                    csr._arm_isolation_tripwire(["ci_shard_runner.py", "0", "4"])
                self.assertNotEqual(stopped.exception.code, 0)

    def test_receipt_requires_exact_positive_collection_and_execution(self):
        from tools.emit_receipt import judge_shard_count

        for expected, ran, skipped in ((0, 1, 0), (2, 3, 0), (2, 0, 2)):
            with self.subTest(expected=expected, ran=ran):
                line = f"AESOP_SHARD_COUNT mode=pytest expected={expected} ran={ran} skipped={skipped}"
                self.assertNotEqual(judge_shard_count(line, pytest_mode=True)[0], 0)


class TestShardCountLine(unittest.TestCase):
    """The runner's final stdout line is the machine count record emit_receipt judges by."""

    @staticmethod
    def _fake_module(*, bare_function=False):
        import types

        class _Case(unittest.TestCase):
            def test_a(self):
                pass

            def test_b(self):
                pass

        module = types.ModuleType("tests.test_a")
        module.Case = _Case
        if bare_function:
            def test_bare():  # pytest-native: invisible to unittest.TestLoader
                pass
            test_bare.__module__ = module.__name__  # defined in the shard module, as in real code
            module.test_bare = test_bare
        return module

    def _run_main(self, *, pytest_mode, module, pytest_side_effect=None, timing=False):
        import tools.ci_shard_runner as csr

        ls_result = unittest.mock.Mock(returncode=0, stdout="tests/test_a.py\n")
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            if cmd[:2] == ["git", "ls-files"]:
                return ls_result
            if pytest_side_effect is not None:
                pytest_side_effect(cmd)
            return unittest.mock.Mock(returncode=0)

        env = {k: v for k, v in os.environ.items() if k != "PYTEST_TIMEOUT"}
        if pytest_mode:
            env["PYTEST_TIMEOUT"] = "120"
        out, err = io.StringIO(), io.StringIO()
        with unittest.mock.patch.dict(os.environ, env, clear=True), \
                unittest.mock.patch.object(sys, "argv", ["ci_shard_runner.py", "0", "1"]
                                           + (["--emit-timing"] if timing else [])), \
                unittest.mock.patch("tools.ci_shard_runner._arm_isolation_tripwire", return_value=""), \
                unittest.mock.patch("test_network_isolation.apply_test_isolation_env"), \
                unittest.mock.patch("tools.ci_shard_runner.subprocess.run", side_effect=fake_run), \
                unittest.mock.patch.dict(sys.modules, {"tests": types.ModuleType("tests"),
                                                       "tests.test_a": module}), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            with self.assertRaises(SystemExit) as cm:
                csr.main()
        return cm.exception.code, out.getvalue(), err.getvalue(), calls

    def test_unittest_mode_final_stdout_line_is_count_record(self):
        code, out, _err, _calls = self._run_main(pytest_mode=False, module=self._fake_module())
        self.assertEqual(code, 0)
        self.assertEqual(out.strip().splitlines()[-1],
                         "AESOP_SHARD_COUNT mode=unittest expected=2 ran=2 skipped=0")

    def test_timing_run_preserves_test_failures(self):
        module = self._fake_module()
        module.Case.test_a = lambda case: case.fail("timed failure")
        with unittest.mock.patch("builtins.open", unittest.mock.mock_open()):
            code, out, err, _ = self._run_main(pytest_mode=False, module=module, timing=True)
        self.assertIn("timed failure", err)
        self.assertNotEqual(code, 0)
        self.assertNotIn("AESOP_SHARD_COUNT", out)

    def test_pytest_mode_final_stdout_line_reports_junit_counts(self):
        import xml.etree.ElementTree as ET

        def write_junit(cmd):
            junit = [a for a in cmd if a.startswith("--junitxml=")]
            self.assertEqual(len(junit), 1, f"runner must request a junit report: {cmd}")
            path = junit[0][len("--junitxml="):]
            root = ET.Element("testsuites")
            ET.SubElement(root, "testsuite", tests="2", failures="0", errors="0", skipped="1")
            ET.ElementTree(root).write(path, encoding="utf-8", xml_declaration=True)
            Path(path).with_suffix(".counts").write_text("0 0", encoding="ascii")

        code, out, _err, _calls = self._run_main(
            pytest_mode=True, module=self._fake_module(), pytest_side_effect=write_junit)
        self.assertEqual(code, 0)
        self.assertEqual(out.strip().splitlines()[-1],
                         "AESOP_SHARD_COUNT mode=pytest expected=2 ran=1 skipped=1")

    def test_pytest_mode_refuses_pytest_native_tests_it_cannot_count(self):
        code, out, err, calls = self._run_main(
            pytest_mode=True, module=self._fake_module(bare_function=True))
        self.assertNotEqual(code, 0, "pytest-native tests make the expected count unknowable: refuse")
        self.assertIn("pytest-native", err)
        self.assertFalse([c for c in calls if "pytest" in c], "must refuse before delegating to pytest")

    def test_direct_pytest_requires_complete_report(self):
        for attrs in (None, "tests='2'", "tests='two' failures='0' errors='0' skipped='0'",
                      "tests='1' failures='0' errors='0' skipped='0'",
                      "tests='3' failures='0' errors='0' skipped='0'",
                      "tests='3' failures='1' errors='0' skipped='0'",
                      "tests='2' failures='0' errors='0' skipped='-1'",
                      "tests='2' failures='0' errors='0' skipped='2'"):
            with self.subTest(attrs=attrs):
                def report(cmd):
                    if attrs is not None:
                        path = next(a.split("=", 1)[1] for a in cmd if a.startswith("--junitxml="))
                        Path(path).write_text(f"<testsuite {attrs}/>", encoding="utf-8")
                        Path(path).with_suffix(".counts").write_text("0 0", encoding="ascii")

                code, out, _, _ = self._run_main(pytest_mode=True, module=self._fake_module(),
                                                 pytest_side_effect=report)
                self.assertNotEqual(code, 0)
                self.assertNotIn("AESOP_SHARD_COUNT", out)


if __name__ == "__main__":
    unittest.main()
