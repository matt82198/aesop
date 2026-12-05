import io, json, os, sqlite3, tempfile, threading, unittest
from contextlib import closing, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from driver.fleet_probe import collect_workers, main

class TestFleetProbe(unittest.TestCase):
    def setUp(self): self._tmp = tempfile.TemporaryDirectory(); self.root = Path(self._tmp.name)
    def tearDown(self): self._tmp.cleanup()

    def test_only_an_ack_for_the_same_line_agent_and_digest_consumes_a_handback(self):
        from driver.fleet_probe import _unread_index
        index = self.root / "index.jsonl"
        report = {"agent_id": "worker", "path": "a.md", "sha256": "a" * 64, "bytes": 9}
        ack = {"kind": "index-ack", "row_line": 1, "agent_id": "worker", "receipt_sha256": "a" * 64}
        rows = [report, {"kind": "shape-confirmed", "row_line": 1, "agent_id": "worker"},
                {**ack, "receipt_sha256": "b" * 64}, {**ack, "agent_id": "someone-else"}]
        for expected in [1, 0]:
            index.write_bytes(b"".join(json.dumps(row).encode() + b"\n" for row in rows))
            self.assertEqual(_unread_index(index, index.stat().st_size, index.stat().st_mtime_ns), expected)
            rows.append(ack)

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

class TestFleetProbeHostileValues(unittest.TestCase):
    """Hostile strings reaching the probe's SQL are treated as data, never as identifiers or SQL text."""
    def setUp(self): self._tmp = tempfile.TemporaryDirectory(); self.root = Path(self._tmp.name)
    def tearDown(self): self._tmp.cleanup()

    def test_table_name_is_bound_parameter_not_spliced_sql(self):
        from driver.fleet_probe import _cols
        db = self.root / "t.sqlite"
        with closing(sqlite3.connect(db)) as c:
            c.execute("CREATE TABLE threads (id TEXT, archived INTEGER)"); c.commit()
        with closing(sqlite3.connect(db)) as c:
            self.assertEqual(_cols(c, "threads); DROP TABLE threads; --"), set())
            self.assertEqual(_cols(c, "threads"), {"id", "archived"})
            self.assertEqual(len(c.execute("SELECT name FROM sqlite_master WHERE name='threads'").fetchall()), 1)

    def test_hostile_thread_id_column_name_and_codex_dir_are_data(self):
        from driver.fleet_probe import _codex_workers, _ro_conn
        codex = self.root / "cx#frag %20 dir"; codex.mkdir()
        hostile_id, other = "x' OR 1=1 --", "aaaa-other-thread"
        with closing(sqlite3.connect(codex / "state_5.sqlite")) as c:
            c.execute("CREATE TABLE threads (id TEXT, archived INTEGER, source TEXT)")
            c.execute("INSERT INTO threads VALUES (?, 0, 'cli')", (hostile_id,)); c.commit()
        with closing(sqlite3.connect(codex / "thread_history_1.sqlite")) as c:
            c.execute("CREATE TABLE thread_turns (id TEXT, thread_id TEXT, status TEXT)")
            c.execute('CREATE TABLE thread_items (id TEXT, thread_id TEXT, type TEXT, status TEXT, "x); DROP TABLE thread_items; --" TEXT)')
            c.executemany("INSERT INTO thread_turns VALUES (?, ?, ?)", [("t1", other, "completed"), ("t2", hostile_id, "in_progress")])
            c.execute("INSERT INTO thread_items (id, thread_id, type, status) VALUES ('i1', ?, 'agent_message', 'completed')", (hostile_id,)); c.commit()
        out = _codex_workers(codex)
        self.assertEqual([w["worker_id"] for w in out], ["codex-app:" + hostile_id[:8]])
        # turn lookup must bind the id: an injected OR 1=1 would have returned the "completed" turn of the other thread (idle)
        self.assertEqual(out[0]["status"], "streaming")
        with closing(sqlite3.connect(codex / "thread_history_1.sqlite")) as c:
            self.assertEqual(len(c.execute("SELECT name FROM sqlite_master WHERE name='thread_items'").fetchall()), 1)
        rc = _ro_conn(codex / "thread_history_1.sqlite")
        with closing(rc), self.assertRaises(sqlite3.Error): rc.execute("CREATE TABLE should_fail (a)")

    def test_hostile_order_by_column_name_never_reaches_sql(self):
        from driver.fleet_probe import _codex_workers, _cols
        codex = self.root / "cx-order"; codex.mkdir()
        hostile = "1 DESC; DROP TABLE threads; -- _ms"
        with closing(sqlite3.connect(codex / "state_5.sqlite")) as c:
            c.execute(f'CREATE TABLE threads (id TEXT, archived INTEGER, "{hostile}" INTEGER)')
            c.execute("INSERT INTO threads (id, archived) VALUES ('t-hostile', 0)"); c.commit()
        with closing(sqlite3.connect(codex / "state_5.sqlite")) as c:
            self.assertIn(hostile, _cols(c, "threads"))
        out = _codex_workers(codex)
        self.assertEqual([w["worker_id"] for w in out], ["codex-app:t-hostil"])
        with closing(sqlite3.connect(codex / "state_5.sqlite")) as c:
            self.assertEqual(len(c.execute("SELECT name FROM sqlite_master WHERE name='threads'").fetchall()), 1)


