"""Per-part receipt budget (tools/emit_receipt.py PART_TIMEOUT_DEFAULT_S = 760.0).

The guard is TestPartBudgetEnforced: it drives the real run_part() Popen path with a slow child
under a small AESOP_RECEIPT_PART_TIMEOUT and asserts the child is killed and the part reports
FAILED. TestPartBudgetValues holds value checks on the default constant; they are not the guard.

Derivation of the default (inputs on disk, one stated assumption):
  - .github/shard-timing.json sums to about 1821s over 410 files, so a balanced 4-shard split is
    about 455s of serial wall per shard. The value test reads this file from disk.
  - CONTENTION_FACTOR = 1.32 is an ASSUMED ratio of contended to serial wall. It is NOT verified
    on disk. The 601s figure it reproduces is lane-observed: a lane reported a contended py-shard-2
    run ("Ran 2490 tests in 592.480s, OK", killed at 600s), and that log is not on disk.
    Treat the factor as an assumption until a contended run is measured and kept on disk.
  - 455.3 * 1.32 = 601.0s expected contended wall for a passing shard.
  - 601.0 * 1.25 = 751.25s; the default 760s is 159s (26.5%) over 601.0s.
  - Upper bound: the pre-push hook runs the whole receipt under
    `timeout --kill-after=5 ${AESOP_RECEIPT_TIMEOUT:-900}` (hooks/pre-push-policy.sh). If the part
    budget were at or above 900s, that outer kill would fire first and strand child processes.
    Keeping the part budget below 900s lets run_part's own kill fire inside the hook.
"""
import json
import math
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tools import emit_receipt  # noqa: E402

SHARD_TIMING_JSON = REPO_ROOT / ".github" / "shard-timing.json"
SHARD_COUNT = 4                  # py-shard-0..3 (emit_receipt.py DEFAULT_REGISTRY)
CONTENTION_FACTOR = 1.32         # ASSUMED, not verified on disk (see module docstring)
HEADROOM_FACTOR = 1.25           # 25% above the expected contended wall
OUTER_RECEIPT_TIMEOUT_S = 900    # hooks/pre-push-policy.sh AESOP_RECEIPT_TIMEOUT default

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
    """Behavioural guard: a part that outlives its budget is killed and reported FAILED."""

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


class TestPartBudgetValues(unittest.TestCase):
    """Value checks on the default constant. Not the guard: see TestPartBudgetEnforced."""

    def test_default_budget_covers_expected_contended_shard_with_headroom(self):
        timing = json.loads(SHARD_TIMING_JSON.read_text(encoding="utf-8"))
        serial_per_shard = sum(timing.values()) / SHARD_COUNT
        expected_contended = serial_per_shard * CONTENTION_FACTOR
        required = expected_contended * HEADROOM_FACTOR
        self.assertGreaterEqual(
            emit_receipt.PART_TIMEOUT_DEFAULT_S, required,
            "default part budget %ss is below %.2fs (%.1fs serial x %.2f contention x %.2f headroom)"
            % (emit_receipt.PART_TIMEOUT_DEFAULT_S, required, serial_per_shard,
               CONTENTION_FACTOR, HEADROOM_FACTOR))

    def test_default_budget_stays_bounded_below_the_outer_hook_timeout(self):
        budget = emit_receipt.part_timeout_seconds({})
        self.assertTrue(math.isfinite(budget))
        self.assertGreater(budget, 0)
        self.assertLess(budget, OUTER_RECEIPT_TIMEOUT_S,
                        "a part budget at or above the 900s hook ceiling would strand the push")

    def test_unset_env_resolves_to_the_default(self):
        self.assertEqual(emit_receipt.part_timeout_seconds({}), emit_receipt.PART_TIMEOUT_DEFAULT_S)


if __name__ == "__main__":
    unittest.main()
