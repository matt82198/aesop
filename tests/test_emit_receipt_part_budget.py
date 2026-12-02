"""Per-part receipt budget (tools/emit_receipt.py).

Shard parts (py-shard-0..3) derive their budget from .github/shard-timing.json: the recorded
seconds of the files the runner assigns to that shard, times PART_BUDGET_MARGIN, clamped to
[PART_BUDGET_FLOOR_S, PART_BUDGET_CEILING_S]. A missing or unreadable timing file falls back to
PART_TIMEOUT_FALLBACK_S and says so on stderr. AESOP_RECEIPT_PART_TIMEOUT still overrides all of it.

Guards:
  - TestPartBudgetEnforced drives the real run_part() Popen path with a slow child under a small
    budget and asserts the child is killed and the part exits PART_TIMEOUT_EXIT (124, RED).
  - TestShardBudgetDerivation exercises the derivation with the recorded timing on disk and with
    injected loads (a 795s shard must get a budget above 795s).
  - TestFallbackAndOverride covers the missing-timing fallback and the env override.
  - TestOuterHookAllowance checks the outer hook budget mirror covers the largest shard budget.
"""
import contextlib
import io
import math
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tools import ci_shard_runner  # noqa: E402
from tools import emit_receipt  # noqa: E402

SHARD_TIMING_JSON = REPO_ROOT / ".github" / "shard-timing.json"
# Measured evidence (commit 23cd0c94 pre-push run): py-shard-0..3 were killed at the 600s budget
# (exit=124, 601.8-617.2s). Any budget for a healthy shard must sit above that observed kill point.
MEASURED_KILL_POINT_S = 601.0
# Longest completed shard in the 2026-11-30 pre-push measurements (730-821s).
MEASURED_LONGEST_SHARD_S = 821.0
SHARD_NAMES = ["py-shard-0", "py-shard-1", "py-shard-2", "py-shard-3"]

_SLOW_SRC = """import sys, time
with open(sys.argv[1], "w", encoding="utf-8") as fh:
    fh.write(str(__import__("os").getpid()))
time.sleep(600)
"""


def _alive(pid):
    """True when pid is still running (tasklist on Windows, signal 0 elsewhere)."""
    if os.name == "nt":
        out = subprocess.run(["tasklist", "/FI", "PID eq %d" % pid, "/NH"], capture_output=True,
                             encoding="utf-8", errors="replace", timeout=30).stdout
        return str(pid) in out.split()
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _kill_quietly(pid):
    """Test cleanup: make sure a leaked slow child does not outlive the test run."""
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)], capture_output=True, timeout=30)
        else:
            os.kill(pid, 9)
    except (ProcessLookupError, OSError, subprocess.SubprocessError):
        pass


class TestPartBudgetEnforced(unittest.TestCase):
    """Behavioural guard: a part that outlives its budget is killed and reported RED (124)."""

    def test_slow_child_is_killed_at_small_budget_and_part_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            helper = Path(tmp) / "slow.py"
            helper.write_text(_SLOW_SRC, encoding="utf-8")
            pidfile = Path(tmp) / "pid.txt"
            logfile = Path(tmp) / "part.log"
            spec = emit_receipt.PartSpec(lambda repo: [sys.executable, str(helper), str(pidfile)])
            env = dict(os.environ, AESOP_RECEIPT_PART_TIMEOUT="3")
            res = emit_receipt.run_part(Path(tmp), "slow", spec, log_path=logfile, environ=env)
            pid = int(pidfile.read_text(encoding="utf-8"))
            try:
                self.assertEqual(res["exit_code"], emit_receipt.PART_TIMEOUT_EXIT,
                                 "a part past its budget must exit with the timeout code")
                self.assertNotEqual(res["exit_code"], 0, "a timed-out part must be RED")
                self.assertLess(res["duration_s"], 60, "run_part did not enforce the 3s budget")
                self.assertIn("timed out after 3s", logfile.read_text(encoding="utf-8"))
                self.assertFalse(_alive(pid), "slow child survived the kill")
            finally:
                if _alive(pid):
                    _kill_quietly(pid)