class TestFleetProbeNetworkGuards(unittest.TestCase):
    """The qwen/ollama probe only talks to loopback, decided on the resolved address, and never follows redirects."""
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(); root = Path(self._tmp.name)
        self.env = {"AESOP_HOME": str(root / "a"), "AESOP_CLAUDE_HOME": str(root / "cl"), "AESOP_CODEX_HOME": str(root / "cx"), "AESOP_CONDUCTOR_HOME": str(root / "co")}
    def tearDown(self): self._tmp.cleanup()

    def test_hostname_prefix_is_not_loopback(self):
        import socket
        real_getaddrinfo = socket.getaddrinfo
        def fake_getaddrinfo(host, *args, **kwargs):
            if host == "127.evil.example": return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]
            return real_getaddrinfo(host, *args, **kwargs)
        calls = []
        env = dict(self.env, AESOP_OLLAMA_URL="http://127.evil.example:11434/v1")
        with patch("socket.getaddrinfo", side_effect=fake_getaddrinfo):
            workers = collect_workers(env=env, now_ms=0, ollama_get=lambda url: calls.append(url) or {"models": [{"name": "qwen:leak"}]})
        self.assertEqual(calls, [])
        self.assertEqual([w["worker_id"] for w in workers if w["surface"] == "qwen"], ["qwen:offline"])

    def test_literal_loopback_is_still_probed(self):
        calls = []
        env = dict(self.env, AESOP_OLLAMA_URL="http://127.0.0.1:11434/v1")
        workers = collect_workers(env=env, now_ms=0, ollama_get=lambda url: calls.append(url) or {"models": [{"name": "qwen:ok"}]})
        self.assertEqual(calls, ["http://127.0.0.1:11434/api/ps"])
        self.assertIn("qwen:ok", [w["worker_id"] for w in workers])

    def test_redirects_from_loopback_are_refused_not_followed(self):
        hits = []
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args): pass
            def do_GET(self):
                hits.append(self.path)
                if self.path == "/api/ps":
                    self.send_response(302); self.send_header("Location", "/moved"); self.send_header("Content-Length", "0"); self.end_headers(); return
                body = b'{"models":[{"name":"qwen:leaked"}]}'
                self.send_response(200); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
        srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            env = dict(self.env, AESOP_OLLAMA_URL=f"http://127.0.0.1:{srv.server_address[1]}/v1")
            workers = collect_workers(env=env, now_ms=0)
        finally:
            srv.shutdown(); srv.server_close()
        self.assertEqual([w["worker_id"] for w in workers if w["surface"] == "qwen"], ["qwen:offline"])
        self.assertNotIn("/moved", hits)


class _LoopbackPs(BaseHTTPRequestHandler):
    """Local ollama stand-in: records each request path and Host header, answers /api/ps."""
    hits: list = []
    host_headers: list = []
    def log_message(self, *args): pass
    def do_GET(self):
        type(self).hits.append(self.path); type(self).host_headers.append(self.headers.get("Host"))
        body = b'{"models":[{"name":"qwen:pinned"}]}'
        self.send_response(200); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)


