"""Headroom for the per-part receipt budget (tools/emit_receipt.py PART_TIMEOUT_DEFAULT_S).

Incident (2026-11-30, branch mf-1423, push 4b6e2f43, and the matrix-lock push): on a box where the
four python shards run concurrently, a shard whose tests PASS was killed by the 600s per-part budget.
Evidence on disk:
  state/receipts/parts/4b6e2f4305635f62c18b49024b2f35e77a0db2c3/py-shard-2.log
    "Ran 2490 tests in 592.480s, OK (skipped=3)" then "part py-shard-2 timed out after 600s".
  Same push, attempt 2: py-shard-0 598.8s, py-shard-1 582.9s, py-shard-2 601.0s (exit 124),
    py-shard-3 600.5s.
  Matrix-lock push: shards 0,1,3 passed in 582-590s; shard 2 exit 124 at 600s.
So a passing shard runs to ~601s of wall time on a contended box, and the budget must sit above it.

Arithmetic: OBSERVED_WORST_WALL_S = 601.0 (the largest shard wall time observed).
Required headroom = 25%: 601.0 * 1.25 = 751.25, so the default must be at least 751.25; the
committed default is 760s (26.4% over the worst observed passing shard).
The outer pre-push receipt timeout is 900s (hooks/pre-push-policy.sh, AESOP_RECEIPT_TIMEOUT).
The part budget must stay strictly below it so a hung part goes red on its own; the fast gates
queue behind the four shards on the same worker pool, so the remaining 140s is their margin.
"""
import math
import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tools import emit_receipt  # noqa: E402

OBSERVED_WORST_WALL_S = 601.0   # py-shard-2 wall time on a contended box (see module docstring)
HEADROOM_FACTOR = 1.25          # 25% above the worst observed passing shard
OUTER_RECEIPT_TIMEOUT_S = 900   # hooks/pre-push-policy.sh AESOP_RECEIPT_TIMEOUT default


class TestPartBudgetHeadroom(unittest.TestCase):
    def test_default_budget_covers_a_passing_shard_with_headroom(self):
        required = OBSERVED_WORST_WALL_S * HEADROOM_FACTOR
        self.assertGreaterEqual(
            emit_receipt.PART_TIMEOUT_DEFAULT_S, required,
            "default part budget %ss leaves no headroom over the %ss a passing shard takes"
            % (emit_receipt.PART_TIMEOUT_DEFAULT_S, OBSERVED_WORST_WALL_S))

    def test_default_budget_stays_bounded_below_the_outer_hook_timeout(self):
        budget = emit_receipt.part_timeout_seconds({})
        self.assertTrue(math.isfinite(budget))
        self.assertGreater(budget, 0)
        self.assertLess(budget, OUTER_RECEIPT_TIMEOUT_S,
                        "a part budget at or above the 900s hook ceiling would strand the push")

    def test_unset_env_resolves_to_the_headroom_default(self):
        self.assertEqual(emit_receipt.part_timeout_seconds({}), emit_receipt.PART_TIMEOUT_DEFAULT_S)


if __name__ == "__main__":
    unittest.main()
