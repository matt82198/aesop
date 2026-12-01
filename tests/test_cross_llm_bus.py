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
        self.assertEqual([(e["from_agent"], e["to_agent"], e["body"]) for e in CrossLlmBus(env=env).poll()], [("codex", "agy", "fresh")])

    def test_human_legible_inbox_and_handback_summaries_without_wire_soup(self):
        aesop, claude, cond = self.root / "a3", self.root / "cl3", self.root / "co3"
        for p in (aesop / "state/chat", claude / "state/handbacks/s1", cond / "state/inbox-msgs"): p.mkdir(parents=True, exist_ok=True)
        hb_md = claude / "state/handbacks/s1/a112233445566-deadbeef.md"
        hb_md.write_text("# Handback\nFixed framing cap in PR #1531 and verified tests.\n", encoding="utf-8")
        (claude / "state/handbacks/s1/index.jsonl").write_text(
            json.dumps({"kind": "shape-confirmed", "agent_id": "a112233445566", "row_line": 1}) + "\n" +
            json.dumps({"ts": "2026-11-30T03:00:00Z", "agent_id": "a112233445566", "path": str(hb_md), "status": "DONE", "kind": "final"}) + "\n", encoding="utf-8")
        ib_md = cond / "state/inbox-msgs/20261130T030100.000000Z-codex-ef9ba35f.md"
        ib_md.write_text("Reviewed 3 PRs; all green.\n", encoding="utf-8")
        (cond / "state/ui-inbox.md").write_text(
            f"- [2026-11-30T03:01:00Z] codex: to=orchestrator Worker roster | body={ib_md} | 27 B | 1 lines | ef9ba35f\n"
            f"- [2026-11-30T03:16:00Z] codex: to=orchestrator Worker roster | body={ib_md} | 27 B | 1 lines | ef9ba35f\n"
            f"- [2026-11-30T03:17:00Z] agy: to=orchestrator [tui job=claude:orch-1234] say hi | body={ib_md} | 6 B | 1 lines | 53eae705\n", encoding="utf-8")
        events = CrossLlmBus(env={"AESOP_HOME": str(aesop), "AESOP_CLAUDE_HOME": str(claude), "AESOP_CONDUCTOR_HOME": str(cond)}).poll()
        self.assertEqual(len(events), 3)
        self.assertIn("Fixed framing cap", events[0]["body"])
        self.assertTrue("Worker roster" in events[1]["body"] and "Reviewed 3 PRs" in events[1]["body"] and ".md]" not in events[1]["body"] and "to=orchestrator" not in events[1]["body"])
        self.assertEqual((events[2]["from_agent"], events[2]["job_id"]), ("tui", "claude:orch-1234"))