class TestShardBudgetDerivation(unittest.TestCase):
    """The shard budget is derived from recorded load, not from a hand-picked constant."""

    def test_shard_with_recorded_load_795s_gets_budget_above_795s(self):
        budget = emit_receipt.shard_budget_from_load(795.0)
        self.assertGreater(budget, 795.0,
                           "a shard recorded at 795s must be allowed more than its recorded load")

    def test_budget_is_margin_times_load_inside_the_clamp(self):
        load = 450.0
        self.assertEqual(emit_receipt.shard_budget_from_load(load),
                         load * emit_receipt.PART_BUDGET_MARGIN)

    def test_budget_is_clamped_to_floor_and_ceiling(self):
        self.assertEqual(emit_receipt.shard_budget_from_load(1.0), emit_receipt.PART_BUDGET_FLOOR_S)
        self.assertEqual(emit_receipt.shard_budget_from_load(10000.0), emit_receipt.PART_BUDGET_CEILING_S)

    def test_per_shard_budget_uses_the_runner_assignment(self):
        # Eight files over the 4 py shards: the runner's greedy split gives each shard its own
        # bucket, so each shard's load (and budget) is that bucket's sum, not an even split.
        timing = {"test_a": 400.0, "test_b": 300.0, "test_c": 200.0, "test_d": 100.0,
                  "test_e": 10.0, "test_f": 10.0, "test_g": 5.0, "test_h": 1.0}
        files = sorted(timing)
        buckets = ci_shard_runner.distribute_shards_by_timing(files, len(SHARD_NAMES), timing)
        expected_loads = [sum(timing[f] for f in b) for b in buckets]
        for idx, load in enumerate(expected_loads):
            got = emit_receipt.shard_budget_seconds("py-shard-%d" % idx, timing, files)
            self.assertEqual(got, emit_receipt.shard_budget_from_load(load))

    def test_real_timing_file_covers_the_longest_measured_shard(self):
        self.assertTrue(SHARD_TIMING_JSON.is_file(), "shard timing file must exist for this check")
        timing = ci_shard_runner.load_timing_data(str(SHARD_TIMING_JSON))
        self.assertTrue(timing)
        files = emit_receipt._get_test_files(REPO_ROOT)
        self.assertIsNotNone(files)
        for name in SHARD_NAMES:
            with self.subTest(shard=name):
                budget = emit_receipt.part_budget_seconds(name, REPO_ROOT, environ={})
                self.assertGreater(budget, MEASURED_LONGEST_SHARD_S)
                self.assertLessEqual(budget, emit_receipt.PART_BUDGET_CEILING_S)


