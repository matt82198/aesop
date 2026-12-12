"""Behavioral tests for bench/rule_cache.py."""

import builtins
import os
import sys
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

_BENCH_DIR = str(Path(__file__).resolve().parent)
if _BENCH_DIR not in sys.path:
    sys.path.insert(0, _BENCH_DIR)

from rule_cache import RuleCache, failure_signature


class _MidWriteFailWrapper:
    """File-handle proxy that writes partial bytes then raises OSError."""

    def __init__(self, fh):
        self._fh = fh

    def write(self, data):
        if data:
            self._fh.write(data[: min(8, len(data))])
            self._fh.flush()
        raise OSError("simulated mid-write failure")

    def __enter__(self):
        self._fh.__enter__()
        return self

    def __exit__(self, exc_type, exc, tb):
        return self._fh.__exit__(exc_type, exc, tb)

    def __getattr__(self, name):
        return getattr(self._fh, name)


class RuleCacheTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmpdir = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_empty_output_signature_depends_on_exit_code_only(self):
        sig1 = failure_signature(1, "")
        self.assertIsInstance(sig1, str)
        self.assertTrue(len(sig1) > 0)
        self.assertEqual(sig1, failure_signature(1, ""))
        self.assertEqual(sig1, failure_signature(1, "   \n\t  "))
        self.assertNotEqual(sig1, failure_signature(2, ""))
        self.assertNotEqual(sig1, failure_signature(1, "ValueError: boom"))

    def test_signature_stability_across_paths_lines_addresses_timings_and_tempdirs(self):
        out_1 = (
            "========================= FAILURES =========================\n"
            "2026-12-12T09:01:02Z rootdir: /tmp/pytest-of-example-user/pytest-4/tmp_sandbox_11aa\n"
            '  File "/home/example-user/proj/pkg/parser.py", line 42, in parse_payload\n'
            '  File "/Users/example-user/My Projects/proj/pkg/helper.py", line 11, in check\n'
            "FAILED /opt/ci/build_1/tests/test_parser.py::test_parse_payload - "
            "ValueError: invalid header on <Parser object at 0x7f8b1c2d3e40> "
            "ref 0xdeadbeef1234 in tmp99abc123\n"
            "pkg/parser.py:42: ValueError\n"
            "Step took 14.2ms\n"
            "========================= 1 failed in 0.07s =========================\n"
        )
        out_2 = (
            "======================= FAILURES =======================\n"
            "2026-12-12T11:45:59Z rootdir: C:\\Temp\\pytest-of-example-user\\pytest-87\\tmp_sandbox_22bb\n"
            '  File "C:\\Program Files\\Work\\repo\\pkg\\parser.py", line 198, in parse_payload\n'
            '  File "D:\\runner\\build_9\\pkg\\helper.py", line 88, in check\n'
            "FAILED C:\\Users\\example-user\\proj\\tests\\test_parser.py::test_parse_payload - "
            "ValueError: invalid header on <Parser object at 0x000001A2B3C4D5E6> "
            "ref 0x112233445566 in tmp00def456\n"
            "pkg/parser.py:198:14: ValueError\n"
            "Step took 412.9 ms\n"
            "======================= 1 failed in 19.84s =======================\n"
        )
        self.assertEqual(failure_signature(1, out_1), failure_signature(1, out_2))

        base = (
            'File "/home/example-user/proj/mod.py", line 10, in run\n'
            "RuntimeError: failed <Obj at 0x7f0011223344> in tmp_abc123 after 0.15s\n"
        )
        # Path only
        self.assertEqual(
            failure_signature(1, base),
            failure_signature(
                1,
                base.replace(
                    "/home/example-user/proj/mod.py",
                    "C:\\Users\\example-user\\proj\\mod.py",
                ),
            ),
        )
        # Line number only
        self.assertEqual(
            failure_signature(1, base),
            failure_signature(1, base.replace("line 10", "line 512")),
        )
        # Memory address only
        self.assertEqual(
            failure_signature(1, base),
            failure_signature(1, base.replace("0x7f0011223344", "0x000001ff99887766")),
        )
        # Timing only
        self.assertEqual(
            failure_signature(1, base),
            failure_signature(1, base.replace("0.15s", "12.8 seconds")),
        )
        # Temp-dir name only
        self.assertEqual(
            failure_signature(1, base),
            failure_signature(1, base.replace("tmp_abc123", "tmp_xyz987")),
        )

    def test_signature_separation_across_exceptions_test_names_and_exit_codes(self):
        sig_val = failure_signature(1, "ValueError: bad value")
        sig_type = failure_signature(1, "TypeError: bad value")
        sig_key = failure_signature(1, "KeyError: 'bad value'")
        self.assertEqual(len({sig_val, sig_type, sig_key}), 3)

        sig_test_a = failure_signature(1, "FAILED tests/test_parser.py::test_parse_int - AssertionError")
        sig_test_b = failure_signature(1, "FAILED tests/test_parser.py::test_parse_float - AssertionError")
        self.assertNotEqual(sig_test_a, sig_test_b)

        sig_file_a = failure_signature(1, "FAILED /tmp/run1/test_one.py - AssertionError")
        sig_file_b = failure_signature(1, "FAILED /tmp/run1/test_two.py - AssertionError")
        self.assertNotEqual(sig_file_a, sig_file_b)

        sig_tpl = failure_signature(1, "FAILED tests/test_x.py::test_template_render - TemplateError: bad")
        sig_tmp_word = failure_signature(1, "FAILED tests/test_x.py::test_temporary_cache - TemporaryError: bad")
        self.assertNotEqual(sig_tpl, sig_tmp_word)

        self.assertNotEqual(
            failure_signature(1, "RuntimeError: same output"),
            failure_signature(2, "RuntimeError: same output"),
        )

    def test_fresh_cache_returns_nothing_and_creates_file_only_on_first_store(self):
        cache_path = self.tmpdir / "nested" / "dir" / "rules.jsonl"
        cache = RuleCache(cache_path)

        self.assertFalse(cache_path.exists())
        self.assertEqual(cache.lookup("sig-x"), [])
        self.assertEqual(cache.lookup("sig-y"), [])
        self.assertFalse(cache_path.exists())
        self.assertEqual(
            cache.stats(),
            {
                "rule_count": 0,
                "total_fires": 0,
                "per_rule_fires": {},
                "corrupt_lines": 0,
            },
        )

        rule_id = cache.store("sig-x", "Check empty list first", "task-001")
        self.assertIsInstance(rule_id, str)
        self.assertTrue(len(rule_id) > 0)
        self.assertTrue(cache_path.exists())

    def test_lookup_returns_matching_signature_only(self):
        cache_path = self.tmpdir / "rules.jsonl"
        cache = RuleCache(cache_path)

        id_x1 = cache.store("sig-x", "Validate header before decode", "task-1")
        id_x2 = cache.store("sig-x", "Handle empty body gracefully", "task-2")
        id_y1 = cache.store("sig-y", "Close file descriptor in finally", "task-3")

        hits = cache.lookup("sig-x")
        self.assertEqual(len(hits), 2)
        self.assertEqual([h["id"] for h in hits], [id_x1, id_x2])
        for hit in hits:
            self.assertEqual(
                set(hit.keys()),
                {"id", "signature", "rule_text", "source_task", "fires"},
            )
            self.assertEqual(hit["signature"], "sig-x")
            self.assertEqual(hit["fires"], 1)

        stats = cache.stats()
        self.assertEqual(stats["per_rule_fires"][id_x1], 1)
        self.assertEqual(stats["per_rule_fires"][id_x2], 1)
        self.assertEqual(stats["per_rule_fires"][id_y1], 0)
        self.assertEqual(cache.lookup("sig-unknown"), [])

    def test_fire_counts_persist_across_cache_instances(self):
        cache_path = self.tmpdir / "persist.jsonl"
        cache1 = RuleCache(cache_path)
        rule_id = cache1.store("sig-p", "Always specify encoding='utf-8'", "task-02")

        first = cache1.lookup("sig-p")
        second = cache1.lookup("sig-p")
        self.assertEqual(first[0]["fires"], 1)
        self.assertEqual(second[0]["fires"], 2)

        cache2 = RuleCache(cache_path)
        stats2 = cache2.stats()
        self.assertEqual(stats2["total_fires"], 2)
        self.assertEqual(stats2["per_rule_fires"][rule_id], 2)

        third = cache2.lookup("sig-p")
        self.assertEqual(third[0]["fires"], 3)

        cache3 = RuleCache(cache_path)
        self.assertEqual(cache3.stats()["per_rule_fires"][rule_id], 3)

    def test_repeat_store_does_not_duplicate(self):
        cache_path = self.tmpdir / "dedup.jsonl"
        cache = RuleCache(cache_path)

        id1 = cache.store("sig-dup", "Guard against zero divisor", "task-a")
        cache.lookup("sig-dup")
        id2 = cache.store("sig-dup", "Guard against zero divisor", "task-b")

        self.assertEqual(id1, id2)
        stats = cache.stats()
        self.assertEqual(stats["rule_count"], 1)
        self.assertEqual(stats["per_rule_fires"][id1], 1)

        id_other = cache.store("sig-other", "Guard against zero divisor", "task-b")
        self.assertNotEqual(id1, id_other)
        self.assertEqual(cache.stats()["rule_count"], 2)

    def test_expire_drops_rules_idle_for_max_idle_lookups(self):
        cache_path = self.tmpdir / "expire.jsonl"
        cache = RuleCache(cache_path)

        id_idle = cache.store("sig-idle", "Rule that stops firing", "task-1")
        id_active = cache.store("sig-active", "Rule that keeps firing", "task-2")

        # Lookup 1: active fires; idle has missed 1 lookup.
        cache.lookup("sig-active")
        # Lookup 2: unrelated signature; active idle 1, idle missed 2.
        cache.lookup("sig-unrelated")
        self.assertEqual(cache.expire(max_idle_lookups=3), [])

        # Lookup 3: active fires; idle has now missed the last 3 lookups.
        cache.lookup("sig-active")
        dropped = cache.expire(max_idle_lookups=3)
        self.assertEqual(dropped, [id_idle])

        self.assertEqual(cache.lookup("sig-idle"), [])
        reloaded = RuleCache(cache_path)
        reloaded_stats = reloaded.stats()
        self.assertEqual(reloaded_stats["rule_count"], 1)
        self.assertIn(id_active, reloaded_stats["per_rule_fires"])
        self.assertNotIn(id_idle, reloaded_stats["per_rule_fires"])

    def test_corrupt_line_is_skipped_and_counted_in_stats(self):
        cache_path = self.tmpdir / "corrupt.jsonl"
        cache = RuleCache(cache_path)
        id_ok = cache.store("sig-ok", "Valid cached rule", "task-1")

        with open(cache_path, "a", encoding="utf-8") as fh:
            fh.write("{not-json\n")
            fh.write("[1, 2]\n")
            fh.write('{"missing": "fields"}\n')
            fh.write("\n")

        self.assertEqual(cache.stats()["corrupt_lines"], 3)

        cache2 = RuleCache(cache_path)
        stats2 = cache2.stats()
        self.assertEqual(stats2["corrupt_lines"], 3)
        self.assertEqual(stats2["rule_count"], 1)

        hits = cache2.lookup("sig-ok")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["id"], id_ok)
        self.assertEqual(hits[0]["fires"], 1)
        self.assertEqual(cache2.stats()["corrupt_lines"], 3)

    def test_every_write_uses_temp_file_in_same_dir_and_os_replace(self):
        cache_dir = self.tmpdir / "atomic"
        cache_path = cache_dir / "rules.jsonl"
        cache = RuleCache(cache_path)

        truncating_cache_opens = []
        replace_calls = []
        real_open = builtins.open
        real_replace = os.replace

        def checked_open(file, mode="r", *args, **kwargs):
            if not isinstance(file, int):
                target = Path(file)
                if any(flag in mode for flag in ("w", "a", "x", "+")):
                    if target.resolve() == cache_path.resolve():
                        truncating_cache_opens.append(mode)
            return real_open(file, mode, *args, **kwargs)

        def checked_replace(src, dst):
            src_path = Path(src)
            dst_path = Path(dst)
            prior_text = (
                cache_path.read_text(encoding="utf-8") if cache_path.exists() else None
            )
            replace_calls.append((src_path, dst_path, src_path.exists(), prior_text))
            return real_replace(src, dst)

        with mock.patch("builtins.open", side_effect=checked_open):
            with mock.patch("rule_cache.os.replace", side_effect=checked_replace):
                # 1. Initial store creating cache file
                id_1 = cache.store("sig-1", "First rule", "task-1")
                self.assertEqual(truncating_cache_opens, [])
                self.assertEqual(len(replace_calls), 1)
                src, dst, src_exists, prior_text = replace_calls[-1]
                self.assertTrue(src_exists)
                self.assertNotEqual(src.resolve(), cache_path.resolve())
                self.assertEqual(src.parent.resolve(), cache_dir.resolve())
                self.assertEqual(dst.resolve(), cache_path.resolve())
                self.assertIsNone(prior_text)
                self.assertEqual([p.name for p in cache_dir.iterdir()], [cache_path.name])

                # 2. Second store updating populated cache file
                snapshot_after_store1 = cache_path.read_text(encoding="utf-8")
                id_2 = cache.store("sig-2", "Second rule", "task-2")
                self.assertEqual(truncating_cache_opens, [])
                self.assertEqual(len(replace_calls), 2)
                src, dst, src_exists, prior_text = replace_calls[-1]
                self.assertTrue(src_exists)
                self.assertNotEqual(src.resolve(), cache_path.resolve())
                self.assertEqual(src.parent.resolve(), cache_dir.resolve())
                self.assertEqual(dst.resolve(), cache_path.resolve())
                self.assertEqual(prior_text, snapshot_after_store1)
                self.assertEqual([p.name for p in cache_dir.iterdir()], [cache_path.name])

                # 3. Lookup fire-count update
                snapshot_before_lookup = cache_path.read_text(encoding="utf-8")
                hits = cache.lookup("sig-1")
                self.assertEqual(len(hits), 1)
                self.assertEqual(hits[0]["id"], id_1)
                self.assertEqual(hits[0]["fires"], 1)
                self.assertEqual(truncating_cache_opens, [])
                self.assertEqual(len(replace_calls), 3)
                src, dst, src_exists, prior_text = replace_calls[-1]
                self.assertTrue(src_exists)
                self.assertNotEqual(src.resolve(), cache_path.resolve())
                self.assertEqual(src.parent.resolve(), cache_dir.resolve())
                self.assertEqual(dst.resolve(), cache_path.resolve())
                self.assertEqual(prior_text, snapshot_before_lookup)
                self.assertEqual([p.name for p in cache_dir.iterdir()], [cache_path.name])

                # 4. Expire dropping idle rule
                snapshot_before_expire = cache_path.read_text(encoding="utf-8")
                dropped = cache.expire(max_idle_lookups=1)
                self.assertEqual(dropped, [id_2])
                self.assertEqual(truncating_cache_opens, [])
                self.assertEqual(len(replace_calls), 4)
                src, dst, src_exists, prior_text = replace_calls[-1]
                self.assertTrue(src_exists)
                self.assertNotEqual(src.resolve(), cache_path.resolve())
                self.assertEqual(src.parent.resolve(), cache_dir.resolve())
                self.assertEqual(dst.resolve(), cache_path.resolve())
                self.assertEqual(prior_text, snapshot_before_expire)
                self.assertEqual([p.name for p in cache_dir.iterdir()], [cache_path.name])

    def test_mid_write_failure_preserves_cache_and_leaves_no_temp_file(self):
        cache_dir = self.tmpdir / "crash_safe"
        cache_path = cache_dir / "rules.jsonl"
        cache = RuleCache(cache_path)

        id_a = cache.store("sig-a", "First durable rule", "task-a")
        id_b = cache.store("sig-b", "Second durable rule", "task-b")
        cache.lookup("sig-a")

        expected_raw = cache_path.read_text(encoding="utf-8")
        expected_stats = RuleCache(cache_path).stats()
        self.assertEqual(expected_stats["rule_count"], 2)
        self.assertEqual(expected_stats["per_rule_fires"], {id_a: 1, id_b: 0})

        @contextmanager
        def fail_mid_write():
            real_open = builtins.open
            real_fdopen = os.fdopen

            def failing_open(file, mode="r", *args, **kwargs):
                fh = real_open(file, mode, *args, **kwargs)
                if "w" in mode:
                    return _MidWriteFailWrapper(fh)
                return fh

            def failing_fdopen(fd, mode="r", *args, **kwargs):
                fh = real_fdopen(fd, mode, *args, **kwargs)
                if "w" in mode:
                    return _MidWriteFailWrapper(fh)
                return fh

            with mock.patch("builtins.open", side_effect=failing_open):
                with mock.patch("rule_cache.os.fdopen", side_effect=failing_fdopen):
                    yield

        # Interrupted lookup must not truncate or erase the populated cache
        with fail_mid_write():
            with self.assertRaises(OSError):
                cache.lookup("sig-a")
        self.assertEqual(RuleCache(cache_path).stats(), expected_stats)
        self.assertEqual(cache_path.read_text(encoding="utf-8"), expected_raw)
        self.assertEqual([p.name for p in cache_dir.iterdir()], [cache_path.name])
        self.assertEqual(cache.stats(), expected_stats)

        # Interrupted store must preserve existing rules and leave no temp file
        with fail_mid_write():
            with self.assertRaises(OSError):
                cache.store("sig-c", "Third rule that fails mid-write", "task-c")
        self.assertEqual(RuleCache(cache_path).stats(), expected_stats)
        self.assertEqual(cache_path.read_text(encoding="utf-8"), expected_raw)
        self.assertEqual([p.name for p in cache_dir.iterdir()], [cache_path.name])
        self.assertEqual(cache.stats(), expected_stats)

        # Interrupted expire must preserve existing rules and leave no temp file
        with fail_mid_write():
            with self.assertRaises(OSError):
                cache.expire(max_idle_lookups=1)
        self.assertEqual(RuleCache(cache_path).stats(), expected_stats)
        self.assertEqual(cache_path.read_text(encoding="utf-8"), expected_raw)
        self.assertEqual([p.name for p in cache_dir.iterdir()], [cache_path.name])
        self.assertEqual(cache.stats(), expected_stats)

        # Failure in os.replace itself must preserve existing cache and clean up temp file
        with mock.patch(
            "rule_cache.os.replace", side_effect=OSError("simulated replace failure")
        ):
            with self.assertRaises(OSError):
                cache.lookup("sig-a")
        self.assertEqual(RuleCache(cache_path).stats(), expected_stats)
        self.assertEqual(cache_path.read_text(encoding="utf-8"), expected_raw)
        self.assertEqual([p.name for p in cache_dir.iterdir()], [cache_path.name])
        self.assertEqual(cache.stats(), expected_stats)

        # Brand-new cache failing mid-write on first store leaves no file or temp file
        fresh_dir = self.tmpdir / "fresh_fail"
        fresh_path = fresh_dir / "rules.jsonl"
        fresh_cache = RuleCache(fresh_path)
        with fail_mid_write():
            with self.assertRaises(OSError):
                fresh_cache.store("sig-fresh", "Rule on fresh cache", "task-fresh")
        self.assertFalse(fresh_path.exists())
        self.assertEqual(list(fresh_dir.iterdir()), [])
        self.assertEqual(fresh_cache.stats()["rule_count"], 0)

        # Subsequent normal lookup succeeds cleanly after failures
        hits = cache.lookup("sig-a")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["fires"], 2)
        self.assertEqual(RuleCache(cache_path).stats()["per_rule_fires"][id_a], 2)
        self.assertEqual([p.name for p in cache_dir.iterdir()], [cache_path.name])


if __name__ == "__main__":
    unittest.main()
