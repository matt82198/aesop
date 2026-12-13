#!/usr/bin/env python3
"""Guard: .github/shard-timing.json must be populated and consumable by the runner.

An empty `{}` silently disables the timing-aware shard path in
tools/ci_shard_runner.py (main() falls back to round-robin when load_timing_data
returns a falsy value), so the CI shards stay unbalanced with no visible error.
"""
import json
import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
from tools.ci_shard_runner import load_timing_data  # noqa: E402

TIMING_PATH = REPO_ROOT / ".github" / "shard-timing.json"
WINDOWS_TIMING_PATH = REPO_ROOT / ".github" / "shard-timing-windows.json"


class TestShardTimingNonEmpty(unittest.TestCase):
    """The committed timing file must enable the timing-balanced shard path."""

    def setUp(self):
        self.raw = json.loads(TIMING_PATH.read_text(encoding="utf-8"))

    def test_file_is_non_empty_object(self):
        self.assertIsInstance(self.raw, dict)
        self.assertGreater(len(self.raw), 0, "shard-timing.json is {} -- timing path is inert")

    def test_runner_loader_accepts_file(self):
        loaded = load_timing_data(str(TIMING_PATH))
        self.assertTrue(loaded, "load_timing_data returned falsy; runner uses round-robin")

    def test_keys_are_existing_test_module_paths(self):
        for key in self.raw:
            self.assertTrue(key.startswith("tests/test_") and key.endswith(".py"), key)
            self.assertTrue((REPO_ROOT / key).is_file(), f"stale timing key: {key}")

    def test_values_are_non_negative_numbers(self):
        for key, value in self.raw.items():
            self.assertIsInstance(value, (int, float), key)
            self.assertNotIsInstance(value, bool, key)
            self.assertGreaterEqual(value, 0, key)

    def test_shared_timing_does_not_carry_windows_verify_handback_weight(self):
        # The Windows-measured figure (~68s) belongs only in shard-timing-windows.json.
        # The shared map feeds the Ubuntu shards and the local pre-push allocation.
        loaded = load_timing_data(str(TIMING_PATH))
        self.assertLess(
            loaded.get("test_verify_handback", 1.0),
            50.0,
            "Windows-measured test_verify_handback weight leaked into the shared shard-timing.json",
        )


class TestWindowsShardTimingNonEmpty(unittest.TestCase):
    """The Windows-specific shard timing file must be populated and consumable."""

    def test_windows_file_exists_and_is_non_empty(self):
        self.assertTrue(
            WINDOWS_TIMING_PATH.is_file(),
            f"missing Windows timing file: {WINDOWS_TIMING_PATH}",
        )
        raw = json.loads(WINDOWS_TIMING_PATH.read_text(encoding="utf-8"))
        self.assertIsInstance(raw, dict)
        self.assertGreater(len(raw), 0)
        for key, value in raw.items():
            self.assertTrue(key.startswith("tests/test_") and key.endswith(".py"), key)
            self.assertTrue((REPO_ROOT / key).is_file(), f"stale Windows timing key: {key}")
            self.assertIsInstance(value, (int, float), key)
            self.assertNotIsInstance(value, bool, key)
            self.assertGreaterEqual(value, 0, key)

    def test_windows_loader_accepts_and_differs_from_default_weights(self):
        win_loaded = load_timing_data(str(WINDOWS_TIMING_PATH))
        base_loaded = load_timing_data(str(TIMING_PATH))
        self.assertTrue(win_loaded, "load_timing_data returned falsy for Windows timing file")
        self.assertIn("test_verify_handback", win_loaded)
        self.assertGreaterEqual(win_loaded["test_verify_handback"], 50.0)
        self.assertNotEqual(
            win_loaded,
            base_loaded,
            "Windows timing map must carry Windows-measured weights, not duplicate shard-timing.json",
        )


if __name__ == "__main__":
    unittest.main()