class TestFleetProbeAddressPinning(unittest.TestCase):
    """The ollama probe resolves the name once, requires every address to be loopback, and
    connects to one of those literal addresses. Proxy environment variables are ignored.
    No real network: every non-loopback connect is refused by a guard, and the only server
    is a loopback ThreadingHTTPServer."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(); root = Path(self._tmp.name)
        self.env = {"AESOP_HOME": str(root / "a"), "AESOP_CLAUDE_HOME": str(root / "cl"), "AESOP_CODEX_HOME": str(root / "cx"), "AESOP_CONDUCTOR_HOME": str(root / "co")}
        _LoopbackPs.hits, _LoopbackPs.host_headers = [], []
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), _LoopbackPs)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
    def tearDown(self):
        self.srv.shutdown(); self.srv.server_close(); self._tmp.cleanup()

    def guarded_connect(self, attempts, real_connect):
        def connect(sock, address):
            attempts.append(address)
            if address[0] != "127.0.0.1": raise ConnectionRefusedError("test guard: non-loopback connect refused")
            return real_connect(sock, address)
        return connect

    def test_connection_is_pinned_to_the_validated_address_not_re_resolved(self):
        import socket
        real_getaddrinfo, real_connect = socket.getaddrinfo, socket.socket.connect
        lookups, attempts = [], []
        def rebinding(host, *args, **kwargs):
            if host != "rebind.test": return real_getaddrinfo(host, *args, **kwargs)
            lookups.append(host)
            answer = "127.0.0.1" if len(lookups) == 1 else "93.184.216.34"
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (answer, self.port))]
        env = dict(self.env, AESOP_OLLAMA_URL=f"http://rebind.test:{self.port}/v1")
        with patch("socket.getaddrinfo", side_effect=rebinding), \
                patch.object(socket.socket, "connect", self.guarded_connect(attempts, real_connect)):
            workers = collect_workers(env=env, now_ms=0)
        self.assertEqual(len(lookups), 1, "the name must be resolved exactly once")
        self.assertTrue(attempts and all(a[0] == "127.0.0.1" for a in attempts), attempts)
        self.assertEqual(_LoopbackPs.hits, ["/api/ps"])
        self.assertEqual(_LoopbackPs.host_headers, [f"rebind.test:{self.port}"])
        self.assertIn("qwen:pinned", [w["worker_id"] for w in workers])

    def test_name_resolving_to_loopback_and_non_loopback_is_refused_with_no_request(self):
        import socket
        real_getaddrinfo, real_connect = socket.getaddrinfo, socket.socket.connect
        attempts = []
        def dual(host, *args, **kwargs):
            if host != "dual.test": return real_getaddrinfo(host, *args, **kwargs)
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", self.port)),
                    (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", self.port))]
        env = dict(self.env, AESOP_OLLAMA_URL=f"http://dual.test:{self.port}/v1")
        with patch("socket.getaddrinfo", side_effect=dual), \
                patch.object(socket.socket, "connect", self.guarded_connect(attempts, real_connect)):
            workers = collect_workers(env=env, now_ms=0)
        self.assertEqual(attempts, [], "no connection may be attempted")
        self.assertEqual(_LoopbackPs.hits, [])
        self.assertEqual([w["worker_id"] for w in workers if w["surface"] == "qwen"], ["qwen:offline"])

    def test_proxy_environment_variables_are_ignored(self):
        proxy = "http://127.0.0.1:9"  # a closed port: any honoured proxy would fail the probe
        env = dict(self.env, AESOP_OLLAMA_URL=f"http://127.0.0.1:{self.port}/v1")
        with patch.dict(os.environ, {"HTTP_PROXY": proxy, "HTTPS_PROXY": proxy, "http_proxy": proxy, "https_proxy": proxy}):
            workers = collect_workers(env=env, now_ms=0)
        self.assertEqual(_LoopbackPs.hits, ["/api/ps"])
        self.assertIn("qwen:pinned", [w["worker_id"] for w in workers])