class TestFallbackAndOverride(unittest.TestCase):
    """Missing timing falls back loudly; the env override wins over any derived value."""

    def test_missing_timing_file_gives_fallback_and_says_so_on_stderr(self):
        with tempfile.TemporaryDirectory() as tmp:
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                budget = emit_receipt.part_budget_seconds("py-shard-0", Path(tmp), environ={})
            self.assertEqual(budget, emit_receipt.PART_TIMEOUT_FALLBACK_S)
            self.assertIn("fallback", err.getvalue().lower())
            self.assertIn("shard-timing", err.getvalue())

    def test_env_override_wins_over_derived_budget(self):
        env = {emit_receipt.PART_TIMEOUT_ENV: "42"}
        with patch.object(emit_receipt, "_load_ci_timing", side_effect=AssertionError("read timing")):
            self.assertEqual(emit_receipt.part_budget_seconds("py-shard-0", REPO_ROOT, environ=env), 42.0)

    def test_unusable_timing_falls_back_with_a_diagnostic(self):
        with tempfile.TemporaryDirectory() as tmp:
            timing_file = Path(tmp) / ".github" / "shard-timing.json"
            timing_file.parent.mkdir()
            for data in (b"\xff", b'{"test_a": -1}', b'{"test_a": NaN}', b'{"test_a": 1e999}',
                         b'{"test_a": true}'):
                with self.subTest(data=data), contextlib.redirect_stderr(io.StringIO()) as err:
                    timing_file.write_bytes(data)
                    with patch.object(emit_receipt, "_get_test_files", return_value=["test_a"]):
                        budget = emit_receipt.part_budget_seconds("py-shard-0", Path(tmp), environ={})
                    self.assertEqual(budget, emit_receipt.PART_TIMEOUT_FALLBACK_S)
                    self.assertIn("fallback", err.getvalue())

    def test_env_override_wins_over_fallback_for_non_shard_parts(self):
        env = {emit_receipt.PART_TIMEOUT_ENV: "17"}
        self.assertEqual(emit_receipt.part_budget_seconds("pyflakes", REPO_ROOT, environ=env), 17.0)

    def test_valid_timing_rows_survive_an_unusable_row(self):
        with tempfile.TemporaryDirectory() as tmp:
            timing_file = Path(tmp) / ".github" / "shard-timing.json"
            timing_file.parent.mkdir()
            timing_file.write_text('{"tests/test_a.py": 450, "tests/test_b.py": "unknown"}',
                                   encoding="utf-8")
            with patch.object(emit_receipt, "_get_test_files", return_value=["test_a", "test_b"]):
                budget = emit_receipt.part_budget_seconds("py-shard-0", Path(tmp), environ={})
            self.assertEqual(budget, emit_receipt.shard_budget_from_load(450.0))

    def test_test_list_timeout_uses_the_shard_fallback(self):
        with patch.object(emit_receipt, "_git", side_effect=subprocess.TimeoutExpired("git", 60)):
            with contextlib.redirect_stderr(io.StringIO()) as err:
                budget = emit_receipt.part_budget_seconds("py-shard-0", REPO_ROOT, environ={})
        self.assertEqual(budget, emit_receipt.PART_TIMEOUT_FALLBACK_S)
        self.assertIn("cannot list tracked test files", err.getvalue())

    def test_invalid_env_override_falls_back_to_the_derived_budget_not_disabled(self):
        env = {emit_receipt.PART_TIMEOUT_ENV: "0"}
        budget = emit_receipt.part_budget_seconds("py-shard-1", REPO_ROOT, environ=env)
        self.assertTrue(math.isfinite(budget))
        self.assertGreater(budget, MEASURED_KILL_POINT_S)

    def test_non_shard_part_keeps_the_fixed_default(self):
        self.assertEqual(emit_receipt.part_budget_seconds("pyflakes", REPO_ROOT, environ={}),
                         emit_receipt.PART_TIMEOUT_DEFAULT_S)
        self.assertEqual(emit_receipt.part_timeout_seconds({}), 760.0)


class TestPartLog(unittest.TestCase):
    def test_passing_retry_clears_only_its_own_failure_log(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            log = emit_receipt.part_log_path(repo, "head", "check")
            other = emit_receipt.part_log_path(repo, "head", "other")
            fail = emit_receipt.PartSpec(lambda _: [sys.executable, "-c", "print('failed'); exit(1)"])
            passed = emit_receipt.PartSpec(lambda _: [sys.executable, "-c", "pass"])
            result = emit_receipt.run_part(repo, "check", fail, log_path=log)
            self.assertEqual(result["exit_code"], 1)
            self.assertIn("failed", log.read_text(encoding="utf-8"))
            other.write_text("other failure", encoding="utf-8")
            for _ in range(2):
                result = emit_receipt.run_part(repo, "check", passed, log_path=log)
                self.assertEqual(result["exit_code"], 0)
                self.assertFalse(log.exists())
                self.assertEqual(other.read_text(encoding="utf-8"), "other failure")


class TestOuterHookAllowance(unittest.TestCase):
    """The outer hook budget must exceed the largest part budget by a stated allowance."""

    def test_outer_budget_covers_ceiling_plus_allowance(self):
        self.assertGreaterEqual(emit_receipt.OUTER_RECEIPT_TIMEOUT_S,
                                emit_receipt.PART_BUDGET_CEILING_S + emit_receipt.OUTER_TIMEOUT_ALLOWANCE_S)

    def test_outer_budget_is_above_every_derived_shard_budget(self):
        for name in SHARD_NAMES:
            with self.subTest(shard=name):
                budget = emit_receipt.part_budget_seconds(name, REPO_ROOT, environ={})
                self.assertGreater(emit_receipt.OUTER_RECEIPT_TIMEOUT_S, budget)


if __name__ == "__main__":
    unittest.main()
