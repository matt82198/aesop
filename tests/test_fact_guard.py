#!/usr/bin/env python3
"""Tests for driver/fact_guard.py: read-provenance fact guard and lossless return digest."""
import sys, tempfile, unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
for _p in (REPO, REPO / "driver", REPO / "tests"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))
import fact_guard, turn_ptr_loop  # noqa: E402
from test_turn_ptr_loop import _LoopbackOllama  # noqa: E402
from turn_fake_server import closed_port  # noqa: E402

class FactGuardTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(); self.addCleanup(self._tmp.cleanup)
        self.env = {"AESOP_CAS_ROOT": str(Path(self._tmp.name) / "cas")}

    def test_filter_grounded_lines_drops_invented_hex_headings_and_unread_offsets(self):
        cas = turn_ptr_loop.get_cas(env=self.env)
        env_obj = cas.put("head: driver/turn.py\n" + ("a" * 20000) + "slice: offset 20100 PR #42 cafe1234\n" + ("b" * 25000) + "unread: 9876543 feedface\n", role="assistant")
        sliced = turn_ptr_loop.execute_ptr_tool({"name": "ptr_slice", "arguments": {"ptr_id": env_obj["ptr_id"], "start": 20000, "end": 20100}}, cas, [], env=self.env)
        corpus = fact_guard.build_allowed_corpus("check driver/turn.py", env_obj, [sliced["text"]])
        kept, dropped = fact_guard.filter_grounded_lines(["# Heading Forbidden", "SUMMARY: driver/turn.py verified at 20100 in #42 (cafe1234)", "CHANGES: cherry-picked deadbeef cleanly", "NEXT: inspect unread offset 9876543", "NEXT: touch driver/ghost.py"], corpus)
        self.assertEqual((kept, dropped), (["SUMMARY: driver/turn.py verified at 20100 in #42 (cafe1234)"], 4))

    def test_unverified_url_in_summary_is_dropped_and_grounded_url_kept(self):
        # Finding fact_guard.py:20 - URLs were stripped before the check, so an invented PR link survived.
        cas = turn_ptr_loop.get_cas(env=self.env)
        env_obj = cas.put("merged see https://example.test/pull/7 for detail\n", role="assistant")
        corpus = fact_guard.build_allowed_corpus("", env_obj, [])
        kept, dropped = fact_guard.filter_grounded_lines(["SUMMARY: see https://example.test/pull/42 for detail", "SUMMARY: see https://example.test/pull/7 for detail"], corpus)
        self.assertEqual((kept, dropped), (["SUMMARY: see https://example.test/pull/7 for detail"], 1))
    def test_signed_quantities_and_units_must_match_the_source(self):
        # Finding fact_guard.py:24 - "50ms" vs "50s" and "-1" vs "1" compared equal because sign and unit were dropped.
        cas = turn_ptr_loop.get_cas(env=self.env)
        env_obj = cas.put("build took 50ms\ndelta -1 lines\n", role="assistant")
        corpus = fact_guard.build_allowed_corpus("", env_obj, [])
        kept, dropped = fact_guard.filter_grounded_lines(["SUMMARY: build took 50s", "CHANGES: delta 1 lines", "NEXT: took 50ms", "CHANGES: delta -1 lines"], corpus)
        self.assertEqual((kept, dropped), (["NEXT: took 50ms", "CHANGES: delta -1 lines"], 2))
    def test_status_claim_must_match_recorded_outcome(self):
        # Finding fact_guard.py:45 - "SUMMARY: PASS" passed every set check when the recorded status was FAIL.
        cas = turn_ptr_loop.get_cas(env=self.env)
        env_obj = cas.put("build FAIL in driver/turn.py\n", role="assistant")
        corpus = fact_guard.build_allowed_corpus("", env_obj, [])
        kept, dropped = fact_guard.filter_grounded_lines(["SUMMARY: PASS build of driver/turn.py", "SUMMARY: FAIL build of driver/turn.py"], corpus)
        self.assertEqual((kept, dropped), (["SUMMARY: FAIL build of driver/turn.py"], 1))
    def test_warm_ps_selection_and_offline_direct_fallbacks(self):
        cas = turn_ptr_loop.get_cas(env=self.env)
        env_obj = cas.put("BUILD_OK driver/turn.py\npassed 12 tests\n", role="assistant")
        reply = {"message": {"role": "assistant", "content": "# Digest\nSUMMARY: driver/turn.py passed 12 tests\nCHANGES: merged deadbeef\n"}, "done": True}
        with _LoopbackOllama(lambda b, n: reply, ps_models=[{"name": "llama3:8b"}, {"name": "qwen2.5-coder:14b"}]) as srv:
            out = fact_guard.summarize_return_lossless(env_obj["ptr_id"], cas, ollama_url=srv.origin, connect=srv.connect)
            self.assertEqual([p["body"]["model"] for p in srv.posts], ["qwen2.5-coder:14b"])
            self.assertIn("SUMMARY: driver/turn.py passed 12 tests", out); self.assertNotIn("deadbeef", out); self.assertNotIn("# Digest", out)
        with _LoopbackOllama(lambda b, n: reply, ps_models=[]) as srv2:
            fact_guard.summarize_return_lossless(env_obj["ptr_id"], cas, ollama_url=srv2.origin, connect=srv2.connect)
            self.assertEqual([p["body"]["model"] for p in srv2.posts], ["qwen3-coder:30b"])
        for out in (fact_guard.summarize_return_lossless(env_obj["ptr_id"], cas, direct=True), fact_guard.summarize_return_lossless(env_obj["ptr_id"], cas, ollama_url=f"http://127.0.0.1:{closed_port()}")):
            self.assertIn(env_obj["ptr_id"], out); self.assertIn("BUILD_OK driver/turn.py", out); self.assertIn("MODEL_UNAVAILABLE: Qwen digest omitted", out)

    def test_lowercase_status_and_windows_paths_and_cross_file_pair_are_enforced(self):
        cas = turn_ptr_loop.get_cas(env=self.env)
        c1 = fact_guard.build_allowed_corpus("", cas.put("tests FAILED\n", role="assistant"), [])
        self.assertEqual(fact_guard.filter_grounded_lines(["SUMMARY: tests passed", "SUMMARY: tests failed"], c1), (["SUMMARY: tests failed"], 1))
        c2 = fact_guard.build_allowed_corpus("", cas.put("src\\config.py PASS\n", role="assistant"), [])
        self.assertEqual(fact_guard.filter_grounded_lines(["SUMMARY: backup\\config.py PASS", "SUMMARY: src\\config.py PASS"], c2), (["SUMMARY: src\\config.py PASS"], 1))
        c3 = fact_guard.build_allowed_corpus("", cas.put("lint.py PASS\ntests.py FAIL\n", role="assistant"), [])
        self.assertEqual(fact_guard.filter_grounded_lines(["SUMMARY: tests.py PASS", "SUMMARY: tests.py FAIL"], c3), (["SUMMARY: tests.py FAIL"], 1))

    def test_empty_chat_reply_degrades_to_fallback(self):
        cas = turn_ptr_loop.get_cas(env=self.env)
        env_obj = cas.put("BUILD_OK driver/turn.py\n", role="assistant")
        with _LoopbackOllama(lambda b, n: {}, ps_models=[{"name": "qwen2.5-coder:14b"}]) as srv:
            out = fact_guard.summarize_return_lossless(env_obj["ptr_id"], cas, ollama_url=srv.origin, connect=srv.connect)
            self.assertTrue(out.degraded)
            self.assertIn(fact_guard.MODEL_UNAVAILABLE_LINE, out)
        with _LoopbackOllama(lambda b, n: {"message": {"role": "assistant", "content": "   "}, "done": True}, ps_models=[{"name": "qwen2.5-coder:14b"}]) as srv2:
            out2 = fact_guard.summarize_return_lossless(env_obj["ptr_id"], cas, ollama_url=srv2.origin, connect=srv2.connect)
            self.assertTrue(out2.degraded)
            self.assertIn(fact_guard.MODEL_UNAVAILABLE_LINE, out2)

if __name__ == "__main__":
    unittest.main()
