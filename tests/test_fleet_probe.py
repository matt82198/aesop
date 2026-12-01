import io, json, os, sqlite3, tempfile, unittest
from contextlib import closing, redirect_stdout
from pathlib import Path
from unittest.mock import patch
from driver.fleet_probe import collect_workers, main

class TestFleetProbe(unittest.TestCase):
    def setUp(self): self._tmp = tempfile.TemporaryDirectory(); self.root = Path(self._tmp.name)
    def tearDown(self): self._tmp.cleanup()

    def test_collects_all_six_surfaces_readonly_and_untouched_locks(self):
        aesop, claude, codex, cond = self.root / "a", self.root / "cl", self.root / "cx", self.root / "co"
        lane = claude / "state/codex-lanes/run-xyz789"
        for p in (aesop / "state/chat", aesop / "state/agy-lanes", lane, claude / "sessions", claude / "state/lane-holdings", claude / "projects/p1", claude / "state/handbacks/s1", codex, cond / "state/peer-assignments"):
            p.mkdir(parents=True, exist_ok=True)
        (aesop / "state/chat/activity.jsonl").write_text('{"job":"j1","type":"start","ts":1000,"from":"tui","model":"qwen3-coder:30b","prompt":"hi"}\n', encoding="utf-8")
        with closing(sqlite3.connect(codex / "state_5.sqlite")) as c:
            c.execute("CREATE TABLE threads (id TEXT, archived INTEGER, source TEXT)")
            c.executemany("INSERT INTO threads VALUES (?, ?, ?)", [("abcd1234-5678", 0, "cli"), ("99990000-guard", 0, "guardian_review")]); c.commit()
        with closing(sqlite3.connect(codex / "thread_history_1.sqlite")) as c:
            c.execute("CREATE TABLE thread_turns (id TEXT, thread_id TEXT, status TEXT)"); c.execute("CREATE TABLE thread_items (id TEXT, thread_id TEXT, type TEXT, status TEXT)")
            c.execute("INSERT INTO thread_turns VALUES ('t1', 'abcd1234-5678', 'in_progress')"); c.execute("INSERT INTO thread_items VALUES ('i1', 'abcd1234-5678', 'tool_call', 'running')"); c.commit()
        with closing(sqlite3.connect(codex / "queue_1.sqlite")) as c:
            c.execute("CREATE TABLE queued_items (id TEXT, thread_id TEXT, status TEXT)"); c.commit()
        (lane / "lane.json").write_text('{"run_id":"run-xyz789"}', encoding="utf-8"); (lane / "pid").write_text(str(os.getpid()), encoding="utf-8"); (lane / "events.jsonl").write_text('{"type":"turn.started"}\n', encoding="utf-8")
        (aesop / "peers.json").write_text(json.dumps({"codex_app_thread": "abcd1234-5678", "agy_pid": os.getpid(), "codex_handoff_dir": str(self.root)}), encoding="utf-8")
        (cond / "state/peer-assignments/agy-dead.pid").write_text("99999999", encoding="utf-8")
        (aesop / "state/agy-lanes/pool-state.json").write_text('{"slots":[{"slot":1,"status":"staggered","launch_at_ms":55000},{"slot":2,"status":"idle","launch_at_ms":0}]}', encoding="utf-8")
        (claude / "sessions/57680.json").write_text('{"pid":57680,"session_id":"s1","busy":true}', encoding="utf-8"); (claude / "state/context-usage.json").write_text('{"ctx_pct":64}', encoding="utf-8")
        (claude / "state/lane-holdings/h1.json").write_text('{"session_id":"s1","live":[{"agent_id":"f00baa99"}]}', encoding="utf-8")
        (claude / "projects/p1/agent-f00baa99.jsonl").write_text('{"message":{"content":[{"type":"tool_use","name":"Bash"}]}}\n', encoding="utf-8")
        (claude / "state/handbacks/s1/index.jsonl").write_text('{"id":"hb1","acked":false}\n', encoding="utf-8")
        env = {"AESOP_HOME": str(aesop), "AESOP_CLAUDE_HOME": str(claude), "AESOP_CODEX_HOME": str(codex), "AESOP_CONDUCTOR_HOME": str(cond)}
        ps = {"models": [{"name": "qwen3-coder:30b", "size_vram": 19000000000, "context_length": 32768}]}
        workers = collect_workers(env=env, now_ms=50000, ollama_get=lambda url: ps if url.endswith("/api/ps") else {})
        by_id = {w["worker_id"]: w for w in workers}
        self.assertEqual({w["surface"] for w in workers}, {"qwen", "codex-app", "codex-cli", "agy-interactive", "agy-cli", "claude"})
        self.assertEqual((by_id["qwen:30b"]["status"], by_id["qwen:30b"]["metrics"]), ("streaming", {"vram_bytes": 19000000000, "ctx_window": 32768}))
        self.assertTrue(by_id["codex-app:abcd1234"]["status"] == "tool_use" and "codex-app:99990000" not in by_id)
        self.assertTrue(by_id["codex-cli:xyz789"]["status"] == "streaming" and not (lane / "follow.lock").exists() and not (lane / "follow.offset").exists())
        self.assertTrue("agy:interactive-1" in by_id and "agy:interactive-2" not in by_id)
        self.assertEqual((by_id["agy-cli:slot-1"]["status"], by_id["agy-cli:slot-1"]["cooldown_remaining_ms"]), ("staggered", 5000))
        self.assertEqual((by_id["claude:orch"]["status"], by_id["claude:orch"]["ctx_pct"]), ("streaming", 64))
        self.assertEqual((by_id["claude:haiku-f00baa"]["status"], by_id["claude:haiku-f00baa"]["unacked_handbacks"]), ("tool_use", 1))

    def test_offline_codex_bounds_stale_holdings_and_normalized_fields(self):
        aesop, claude, codex, cond = self.root / "a2", self.root / "cl2", self.root / "cx2", self.root / "co2"
        for p in (aesop, claude / "sessions", claude / "state/lane-holdings", claude / "projects/C--u/live-s/subagents", codex, cond / "state/peer-assignments"): p.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(codex / "state_5.sqlite")) as c:
            c.execute("CREATE TABLE threads (id TEXT, archived INTEGER, updated_at_ms INTEGER, source TEXT)"); c.executemany("INSERT INTO threads VALUES (?, 0, ?, 'cli')", [(f"tid-{i:04d}", 1000 + i) for i in range(20)]); c.commit()
        with closing(sqlite3.connect(codex / "thread_history_1.sqlite")) as c:
            c.execute("CREATE TABLE thread_turns (thread_id TEXT, status TEXT)"); c.execute("CREATE TABLE thread_items (thread_id TEXT, item_type TEXT, item_json TEXT, completed_at_ms INTEGER)")
            c.execute("INSERT INTO thread_turns VALUES ('tid-0019', 'in_progress')"); c.execute("INSERT INTO thread_items VALUES ('tid-0019', 'command_execution', ?, NULL)", ("z" * 9000,)); c.commit()
        (claude / "sessions/1.json").write_text(json.dumps({"pid": os.getpid(), "sessionId": "live-s", "status": "busy"}), encoding="utf-8")
        (claude / "state/lane-holdings/live-s.json").write_text('{"session":"live-s","live":[{"agent_id":"aa11bb22"}]}', encoding="utf-8")
        (claude / "state/lane-holdings/stale-old.json").write_text('{"session":"dead-s","live":[{"agent_id":"dead9999"}]}', encoding="utf-8")
        (claude / "projects/C--u/live-s/subagents/agent-aa11bb22.jsonl").write_text('{"type":"tool_use"}\n', encoding="utf-8")
        (cond / "state/peer-assignments/aesop-chat-tui.pid").write_text(str(os.getpid()), encoding="utf-8"); (cond / "state/peer-assignments/agy-mgr.pid").write_text(str(os.getpid()), encoding="utf-8")
        env = {"AESOP_HOME": str(aesop), "AESOP_CLAUDE_HOME": str(claude), "AESOP_CODEX_HOME": str(codex), "AESOP_CONDUCTOR_HOME": str(cond), "AESOP_OLLAMA_URL": "http://127.0.0.1:1"}
        buf = io.StringIO()
        with patch.dict(os.environ, env, clear=False), redirect_stdout(buf): self.assertEqual(main(["--once"]), 0)
        by_id = {w["worker_id"]: w for w in json.loads(buf.getvalue())["workers"]}
        self.assertTrue(all(w.get("id") == w["worker_id"] and w.get("state") for w in by_id.values()) and by_id["qwen:offline"]["status"] == "offline")
        self.assertTrue(sum(1 for w in by_id.values() if w["surface"] == "codex-app") <= 6 and by_id["codex-app:tid-0019"]["status"] == "tool_use")
        self.assertTrue("claude:haiku-aa11bb" in by_id and "claude:haiku-dead99" not in by_id and [w["worker_id"] for w in by_id.values() if w["surface"] == "agy-interactive"] == ["agy:interactive-1"])

    def test_discovers_unheld_claude_subagents_and_active_agy_brains(self):
        aesop, claude, codex, cond, gem = self.root / "a3", self.root / "cl3", self.root / "cx3", self.root / "co3", self.root / "gm3"
        sub_dir = claude / "projects/C--u/rotated-sess/subagents"
        b1, b2 = gem / "antigravity-cli/brain/11223344-aaaa/.system_generated/logs", gem / "antigravity-cli/brain/99887766-bbbb/.system_generated/logs"
        for p in (aesop, claude / "sessions", sub_dir, codex, cond, b1, b2): p.mkdir(parents=True, exist_ok=True)
        (claude / "sessions/1.json").write_text(json.dumps({"pid": os.getpid(), "sessionId": "old-sess", "status": "busy"}), encoding="utf-8")
        (sub_dir / "agent-ccddeeff1122.jsonl").write_text('{"type":"tool_use"}\n', encoding="utf-8")
        (sub_dir / "agent-77889900aabb.jsonl").write_text('{"type":"progress"}\n', encoding="utf-8")
        (b1 / "transcript.jsonl").write_text('{"step":1}\n', encoding="utf-8")
        (b2 / "transcript.jsonl").write_text('{"step":2}\n', encoding="utf-8")
        now_ms = int(os.path.getmtime(b1 / "transcript.jsonl") * 1000)
        os.utime(b2 / "transcript.jsonl", (now_ms / 1000.0 - 120,) * 2)
        env = {"AESOP_HOME": str(aesop), "AESOP_CLAUDE_HOME": str(claude), "AESOP_CODEX_HOME": str(codex), "AESOP_CONDUCTOR_HOME": str(cond), "AESOP_GEMINI_HOME": str(gem)}
        workers = collect_workers(env=env, now_ms=now_ms, ollama_get=lambda _u: {"models": []})
        by_id = {w["worker_id"]: w for w in workers}
        self.assertEqual(by_id["claude:haiku-ccddee"]["status"], "tool_use")
        self.assertEqual(by_id["claude:haiku-778899"]["status"], "streaming")
        self.assertEqual(by_id["agy:brain-112233"]["status"], "streaming")
        self.assertEqual(by_id["agy:brain-998877"]["status"], "idle")
