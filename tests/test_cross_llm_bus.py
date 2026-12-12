import json, tempfile, unittest
from datetime import datetime, timezone
from pathlib import Path
from driver.cross_llm_bus import CrossLlmBus

class TestCrossLlmBus(unittest.TestCase):
    def setUp(self): self._tmp = tempfile.TemporaryDirectory(); self.root = Path(self._tmp.name)
    def tearDown(self): self._tmp.cleanup()

    def test_dedupe_correlate_redact_and_incremental_cursors(self):
        aesop, claude, cond = self.root / "a", self.root / "cl", self.root / "co"
        for p in (aesop / "state/chat", claude / "state/handbacks/sess-9", cond / "state"): p.mkdir(parents=True, exist_ok=True)
        tok_ghp, tok_gho, tok_sk = "gh" + "p_" + "A1b2C3d4E5f6", "gh" + "o_" + "X9y8Z7w6V5u4", "s" + "k-" + "Q1w2E3r4T5y6"
        t_ms = int(datetime(2026, 11, 30, 2, 0, 5, tzinfo=timezone.utc).timestamp() * 1000)
        (cond / "state/ui-inbox.md").write_text(
            f"- [2026-11-30T02:00:02Z] agy: to=tui | body=Ready aesop#42@deadbeef {tok_ghp} | 40 B | 1 lines | 11223344\n"
            f"- [2026-11-30T02:00:20Z] codex: to=orch job_id=job-77 | body=Started {tok_sk} | 20 B | 1 lines | 55667788\n", encoding="utf-8")
        (aesop / "state/chat/activity.jsonl").write_text(json.dumps({
            "job": "agy-1", "type": "start", "kind": "peer", "dir": "in", "from": "agy", "to": "tui", "ts": t_ms, "prompt": f"Ready aesop#42@deadbeef {tok_ghp}", "status": "ok"}) + "\n", encoding="utf-8")
        (claude / "state/handbacks/sess-9/index.jsonl").write_text(
            json.dumps({"id": "hb-1", "agent_id": "haiku-1", "in_reply_to_ptr": "job-77", "body": f"Reply {tok_gho}"}) + "\n" + json.dumps({"id": "hb-2", "agent_id": "haiku-2", "session_id": "sess-9", "body": "Note 1"}) + "\n", encoding="utf-8")
        (claude / "state/review-pipeline-outcomes.jsonl").write_text(
            json.dumps({"ts": "2026-11-30T02:01:00Z", "repo": "aesop", "pr": 42, "sha": "deadbeefcafe", "verdict": "APPROVED", "body": "ACR green"}) + "\n" + json.dumps({"ts": "2026-11-30T02:01:05Z", "session_id": "sess-9", "verdict": "INFO", "body": "Note 2"}) + "\n", encoding="utf-8")
        env = {"AESOP_HOME": str(aesop), "AESOP_CLAUDE_HOME": str(claude), "AESOP_CONDUCTOR_HOME": str(cond)}
        bus = CrossLlmBus(env=env); events = bus.poll()
        self.assertEqual((len([e for e in events if "Ready aesop#42@deadbeef" in e["body"]]), len(events)), (1, 6))
        find = lambda sub: next(e for e in events if sub in e["body"])
        self.assertTrue(find("Ready aesop#42@deadbeef")["correlation_id"] == find("ACR green")["correlation_id"] and find("Started")["correlation_id"] == find("Reply")["correlation_id"] and find("Note 1")["correlation_id"] == find("Note 2")["correlation_id"])
        blob = json.dumps(events)
        self.assertTrue(all(s not in blob for s in (tok_ghp, tok_gho, tok_sk)) and "[REDACTED]" in blob and (aesop / "state/bus/tui-cursors.json").is_file() and not (cond / "state/.ui-inbox-seen").exists())
        self.assertEqual(bus.poll(), [])
        with open(cond / "state/ui-inbox.md", "a", encoding="utf-8") as fh: fh.write("- [2026-11-30T02:05:00Z] agy: legacy ping\n")
        self.assertEqual([e["body"] for e in CrossLlmBus(env=env).poll()], ["legacy ping"])

    def test_cold_start_bounds_multi_mb_logs_under_frame_cap(self):
        aesop, claude, cond = self.root / "a2", self.root / "cl2", self.root / "co2"
        for p in (aesop / "state/chat", claude / "state", cond / "state"): p.mkdir(parents=True, exist_ok=True)
        (claude / "state/review-pipeline-outcomes.jsonl").write_text((json.dumps({"ts": "2026-11-30T02:00:00Z", "reviewer": "acr", "body": "x" * 1800}) + "\n") * 3000, encoding="utf-8")
        (cond / "state/ui-inbox.md").write_text(("- [2026-11-30T02:00:01Z] agy: to=orchestrator | body=" + ("y" * 300) + "\n") * 500, encoding="utf-8")
        env = {"AESOP_HOME": str(aesop), "AESOP_CLAUDE_HOME": str(claude), "AESOP_CONDUCTOR_HOME": str(cond)}
        events = CrossLlmBus(env=env).poll()
        self.assertTrue(0 < len(events) <= 80 and len(json.dumps(events).encode("utf-8")) < 262_144 and events[-1]["from_agent"] == events[-1]["sender"])
        self.assertEqual(CrossLlmBus(env=env).poll(), [])
        with open(cond / "state/ui-inbox.md", "a", encoding="utf-8") as fh: fh.write("- [2026-11-30T02:09:00Z] codex: to=agy fresh\n")
        self.assertEqual([(e["from_agent"], e["to_agent"], e["body"]) for e in CrossLlmBus(env=env).poll()], [("codex", "agy", "to=agy fresh")])

    def test_unicode_separator_and_damaged_neighbor_do_not_split_a_message(self):
        path = self.root / "rows"
        from driver.cross_llm_bus import tail_jsonl
        row = {"body": "one\u2028two"}
        raw = json.dumps(row, ensure_ascii=False).encode() + b"\n"
        path.write_bytes(b"\xff\n" + raw + b'{"partial":true}')
        self.assertEqual(tail_jsonl(path), [row])
        self.assertEqual(tail_jsonl(path, len(raw) + len(b'{"partial":true}')), [row])

    def test_cursor_advances_only_past_complete_lines(self):
        aesop, claude, cond = self.root / "a3", self.root / "cl3", self.root / "co3"
        for p in (aesop / "state/chat", claude / "state", cond / "state"): p.mkdir(parents=True, exist_ok=True)
        rec = lambda body: json.dumps({"ts": "2026-11-30T02:00:00Z", "reviewer": "acr", "body": body})
        outcomes = claude / "state/review-pipeline-outcomes.jsonl"
        outcomes.write_text(rec("first") + "\n" + rec("second")[:20], encoding="utf-8")
        env = {"AESOP_HOME": str(aesop), "AESOP_CLAUDE_HOME": str(claude), "AESOP_CONDUCTOR_HOME": str(cond)}
        bus = CrossLlmBus(env=env)
        self.assertEqual([e["body"] for e in bus.poll()], ["first"])
        with open(outcomes, "a", encoding="utf-8") as fh: fh.write(rec("second")[20:] + "\n")
        self.assertEqual([e["body"] for e in bus.poll()], ["second"])
        self.assertEqual(bus.poll(), [])

    def test_middle_skipped_when_file_grows_past_the_read_window_is_counted(self):
        """Between polls the reader reads at most a 64 KiB window at the end of the file. When
        the file grew by more than that, the skipped middle is counted on the bus (skipped_bytes)
        and logged, never dropped silently. A normal append skips nothing."""
        env = {"AESOP_HOME": str(self.root / "a4"), "AESOP_CLAUDE_HOME": str(self.root / "cl4"), "AESOP_CONDUCTOR_HOME": str(self.root / "co4")}
        bus = CrossLlmBus(env=env)
        feed = self.root / "feed.log"
        feed.write_text("".join("early %02d\n" % i for i in range(5)), encoding="utf-8")
        offsets = {}
        self.assertEqual(len(bus._tail(feed, offsets)), 5)
        before = feed.stat().st_size
        with open(feed, "a", encoding="utf-8") as fh:
            fh.write("".join("mid %06d xxxxxxxxxxxxxxxxxxxx\n" % i for i in range(8000)))
        size = feed.stat().st_size
        events = bus._tail(feed, offsets)
        self.assertEqual(bus.skipped_bytes, (size - 65536) - before)
        self.assertEqual(events[-1], "mid 007999 xxxxxxxxxxxxxxxxxxxx")
        with open(feed, "a", encoding="utf-8") as fh: fh.write("small tail\n")
        self.assertEqual(bus._tail(feed, offsets), ["small tail"])
        self.assertEqual(bus.skipped_bytes, (size - 65536) - before, "a normal append must not add skips")
