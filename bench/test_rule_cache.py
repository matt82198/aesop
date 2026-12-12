"""Behavioral tests for bench/rule_cache.py."""

import builtins
import contextlib
import os
import sys
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

_BENCH_DIR = str(Path(__file__).resolve().parent)
if _BENCH_DIR not in sys.path:
    sys.path.insert(0, _BENCH_DIR)

from rule_cache import RuleCache, failure_signature


def _posix_work_path(*parts: str) -> str:
    return "/".join(["", "srv", *parts])


def _win_work_path(drive: str, *parts: str) -> str:
    return "\\".join([drive + ":", *parts])


def _run_pair(fn_a, fn_b):
    """Run two callables from one start barrier and return (results, errors).

    No barrier wait is swallowed: a broken or timed-out barrier lands in errors.
    """
    start_gate = threading.Barrier(2, timeout=5)
    results = {}
    errors = []

    def worker(key, fn):
        try:
            start_gate.wait()
            results[key] = fn()
        except BaseException as exc:  # recorded; the caller asserts errors is empty
            errors.append((key, exc))

    threads = [
        threading.Thread(target=worker, args=("a", fn_a)),
        threading.Thread(target=worker, args=("b", fn_b)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    if any(thread.is_alive() for thread in threads):
        raise AssertionError("worker thread did not finish within 10s")
    return results, errors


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
        root_1 = "/".join(["", "var", "pytest-of-worker1", "pytest-4", "tmp_sandbox_11aa"])
        p1_parser = _posix_work_path("ci_alpha", "proj", "pkg", "parser.py")
        p1_helper = _posix_work_path("workspace alpha", "My Projects", "proj", "pkg", "helper.py")
        p1_test = "/".join(["", "opt", "ci", "build_1", "tests", "test_parser.py"])

        root_2 = _win_work_path("C", "Temp", "pytest-of-worker2", "pytest-87", "tmp_sandbox_22bb")
        p2_parser = _win_work_path("C", "work_alpha", "My Repo", "pkg", "parser.py")
        p2_helper = _win_work_path("D", "runner", "build_9", "pkg", "helper.py")
        p2_test = _win_work_path("D", "work_beta", "proj", "tests", "test_parser.py")

        out_1 = (
            "========================= FAILURES =========================\n"
            f"2026-12-12T09:01:02Z rootdir: {root_1}\n"
            f'  File "{p1_parser}", line 42, in parse_payload\n'
            f'  File "{p1_helper}", line 11, in check\n'
            f"FAILED {p1_test}::test_parse_payload - "
            "ValueError: invalid header on <Parser object at 0x7f8b1c2d3e40> "
            "ref 0xdeadbeef1234 in tmp99abc123\n"
            "pkg/parser.py:42: ValueError\n"
            "Step took 14.2ms\n"
            "========================= 1 failed in 0.07s =========================\n"
        )
        out_2 = (
            "======================= FAILURES =======================\n"
            f"2026-12-12T11:45:59Z rootdir: {root_2}\n"
            f'  File "{p2_parser}", line 198, in parse_payload\n'
            f'  File "{p2_helper}", line 88, in check\n'
            f"FAILED {p2_test}::test_parse_payload - "
            "ValueError: invalid header on <Parser object at 0x000001A2B3C4D5E6> "
            "ref 0x112233445566 in tmp00def456\n"
            "pkg/parser.py:198:14: ValueError\n"
            "Step took 412.9 ms\n"
            "======================= 1 failed in 19.84s =======================\n"
        )
        self.assertEqual(failure_signature(1, out_1), failure_signature(1, out_2))

        mod_path_posix = _posix_work_path("work_one", "proj", "mod.py")
        mod_path_win = _win_work_path("D", "work_two", "proj", "mod.py")
        mod_path_a = os.path.join(str(self.tmpdir), "alpha", "proj", "mod.py")
        mod_path_b = os.path.join(str(self.tmpdir), "beta", "other", "mod.py")

        base = (
            f'File "{mod_path_posix}", line 10, in run\n'
            "RuntimeError: failed <Obj at 0x7f0011223344> in tmp_abc123 after 0.15s\n"
        )
        # Path only (POSIX vs Windows, and two distinct tmpdir paths)
        self.assertEqual(
            failure_signature(1, base),
            failure_signature(
                1,
                base.replace(mod_path_posix, mod_path_win),
            ),
        )
        self.assertEqual(
            failure_signature(1, base.replace(mod_path_posix, mod_path_a)),
            failure_signature(1, base.replace(mod_path_posix, mod_path_b)),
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

        test_one = os.path.join(str(self.tmpdir), "run1", "test_one.py")
        test_two = os.path.join(str(self.tmpdir), "run1", "test_two.py")
        sig_file_a = failure_signature(1, f"FAILED {test_one} - AssertionError")
        sig_file_b = failure_signature(1, f"FAILED {test_two} - AssertionError")
        self.assertNotEqual(sig_file_a, sig_file_b)

        sig_tpl = failure_signature(1, "FAILED tests/test_x.py::test_template_render - TemplateError: bad")
        sig_tmp_word = failure_signature(1, "FAILED tests/test_x.py::test_temporary_cache - TemporaryError: bad")
        self.assertNotEqual(sig_tpl, sig_tmp_word)

        self.assertNotEqual(
            failure_signature(1, "RuntimeError: same output"),
            failure_signature(2, "RuntimeError: same output"),
        )

    def test_signature_keeps_identifiers_and_status_codes_distinct(self):
        self.assertNotEqual(
            failure_signature(1, "AssertionError: temp_dir must exist"),
            failure_signature(1, "AssertionError: temp_file must exist"),
        )
        self.assertNotEqual(
            failure_signature(1, "AssertionError: tmpfiles not cleaned"),
            failure_signature(1, "AssertionError: tmpdata not cleaned"),
        )
        self.assertNotEqual(
            failure_signature(1, "HTTPError: status:500"),
            failure_signature(1, "HTTPError: status:404"),
        )

    def test_digit_bearing_temp_identifier_stays_distinct(self):
        self.assertNotEqual(
            failure_signature(1, "AssertionError: temp_file12 missing"),
            failure_signature(1, "AssertionError: temp_file13 missing"),
        )

    def test_short_digit_tail_identifier_stays_distinct(self):
        self.assertNotEqual(
            failure_signature(1, "AssertionError: item1 failed"),
            failure_signature(1, "AssertionError: item2 failed"),
        )

    def test_long_digit_tail_identifier_stays_distinct(self):
        self.assertNotEqual(
            failure_signature(1, "AssertionError: shard_000123 missing"),
            failure_signature(1, "AssertionError: shard_000124 missing"),
        )

    def test_line_numbers_and_addresses_still_share_signature(self):
        self.assertEqual(
            failure_signature(1, 'File "pkg/mod.py", line 41, in run'),
            failure_signature(1, 'File "pkg/mod.py", line 97, in run'),
        )
        self.assertEqual(
            failure_signature(1, "RuntimeError: failed <Obj at 0x7f0011223344>"),
            failure_signature(1, "RuntimeError: failed <Obj at 0x7f00ffee9921>"),
        )

    def test_rule_text_with_unicode_line_separators_round_trips_as_one_rule(self):
        cache_path = self.tmpdir / "separators.jsonl"
        cache = RuleCache(cache_path)
        text = "Check header then body and\u0085trailer"

        rule_id = cache.store("sig-sep", text, "task-sep")
        self.assertEqual(cache.store("sig-sep", text, "task-sep"), rule_id)

        hits = cache.lookup("sig-sep")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["rule_text"], text)
        stats = RuleCache(cache_path).stats()
        self.assertEqual(stats["rule_count"], 1)
        self.assertEqual(stats["corrupt_lines"], 0)

    def test_rule_text_with_u2028_and_u2029_separators_round_trips_unchanged(self):
        cache_path = self.tmpdir / "line_separators.jsonl"
        cache = RuleCache(cache_path)
        text_ls = "Check header then body and trailer"
        text_ps = "Check header then body and trailer"

        id_ls = cache.store("sig-ls", text_ls, "task-ls")
        id_ps = cache.store("sig-ls", text_ps, "task-ps")
        self.assertNotEqual(id_ls, id_ps)
        self.assertEqual(cache.store("sig-ls", text_ls, "task-ls"), id_ls)

        hits = {hit["id"]: hit["rule_text"] for hit in cache.lookup("sig-ls")}
        self.assertEqual(hits, {id_ls: text_ls, id_ps: text_ps})
        stats = RuleCache(cache_path).stats()
        self.assertEqual(stats["rule_count"], 2)
        self.assertEqual(stats["corrupt_lines"], 0)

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

    def test_deleted_backing_file_returns_empty_and_does_not_recreate(self):
        cache_path = self.tmpdir / "deleted.jsonl"
        cache = RuleCache(cache_path)

        rule_id = cache.store("sig-del", "Rule stored before deletion", "task-del")
        hits = cache.lookup("sig-del")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["id"], rule_id)
        self.assertEqual(hits[0]["fires"], 1)
        self.assertTrue(cache_path.exists())

        cache_path.unlink()
        self.assertFalse(cache_path.exists())

        self.assertEqual(cache.lookup("sig-del"), [])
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
        self.assertEqual(cache.expire(max_idle_lookups=0), [])
        self.assertFalse(cache_path.exists())

    def test_two_instances_on_one_path_preserve_stores_and_fire_counts(self):
        cache_path = self.tmpdir / "concurrent_shared.jsonl"
        cache_a = RuleCache(cache_path)
        cache_b = RuleCache(cache_path)

        real_mkstemp = tempfile.mkstemp

        def hold_lock_briefly(*args, **kwargs):
            # Widen the window so the second writer arrives while the first holds the lock.
            time.sleep(0.05)
            return real_mkstemp(*args, **kwargs)

        with mock.patch("rule_cache.tempfile.mkstemp", side_effect=hold_lock_briefly):
            results, errors = _run_pair(
                lambda: cache_a.store("sig-shared", "Rule 1 from A", "task-a"),
                lambda: cache_b.store("sig-shared", "Rule 2 from B", "task-b"),
            )
        self.assertEqual(errors, [])
        id_1, id_2 = results["a"], results["b"]
        stats_after_store = RuleCache(cache_path).stats()
        self.assertEqual(stats_after_store["rule_count"], 2)
        self.assertIn(id_1, stats_after_store["per_rule_fires"])
        self.assertIn(id_2, stats_after_store["per_rule_fires"])

        with mock.patch("rule_cache.tempfile.mkstemp", side_effect=hold_lock_briefly):
            results, errors = _run_pair(
                lambda: cache_a.lookup("sig-shared"),
                lambda: cache_b.lookup("sig-shared"),
            )
        self.assertEqual(errors, [])
        stats_after_lookup = RuleCache(cache_path).stats()
        self.assertEqual(stats_after_lookup["per_rule_fires"][id_1], 2)
        self.assertEqual(stats_after_lookup["per_rule_fires"][id_2], 2)

    def test_negative_control_unlocked_cache_loses_a_store(self):
        cache_path = self.tmpdir / "unlocked.jsonl"
        cache_a = RuleCache(cache_path)
        cache_b = RuleCache(cache_path)
        both_read = threading.Barrier(2, timeout=5)
        real_mkstemp = tempfile.mkstemp

        def wait_until_both_read(*args, **kwargs):
            # Both writers have read the file before either one replaces it.
            both_read.wait()
            return real_mkstemp(*args, **kwargs)

        with mock.patch.object(RuleCache, "_file_lock", lambda _cache: contextlib.nullcontext()):
            with mock.patch("rule_cache.tempfile.mkstemp", side_effect=wait_until_both_read):
                _run_pair(
                    lambda: cache_a.store("sig-shared", "Rule 1 from A", "task-a"),
                    lambda: cache_b.store("sig-shared", "Rule 2 from B", "task-b"),
                )
        # With the lock patched out, the update is lost: only one of the two rules survives.
        self.assertEqual(RuleCache(cache_path).stats()["rule_count"], 1)

        seq_path = self.tmpdir / "seq_shared.jsonl"
        seq_a = RuleCache(seq_path)
        seq_b = RuleCache(seq_path)
        id_s1 = seq_a.store("sig-seq", "Seq rule 1", "task-1")
        id_s2 = seq_b.store("sig-other", "Seq rule 2", "task-2")
        seq_stats = RuleCache(seq_path).stats()
        self.assertEqual(seq_stats["rule_count"], 2)
        self.assertIn(id_s1, seq_stats["per_rule_fires"])
        self.assertIn(id_s2, seq_stats["per_rule_fires"])

        seq_a.lookup("sig-seq")
        seq_b.lookup("sig-seq")
        self.assertEqual(RuleCache(seq_path).stats()["per_rule_fires"][id_s1], 2)

    def test_stale_lock_is_broken_and_fresh_lock_times_out_cleanly(self):
        cache_dir = self.tmpdir / "locks"
        cache_path = cache_dir / "rules.jsonl"
        cache = RuleCache(cache_path, lock_timeout=0.5, stale_lock_age=10.0)

        cache_dir.mkdir(parents=True, exist_ok=True)
        cache.lock_path.write_text("stale\n", encoding="utf-8")
        stale_ts = time.time() - 30.0
        os.utime(cache.lock_path, (stale_ts, stale_ts))

        rule_id = cache.store("sig-stale", "Recovered after stale lock", "task-s")
        self.assertFalse(cache.lock_path.exists())
        hits = cache.lookup("sig-stale")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["id"], rule_id)
        self.assertEqual(hits[0]["fires"], 1)
        self.assertFalse(cache.lock_path.exists())

        cache.lock_path.write_text("active\n", encoding="utf-8")
        try:
            short_cache = RuleCache(cache_path, lock_timeout=0.06, stale_lock_age=60.0)
            with self.assertRaises(TimeoutError):
                short_cache.store("sig-blocked", "Blocked rule", "task-b")
        finally:
            if cache.lock_path.exists():
                cache.lock_path.unlink()

        stats_after_timeout = RuleCache(cache_path).stats()
        self.assertEqual(stats_after_timeout["rule_count"], 1)
        self.assertEqual(stats_after_timeout["per_rule_fires"], {rule_id: 1})


    def test_windows_permission_error_breaks_stale_lock(self):
        cache_dir = self.tmpdir / "winlock"
        cache_path = cache_dir / "rules.jsonl"
        cache = RuleCache(cache_path, lock_timeout=0.5, stale_lock_age=10.0)

        cache_dir.mkdir(parents=True, exist_ok=True)
        cache.lock_path.write_text("stale\n", encoding="utf-8")
        stale_ts = time.time() - 30.0
        os.utime(cache.lock_path, (stale_ts, stale_ts))

        real_open = os.open
        lock_str = str(cache.lock_path)
        raised = []

        def permission_error_while_lock_exists(path, flags, *args, **kwargs):
            if str(path) == lock_str and (flags & os.O_EXCL) and os.path.exists(lock_str):
                raised.append(path)
                raise PermissionError(13, "simulated Windows sharing violation", path)
            return real_open(path, flags, *args, **kwargs)

        with mock.patch("rule_cache._IS_WINDOWS", True, create=True):
            with mock.patch("rule_cache.os.open", side_effect=permission_error_while_lock_exists):
                rule_id = cache.store("sig-winlock", "Rule after Windows lock", "task-w")

        self.assertGreaterEqual(len(raised), 1)
        self.assertFalse(cache.lock_path.exists())
        hits = RuleCache(cache_path).lookup("sig-winlock")
        self.assertEqual([h["id"] for h in hits], [rule_id])


if __name__ == "__main__":
    unittest.main()
