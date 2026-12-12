"""Behavioral tests for bench/rule_cache.py."""

import sys
import tempfile
import unittest
from pathlib import Path

_BENCH_DIR = str(Path(__file__).resolve().parent)
if _BENCH_DIR not in sys.path:
    sys.path.insert(0, _BENCH_DIR)

from rule_cache import RuleCache, failure_signature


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
            "2026-12-12T09:01:02Z rootdir: /tmp/pytest-of-alice/pytest-4/tmp_sandbox_11aa\n"
            '  File "/Users/alice/work/repo/pkg/parser.py", line 42, in parse_payload\n'
            '  File "/Users/alice/My Projects/repo/pkg/helper.py", line 11, in check\n'
            "FAILED /opt/ci/build_1/tests/test_parser.py::test_parse_payload - "
            "ValueError: invalid header on <Parser object at 0x7f8b1c2d3e40> "
            "ref 0xdeadbeef1234 in tmp99abc123\n"
            "pkg/parser.py:42: ValueError\n"
            "Step took 14.2ms\n"
            "========================= 1 failed in 0.07s =========================\n"
        )
        out_2 = (
            "======================= FAILURES =======================\n"
            "2026-12-12T11:45:59Z rootdir: C:\\Temp\\pytest-of-bob\\pytest-87\\tmp_sandbox_22bb\n"
            '  File "C:\\Program Files\\Work\\repo\\pkg\\parser.py", line 198, in parse_payload\n'
            '  File "D:\\runner\\build_9\\pkg\\helper.py", line 88, in check\n'
            "FAILED C:\\Users\\Mattt\\AppData\\Local\\Temp\\tmp8f3a1b2c\\tests\\test_parser.py::test_parse_payload - "
            "ValueError: invalid header on <Parser object at 0x000001A2B3C4D5E6> "
            "ref 0x112233445566 in tmp00def456\n"
            "pkg/parser.py:198:14: ValueError\n"
            "Step took 412.9 ms\n"
            "======================= 1 failed in 19.84s =======================\n"
        )
        self.assertEqual(failure_signature(1, out_1), failure_signature(1, out_2))

        base = (
            'File "/Users/alice/repo/mod.py", line 10, in run\n'
            "RuntimeError: failed <Obj at 0x7f0011223344> in tmp_abc123 after 0.15s\n"
        )
        # Path only
        self.assertEqual(
            failure_signature(1, base),
            failure_signature(1, base.replace("/Users/alice/repo/mod.py", "C:\\work\\bob\\mod.py")),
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


if __name__ == "__main__":
    unittest.main()
