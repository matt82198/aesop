#!/usr/bin/env python3
"""Guard: the committed shard-timing map must fit the pre-push part budget.

tools/emit_receipt.py kills a part at PART_TIMEOUT_DEFAULT_S (600s). The
timing-aware split in tools/ci_shard_runner.py is what decides how much work
lands in each shard, so a map whose greedy 4-way split puts more than the
ceiling into one shard guarantees a timeout on a loaded box.

CEILING_S = 480 is 80% of the 600s part budget. The 120s gap absorbs run-to-run
variance and box contention, so a shard that just fits on a quiet box is not
the one that gets killed on a busy one.
"""
import subprocess
import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
from tools.ci_shard_runner import distribute_shards_by_timing, load_timing_data  # noqa: E402

TIMING_PATH = REPO_ROOT / ".github" / "shard-timing.json"
WINDOWS_TIMING_PATH = REPO_ROOT / ".github" / "shard-timing-windows.json"
TOTAL_SHARDS = 4
CEILING_S = 480.0
WINDOWS_HEAVYWEIGHTS = (
    "test_generated_paths",
    "test_verify_handback",
    "test_check_mode_readonly",
    "test_init_project",
)


def _tracked_test_stems():
    """Return the same sorted test stems CI shards over (git ls-files tests/test_*.py)."""
    out = subprocess.run(
        ["git", "ls-files", "tests/test_*.py"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=True,
    ).stdout
    return sorted({Path(line).stem for line in out.splitlines() if line.strip()})


class TestShardBalanceCeiling(unittest.TestCase):
    """The timing-balanced 4-way split must keep every shard under CEILING_S."""

    @classmethod
    def setUpClass(cls):
        cls.stems = _tracked_test_stems()
        cls.timing = load_timing_data(str(TIMING_PATH))
        cls.buckets = distribute_shards_by_timing(cls.stems, TOTAL_SHARDS, cls.timing)

    def test_split_assigns_every_module_exactly_once(self):
        assigned = [name for bucket in self.buckets for name in bucket]
        self.assertEqual(sorted(assigned), self.stems)

    def test_no_shard_expected_total_exceeds_ceiling(self):
        totals = [
            sum(self.timing.get(name, 1.0) for name in bucket)
            for bucket in self.buckets
        ]
        worst = max(totals)
        self.assertLessEqual(
            worst,
            CEILING_S,
            f"heaviest shard expects {worst:.1f}s, over the {CEILING_S:.0f}s ceiling "
            f"(per-shard totals: {[round(t, 1) for t in totals]})",
        )


class TestWindowsShardBalanceCeiling(unittest.TestCase):
    """The Windows timing-balanced 4-way split must stay balanced and under CEILING_S."""

    @classmethod
    def setUpClass(cls):
        cls.stems = _tracked_test_stems()
        cls.timing = load_timing_data(str(WINDOWS_TIMING_PATH))
        cls.buckets = (
            distribute_shards_by_timing(cls.stems, TOTAL_SHARDS, cls.timing)
            if cls.timing
            else []
        )

    def test_windows_timing_covers_tracked_modules_including_verify_handback(self):
        self.assertIsNotNone(self.timing, "Windows timing file missing or invalid")
        missing = sorted(set(self.stems) - set(self.timing))
        self.assertEqual(
            missing,
            [],
            f"Windows timing file is missing {len(missing)} tracked module(s): {missing[:10]}",
        )
        self.assertGreaterEqual(self.timing["test_verify_handback"], 50.0)
        shared = load_timing_data(str(TIMING_PATH))
        self.assertLess(
            shared.get("test_verify_handback", 1.0),
            50.0,
            "Windows-measured test_verify_handback weight must not appear in shard-timing.json",
        )

    def test_windows_split_assigns_every_module_exactly_once(self):
        self.assertEqual(len(self.buckets), TOTAL_SHARDS, "Windows buckets not built")
        assigned = [name for bucket in self.buckets for name in bucket]
        self.assertEqual(sorted(assigned), self.stems)

    def test_windows_no_shard_exceeds_ceiling_and_shards_are_balanced(self):
        self.assertEqual(len(self.buckets), TOTAL_SHARDS, "Windows buckets not built")
        totals = [
            sum(self.timing.get(name, 1.0) for name in bucket)
            for bucket in self.buckets
        ]
        worst = max(totals)
        spread = worst - min(totals)
        self.assertLessEqual(
            worst,
            CEILING_S,
            f"heaviest Windows shard expects {worst:.1f}s, over {CEILING_S:.0f}s",
        )
        self.assertLessEqual(
            spread,
            25.0,
            f"Windows shard totals spread {spread:.1f}s exceeds 25s: {[round(t, 1) for t in totals]}",
        )

    def test_windows_top_heavyweights_land_in_separate_shards(self):
        self.assertEqual(len(self.buckets), TOTAL_SHARDS, "Windows buckets not built")
        owning_shards = {
            idx
            for idx, bucket in enumerate(self.buckets)
            for heavy in WINDOWS_HEAVYWEIGHTS
            if heavy in bucket
        }
        self.assertEqual(
            len(owning_shards),
            len(WINDOWS_HEAVYWEIGHTS),
            f"expected each Windows heavyweight in its own shard, got shards {sorted(owning_shards)}",
        )


if __name__ == "__main__":
    unittest.main()
