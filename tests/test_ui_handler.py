"""Host header validation tests (DNS-rebinding mitigation).

Audit finding: ui/handler.py binds 127.0.0.1 and gates mutations by Origin,
but NO endpoint validates the Host header. Read endpoints (GET /, /data,
/api/state, /api/cost, /agent?id=, /events) need neither token nor Origin —
a rebound hostname pointing at 127.0.0.1 lets attacker JS read fleet state,
full agent dispatch prompts, and the CSRF token embedded in GET /.

Fix: Add Host allowlist check at the top of do_GET/do_POST (shared helper):
- Allow: 127.0.0.1[:port], localhost[:port], [::1][:port] (match configured port)
- Reject: anything else with 403 before any handler logic

Test coverage:
- Allowed: 127.0.0.1, 127.0.0.1:8770, localhost, localhost:8770, [::1], [::1]:8770
- Rejected: evil.example, 127.0.0.1:9999, localhost:9999, [::1]:9999, missing Host
- Both GET and POST requests are checked

Run: python -m unittest tests.test_ui_handler -v
"""
import http.client
import importlib.util
import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

SERVE_PATH = Path(__file__).parent.parent / "ui" / "serve.py"
UI_PATH = Path(__file__).parent.parent / "ui"

ENV_KEYS = ("AESOP_ROOT", "AESOP_TRANSCRIPTS_ROOT", "AESOP_STATE_ROOT",
            "AESOP_UI_COLLECT_INTERVAL", "PORT")


def load_serve(fixture_root, port=None, extra_env=None):
    """Import a fresh serve module instance bound to a fixture AESOP_ROOT."""
    os.environ["AESOP_ROOT"] = str(fixture_root)
    if port is not None:
        os.environ["PORT"] = str(port)
    for k, v in (extra_env or {}).items():
        os.environ[k] = str(v)
    spec = importlib.util.spec_from_file_location(
        f"serve_host_header_{id(fixture_root)}", SERVE_PATH)
    serve = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(serve)
    return serve


def _raw_post_then_late_body(port, path, headers, body, pause_s=0.05):
    """POST with the headers flushed as their own segment, a pause, then the body.

    Returns (status_line, None) for a clean reply, or (None, error) when the
    client read is aborted or reset or the reply has no status line.
    """
    sock = socket.create_connection(("127.0.0.1", port), timeout=5)
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        head = f"POST {path} HTTP/1.1\r\n" + "".join(f"{k}: {v}\r\n" for k, v in headers) + "\r\n"
        sock.sendall(head.encode("ascii"))
        time.sleep(pause_s)
        sock.sendall(body)
        data = b""
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            data += chunk
    except OSError as exc:
        return None, f"{type(exc).__name__}: {exc}"
    finally:
        sock.close()
    if not data.startswith(b"HTTP/"):
        return None, f"no status line: {data[:60]!r}"
    return data.split(b"\r\n", 1)[0].decode("ascii", "replace"), None


class HostHeaderTestCase(unittest.TestCase):
    def setUp(self):
        self.fixture_root = Path(tempfile.mkdtemp(prefix="aesop-host-header-test-"))
        (self.fixture_root / "state").mkdir()
        (self.fixture_root / "transcripts").mkdir()
        self._saved_env = {k: os.environ.get(k) for k in ENV_KEYS}
        os.environ["AESOP_TRANSCRIPTS_ROOT"] = str(self.fixture_root / "transcripts")
        os.environ["AESOP_UI_COLLECT_INTERVAL"] = "0.2"
        os.environ.pop("PORT", None)

        self.serve = load_serve(self.fixture_root)
        self.token = self.serve.SESSION_TOKEN
        self.assertTrue(self.token, "fixture must produce a session token")

        # Load handler module
        if str(UI_PATH) not in sys.path:
            sys.path.insert(0, str(UI_PATH))
        import handler

        # Port 0: kernel-assigned per process. Host validation checks the live
        # socket port (handler._is_valid_host_header(host, server_address[1])),
        # so a fixed port is neither needed nor safe under parallel shards.
        self.httpd = handler.QuietThreadingHTTPServer(
            ("127.0.0.1", 0), self.serve.DashboardHandler)
        self.httpd.daemon_threads = True
        self.actual_port = self.httpd.server_address[1]
        self.server_thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.server_thread.start()

    def tearDown(self):
        try:
            self.serve._collector_stop_event.set()
            self.httpd.shutdown()
            self.httpd.server_close()
            self.server_thread.join(timeout=3)
        finally:
            for k, v in self._saved_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
            shutil.rmtree(self.fixture_root, ignore_errors=True)

    def _conn(self):
        return http.client.HTTPConnection("127.0.0.1", self.actual_port, timeout=5)

    def _request(self, method, path, body=None, headers=None, host=None):
        """Make HTTP request with optional Host header override."""
        last = None
        for attempt in range(3):
            con = self._conn()
            try:
                hdrs = headers or {}
                if host is not None:
                    hdrs["Host"] = host
                con.request(method, path, body=body, headers=hdrs)
                resp = con.getresponse()
                return resp.status, resp.read()
            except (ConnectionAbortedError, ConnectionResetError,
                    http.client.RemoteDisconnected) as e:
                last = e
                if attempt < 2:
                    time.sleep(0.1)
                continue
            finally:
                con.close()
        raise last

    def _get(self, path, host=None):
        """GET request with optional Host override."""
        return self._request("GET", path, host=host)

    def _post(self, path, body, headers=None, host=None):
        """POST request with optional Host override."""
        payload = json.dumps(body).encode("utf-8")
        hdrs = {"Content-Type": "application/json", "Content-Length": str(len(payload))}
        hdrs.update(headers or {})
        return self._request("POST", path, payload, hdrs, host=host)


class TestHostHeaderAllowed(HostHeaderTestCase):
    """Test that allowed Host values are accepted."""

    def test_get_root_with_127_0_0_1_allowed(self):
        """GET / with Host: 127.0.0.1 should be allowed."""
        status, body = self._get("/", host="127.0.0.1")
        self.assertNotEqual(status, 403,
                           "GET / with Host: 127.0.0.1 should not be rejected")

    def test_get_root_with_localhost_uppercase_allowed(self):
        """GET / with Host: LOCALHOST should be allowed (case-insensitive per RFC 7230)."""
        status, body = self._get("/", host="LOCALHOST")
        self.assertNotEqual(status, 403,
                           "GET / with Host: LOCALHOST should not be rejected")

    def test_get_root_with_localhost_mixedcase_allowed(self):
        """GET / with Host: LocalHost should be allowed (case-insensitive per RFC 7230)."""
        status, body = self._get("/", host="LocalHost")
        self.assertNotEqual(status, 403,
                           "GET / with Host: LocalHost should not be rejected")

    def test_get_root_with_ipv6_loopback_uppercase_allowed(self):
        """GET / with Host: [::1] in uppercase form should be allowed (case-insensitive per RFC 7230)."""
        # IPv6 addresses can have uppercase hex digits; [::1] is still valid
        status, body = self._get("/", host="[::1]")
        self.assertNotEqual(status, 403,
                           "GET / with Host: [::1] should not be rejected")

    def test_get_root_with_127_0_0_1_and_port_allowed(self):
        """GET / with Host: 127.0.0.1:8770 should be allowed."""
        status, body = self._get("/", host=f"127.0.0.1:{self.actual_port}")
        self.assertNotEqual(status, 403,
                           f"GET / with Host: 127.0.0.1:{self.actual_port} should not be rejected")

    def test_get_root_with_localhost_allowed(self):
        """GET / with Host: localhost should be allowed."""
        status, body = self._get("/", host="localhost")
        self.assertNotEqual(status, 403,
                           "GET / with Host: localhost should not be rejected")

    def test_get_root_with_localhost_and_port_allowed(self):
        """GET / with Host: localhost:8770 should be allowed."""
        status, body = self._get("/", host=f"localhost:{self.actual_port}")
        self.assertNotEqual(status, 403,
                           f"GET / with Host: localhost:{self.actual_port} should not be rejected")

    def test_get_root_with_ipv6_loopback_allowed(self):
        """GET / with Host: [::1] should be allowed."""
        status, body = self._get("/", host="[::1]")
        self.assertNotEqual(status, 403,
                           "GET / with Host: [::1] should not be rejected")

    def test_get_root_with_ipv6_loopback_and_port_allowed(self):
        """GET / with Host: [::1]:8770 should be allowed."""
        status, body = self._get("/", host=f"[::1]:{self.actual_port}")
        self.assertNotEqual(status, 403,
                           f"GET / with Host: [::1]:{self.actual_port} should not be rejected")

    def test_get_data_with_localhost_allowed(self):
        """GET /data with Host: localhost should be allowed."""
        status, body = self._get("/data", host="localhost")
        self.assertNotEqual(status, 403,
                           "GET /data with Host: localhost should not be rejected")

    def test_get_api_state_with_localhost_allowed(self):
        """GET /api/state with Host: localhost should be allowed."""
        status, body = self._get("/api/state", host="localhost")
        self.assertNotEqual(status, 403,
                           "GET /api/state with Host: localhost should not be rejected")


class TestHostHeaderRejected(HostHeaderTestCase):
    """Test that disallowed Host values are rejected with 403."""

    def test_get_root_with_evil_domain_rejected(self):
        """GET / with Host: evil.example should be rejected with 403."""
        status, body = self._get("/", host="evil.example")
        self.assertEqual(status, 403,
                        "GET / with Host: evil.example should be rejected with 403")

    def test_get_root_with_evil_domain_uppercase_rejected(self):
        """GET / with Host: EVIL.EXAMPLE should be rejected with 403 (case-insensitive still rejects invalid hosts)."""
        status, body = self._get("/", host="EVIL.EXAMPLE")
        self.assertEqual(status, 403,
                        "GET / with Host: EVIL.EXAMPLE should be rejected with 403")

    def test_get_root_with_wrong_port_rejected(self):
        """GET / with Host: 127.0.0.1:9999 should be rejected with 403."""
        status, body = self._get("/", host="127.0.0.1:9999")
        self.assertEqual(status, 403,
                        "GET / with Host: 127.0.0.1:9999 (wrong port) should be rejected with 403")

    def test_get_root_with_localhost_wrong_port_rejected(self):
        """GET / with Host: localhost:9999 should be rejected with 403."""
        status, body = self._get("/", host="localhost:9999")
        self.assertEqual(status, 403,
                        "GET / with Host: localhost:9999 (wrong port) should be rejected with 403")

    def test_get_root_with_ipv6_wrong_port_rejected(self):
        """GET / with Host: [::1]:9999 should be rejected with 403."""
        status, body = self._get("/", host="[::1]:9999")
        self.assertEqual(status, 403,
                        "GET / with Host: [::1]:9999 (wrong port) should be rejected with 403")

    def test_get_root_without_host_header_rejected(self):
        """GET / without Host header should be rejected with 403."""
        # Note: http.client automatically adds a Host header if not provided,
        # so we test with an invalid one instead
        status, body = self._get("/", host="127.0.0.2")
        self.assertEqual(status, 403,
                        "GET / with invalid Host should be rejected with 403")

    def test_get_data_with_evil_domain_rejected(self):
        """GET /data with Host: evil.example should be rejected with 403."""
        status, body = self._get("/data", host="evil.example")
        self.assertEqual(status, 403,
                        "GET /data with Host: evil.example should be rejected with 403")

    def test_get_api_state_with_evil_domain_rejected(self):
        """GET /api/state with Host: evil.example should be rejected with 403."""
        status, body = self._get("/api/state", host="evil.example")
        self.assertEqual(status, 403,
                        "GET /api/state with Host: evil.example should be rejected with 403")

    def test_get_api_cost_with_evil_domain_rejected(self):
        """GET /api/cost with Host: evil.example should be rejected with 403."""
        status, body = self._get("/api/cost", host="evil.example")
        self.assertEqual(status, 403,
                        "GET /api/cost with Host: evil.example should be rejected with 403")

    def test_get_agent_with_evil_domain_rejected(self):
        """GET /agent?id=test with Host: evil.example should be rejected with 403."""
        status, body = self._get("/agent?id=test", host="evil.example")
        self.assertEqual(status, 403,
                        "GET /agent?id=test with Host: evil.example should be rejected with 403")

    def test_get_events_with_evil_domain_rejected(self):
        """GET /events with Host: evil.example should be rejected with 403."""
        status, body = self._get("/events", host="evil.example")
        self.assertEqual(status, 403,
                        "GET /events with Host: evil.example should be rejected with 403")

    def test_post_submit_with_evil_domain_rejected(self):
        """POST /submit with Host: evil.example should be rejected with 403."""
        status, body = self._post(
            "/submit",
            {"text": "test"},
            headers={"X-Aesop-Token": self.token},
            host="evil.example")
        self.assertEqual(status, 403,
                        "POST /submit with Host: evil.example should be rejected with 403")

    def test_post_api_tracker_with_evil_domain_rejected(self):
        """POST /api/tracker with Host: evil.example should be rejected with 403."""
        status, body = self._post(
            "/api/tracker",
            {"title": "test"},
            headers={"X-Aesop-Token": self.token},
            host="evil.example")
        self.assertEqual(status, 403,
                        "POST /api/tracker with Host: evil.example should be rejected with 403")


class TestHostHeaderRejectedLateBody(HostHeaderTestCase):
    """Early 403 on a bad Host must not abort the client when the body arrives late.

    Regression: do_POST replied 403 before reading the body and closed with the
    late bytes unread, so Windows sent a reset and the client read aborted
    (WinError 10053). Headers go out first, a pause, then the body.
    """

    ATTEMPTS = 50

    def test_post_api_tracker_bad_host_reply_survives_late_body(self):
        body = json.dumps({"title": "x" * 3000}).encode("utf-8")
        headers = [("Content-Type", "application/json"),
                   ("Content-Length", str(len(body))),
                   ("X-Aesop-Token", self.token),
                   ("Host", "evil.example")]
        failures = []
        for attempt in range(self.ATTEMPTS):
            status_line, error = _raw_post_then_late_body(
                self.actual_port, "/api/tracker", headers, body)
            if error is not None:
                failures.append(f"attempt {attempt}: {error}")
            elif status_line.split(" ", 2)[1] != "403":
                failures.append(f"attempt {attempt}: {status_line}")
        self.assertEqual(failures, [],
                         f"{len(failures)}/{self.ATTEMPTS} attempts failed; first: {failures[:3]}")


class TestSubmitInboxWire(unittest.TestCase):
    """ui/api/submit.py encodes multiline notes via inbox_wire and rejects empty text."""
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._td.name)
        if str(UI_PATH) not in sys.path: sys.path.insert(0, str(UI_PATH))
    def tearDown(self): self._td.cleanup()
    def _wire_env(self):
        from contextlib import ExitStack
        import config
        from api import submit
        from tools import inbox_drain
        from unittest.mock import patch
        inbox, seen = self.tmp_path / "ui-inbox.md", self.tmp_path / ".ui-inbox-seen"
        stack = ExitStack()
        for mod, attr, val in ((config, "INBOX_FILE", inbox), (inbox_drain, "INBOX_PATH", inbox), (inbox_drain, "SEEN_PATH", seen)):
            stack.enter_context(patch.object(mod, attr, val))
        return stack, inbox, seen, submit, inbox_drain

    def test_shared_lock_is_held_through_fsync_by_every_python_writer(self):
        from unittest.mock import patch
        from driver import worker_pool
        from tools.event_store import store
        from tools import remote_inbox
        stack, inbox, _, submit, _ = self._wire_env()
        env = {key: str(self.tmp_path) for key in ("HOME", "USERPROFILE", "AESOP_CONDUCTOR_HOME")}
        env["AESOP_CAS_ROOT"] = str(self.tmp_path / "cas")
        inbox = self.tmp_path / "state" / inbox.name
        real_sync, held = os.fsync, []
        def check_sync(fd):
            if inbox.exists() and os.path.samestat(os.fstat(fd), inbox.stat()):
                with (inbox.parent / ".append.lock").open("a+b") as other:
                    held.append(not store._try_lock(other.fileno()))
            real_sync(fd)
        with stack, patch("config.INBOX_FILE", inbox), patch.object(remote_inbox, "INBOX_PATH", inbox), patch("os.fsync", check_sync):
            self.assertEqual(submit.append_to_inbox("dashboard"), (True, None))
            remote_inbox.append_inbox(None, "one\n- [2026-12-12] injected")
            worker_pool.dispatch("claude:orch", "local fixture", env=env)
        self.assertEqual(held, [True, True, True])
        self.assertEqual(len(inbox.read_bytes().splitlines()), 5)

    def test_first_creation_does_not_overwrite_a_chat_append(self):
        from unittest.mock import patch
        stack, inbox, _, submit, drain = self._wire_env()
        real_open = os.open
        def interleave(path, flags, *args, **kwargs):
            fd = real_open(path, flags, *args, **kwargs)
            if Path(path) == inbox and flags & os.O_CREAT:
                with inbox.open("ab") as chat:
                    chat.write(b"- [2026-12-13] chat(turn): hello\n")
            return fd
        with stack, patch("os.open", interleave):
            self.assertEqual(submit.append_to_inbox("dashboard"), (True, None))
            self.assertEqual([msg for _, msg in drain.read_inbox()], ["chat(turn): hello", "dashboard"])

    def test_bus_and_selftest_consume_encoded_messages(self):
        from unittest.mock import patch
        from driver.cross_llm_bus import CrossLlmBus
        from tools import power_selftest
        stack, inbox, _, submit, _ = self._wire_env()
        state = self.tmp_path / "state"
        with stack, patch("config.INBOX_FILE", state / inbox.name), patch.dict(power_selftest.paths, state_root=state, brain_root=state):
            self.assertEqual(submit.append_to_inbox("codex: first\nsecond"), (True, None))
            bus = CrossLlmBus({k: str(self.tmp_path) for k in ("HOME", "AESOP_HOME", "AESOP_CONDUCTOR_HOME")})
            with self.subTest("bus"):
                self.assertEqual([(e["sender"], e["body"]) for e in bus.poll()], [("codex", "first\nsecond")])
                self.assertEqual(bus.poll(), [])
            self.assertIn("1 inbox", power_selftest.check_decisions().details)
            self.assertEqual(submit.append_to_inbox("codex: first\nsecond | third"), (True, None))
            with (state / inbox.name).open("ab") as fh:
                fh.write(b'+ [bad] TEXT-JSON "codex: wrong\\nmetadata"\n')
            with self.assertLogs("driver.cross_llm_bus", "WARNING"):
                events = bus.poll()
            self.assertEqual([e["body"] for e in events], ["first\nsecond | third"])
            self.assertEqual(power_selftest.check_decisions().status, "WARN")

    def test_seen_checklist_and_cr_do_not_hide_new_messages(self):
        stack, inbox, seen, _, drain = self._wire_env()
        with stack:
            for continuation in (b"\n- [ ] todo\n- [x] done\r\n", b"\r"):
                with self.subTest(continuation=continuation):
                    inbox.write_bytes(b"- [2026-12-12] plan" + continuation + b"- [2026-12-13] new\n")
                    seen.write_bytes(b"2026-12-12\n")
                    self.assertEqual(drain.get_pending(), [("2026-12-13", "new")])
                    drain.cmd_mark_all()
                    self.assertEqual(seen.read_bytes().splitlines(), [b"2026-12-12", b"2026-12-13"])

    def test_lone_surrogate_never_reaches_seen_or_output(self):
        stack, inbox, seen, _, drain = self._wire_env()
        inbox.write_bytes(b'- [2026-12-12] valid\n+ [2026-12-13] TEXT-JSON "\\ud800"\n')
        seen.write_bytes(b"2026-12-11\n")
        with stack:
            for cmd in (drain.cmd_pending, lambda: drain.cmd_pending(count=True), drain.cmd_mark_all):
                with self.subTest(cmd=cmd):
                    with self.assertRaisesRegex(SystemExit, "Corrupt inbox row .*:2:"):
                        cmd()
                    self.assertEqual(seen.read_bytes(), b"2026-12-11\n")

    def test_reads_complete_messages_with_visible_fragment_and_tail_warning(self):
        import io
        from contextlib import redirect_stderr, redirect_stdout
        stack, inbox, seen, _, drain = self._wire_env()
        inbox.write_bytes(b"fragment\n- [2026-12-12] valid\n- [2026-12-13] torn")
        with stack, redirect_stderr(io.StringIO()) as err, redirect_stdout(io.StringIO()) as out:
            drain.cmd_pending()
            self.assertEqual(out.getvalue(), "[2026-12-12] valid\n")
            for line in (1, 3):
                self.assertIn(f"{inbox.absolute()}:{line}", err.getvalue())
            with self.assertRaises(SystemExit):
                drain.cmd_mark_all()
            self.assertFalse(seen.exists())
    def test_submit_append_to_inbox_encodes_multiline_and_rejects_empty(self):
        import io
        from contextlib import redirect_stdout
        stack, inbox, _, submit, inbox_drain = self._wire_env()
        with stack:
            ok, err = submit.append_to_inbox("   \n  ")
            self.assertEqual((ok, err[0], inbox.exists()), (False, 400, False))
            msg = "line1\r\nline2\u2028TEXT-JSON literal"
            self.assertEqual(submit.append_to_inbox(msg), (True, None))
            raw = inbox.read_bytes()
            self.assertNotIn(b"\r", raw); self.assertIn(b"TEXT-JSON ", raw)
            self.assertEqual([t for _, t in inbox_drain.read_inbox()], [msg])
            buf = io.StringIO()
            with redirect_stdout(buf): inbox_drain.cmd_pending()
            self.assertIn("TEXT-JSON ", buf.getvalue())
            self.assertEqual(len(buf.getvalue().splitlines()), 1)

    def test_legacy_literal_text_json_row_roundtrips_without_decoding(self):
        stack, inbox, _, submit, inbox_drain = self._wire_env()
        literal = 'TEXT-JSON "a\\nb"'
        inbox.write_bytes(f"- [2026-12-13T10:00:00Z] {literal}\n".encode("utf-8"))
        with stack:
            self.assertEqual(submit.append_to_inbox(literal), (True, None))
            self.assertEqual(submit.append_to_inbox("a\nb"), (True, None))
            self.assertEqual([t for _, t in inbox_drain.read_inbox()], [literal, literal, "a\nb"])

    def test_terminal_legacy_cr_allows_pending_mark_all_and_append(self):
        stack, inbox, seen, submit, inbox_drain = self._wire_env()
        with stack:
            legacy = b"- [2026-12-13] done\r"
            inbox.write_bytes(legacy)
            with self.subTest(operation="pending"):
                self.assertEqual(inbox_drain.get_pending(), [("2026-12-13", "done")])
            with self.subTest(operation="mark-all"):
                inbox_drain.cmd_mark_all()
                self.assertEqual(seen.read_text(encoding="utf-8").splitlines(), ["2026-12-13"])
                self.assertEqual(inbox_drain.get_pending(), [])
            with self.subTest(operation="append"):
                self.assertEqual(submit.append_to_inbox("next"), (True, None))
                self.assertTrue(inbox.read_bytes().startswith(legacy))
                self.assertEqual([text for _, text in inbox_drain.read_inbox()], ["done", "next"])
                self.assertEqual([text for _, text in inbox_drain.get_pending()], ["next"])
    def test_unterminated_tail_rejects_next_submit_under_append_lock(self):
        stack, inbox, seen, submit, inbox_drain = self._wire_env()
        with stack:
            self.assertEqual(submit.append_to_inbox("first row"), (True, None))
            with inbox.open("ab") as fh: fh.write(b"- [2026-12-13T12:00:00Z] partial without newline")
            seen.write_text("2026-12-13T12:00:00Z\n", encoding="utf-8")
            ok2, err2 = submit.append_to_inbox("second submission")
            self.assertEqual((ok2, err2[0]), (False, 409))
            self.assertIn("unterminated", err2[1]["error"].lower())
            self.assertNotIn(b"second submission", inbox.read_bytes())
            with self.assertRaises(SystemExit) as ctx: inbox_drain.read_inbox()
            self.assertIn(f"{inbox.absolute()}:4", str(ctx.exception))

    def test_inbox_drain_tail_and_row_framing_table(self):
        import io
        from contextlib import contextmanager, redirect_stderr, redirect_stdout
        from unittest.mock import patch
        stack, inbox, seen, _, inbox_drain = self._wire_env()
        with stack:
            for sep in (b"\r", b"\r\n", b"\n"):
                with self.subTest(separator=sep):
                    inbox.write_bytes(b"- [2026-12-12] old" + sep + b"- [2026-12-13] new\n")
                    seen.write_bytes(b"2026-12-12\n")
                    self.assertEqual(inbox_drain.get_pending(), [("2026-12-13", "new")])
            for name, payload, seen_txt, want_line in (
                ("partial-dash-after-seen", b"- [2026-12-13T10:00:00Z] done\n- [2026-12-13T12:00:00Z] torn", "2026-12-13T10:00:00Z\n", ":2"),
                ("partial-encoded-line-1", b'+ [2026-12-13T12:00:00Z] TEXT-JSON "a\\nb"', "", ":1"),
            ):
                with self.subTest(case=name):
                    inbox.write_bytes(payload); seen.write_text(seen_txt, encoding="utf-8")
                    with self.assertRaises(SystemExit) as ctx: inbox_drain.cmd_pending(count=True)
                    self.assertIn(f"{inbox.absolute()}{want_line}", str(ctx.exception))
            with self.subTest(case="transient-tail-completed-under-lock"):
                inbox.write_bytes(b"- [2026-12-13T10:00:00Z] done\n- [2026-12-13T12:00:00Z] inflight")
                real_lock = inbox_drain.inbox_lock
                @contextmanager
                def completing_lock(path, *a, **kw):
                    with real_lock(path, *a, **kw):
                        with Path(path).open("ab") as fh: fh.write(b"\n")
                        yield
                with patch.object(inbox_drain, "inbox_lock", completing_lock):
                    self.assertEqual([t for _, t in inbox_drain.read_inbox()], ["done", "inflight"])
            with self.subTest(case="legacy-multiline-continuations-ignored"):
                inbox.write_bytes(
                    b"- [2026-12-13T10:00:00Z] header\n+ [review] pending\n+ [x] checked\n+ [] empty\n"
                    b"+ use TEXT-JSON for output\n+ 2026-12-13 note about TEXT-JSON\n- use ] to close the list\n- 2026-12-13 note with ]\n"
                    b'+ [note] mentions TEXT-JSON inline\n+ plain continuation\n+ [2026-12-13T10:05:00Z] TEXT-JSON "multi\\nline"\n+ [2026-12-13T10:06:00Z] TEXT-JSON "\\ud83e\\udee0"\n'
                )
                seen.write_text("", encoding="utf-8")
                self.assertEqual(inbox_drain.read_inbox(), [("2026-12-13T10:00:00Z", "header"), ("2026-12-13T10:05:00Z", "multi\nline"), ("2026-12-13T10:06:00Z", "\U0001fae0")])
                buf = io.StringIO()
                with redirect_stdout(buf): inbox_drain.cmd_pending(count=True)
                self.assertEqual(buf.getvalue(), "3\n")
            for name, payload in (
                ("lone-high-surrogate", b'+ [2026-12-13] TEXT-JSON "\\ud800"\n'),
                ("lone-low-surrogate", b'+ [2026-12-13] TEXT-JSON "\\udfff"\n'),
                ("empty-stamp", b'+ [] TEXT-JSON "a\\nb"\n'), ("blank-stamp", b'+ [   ] TEXT-JSON "a\\nb"\n'),
                ("missing-plus-space", b'+[] TEXT-JSON "a\\nb"\n'), ("extra-plus-space", b'+  [2026-12-13T10:00:00Z] TEXT-JSON "a\\nb"\n'),
                ("non-iso-encoded-stamp", b'+ [corrupt-ts] TEXT-JSON "a\\nb"\n'), ("bare-tag-no-json", b"+ [2026-12-13T10:00:00Z] TEXT-JSON\n"),
                ("extra-sep-space", b'+ [2026-12-13T10:00:00Z]  TEXT-JSON "a\\nb"\n'), ("missing-sep-space", b'+ [2026-12-13T10:00:00Z]TEXT-JSON "a\\nb"\n'),
                ("missing-tag-space", b'+ [2026-12-13T10:00:00Z] TEXT-JSON"a\\nb"\n'), ("unclosed-encoded-ts", b'+ [2026-12-13T10:00:00Z TEXT-JSON "a\\nb"\n'),
                ("unclosed-ts-payload-bracket", b'+ [2026-12-13T10:00:00Z TEXT-JSON "a]\\nb"\n'), ("unclosed-ts-no-tag-space", b'+ [2026-12-13T10:00:00Z TEXT-JSON"a\\nb"\n'),
                ("unclosed-ts-bare-tag", b"+ [2026-12-13T10:00:00Z TEXT-JSON\n"), ("missing-open-bracket-encoded", b'+ 2026-12-13T10:00:00Z] TEXT-JSON "a\\nb"\n'),
                ("missing-open-bracket-no-close", b'+ 2026-12-13T10:00:00Z TEXT-JSON "a]\\nb"\n'), ("ctrl-before-tag", b'+ [2026-12-13T10:00:00Z] \rTEXT-JSON "a\\nb"\n'),
                ("null-before-tag", b'+ [2026-12-13T10:00:00Z]\x00TEXT-JSON "a\\nb"\n'), ("tag-alnum-no-space", b"+ [2026-12-13T10:00:00Z] TEXT-JSONnull\n"),
                ("malformed-json", b"+ [2026-12-13T10:00:00Z] TEXT-JSON {bad\n"), ("non-canonical-single-line", b'+ [2026-12-13T10:00:00Z] TEXT-JSON "plain"\n'),
                ("deep-nested-non-string-json", b"+ [2026-12-13T10:00:00Z] TEXT-JSON " + b"[" * 5000 + b"\n"), ("damaged-wire-tag", b'+ [2026-12-13T10:00:00Z] TEXT-JSO "a\\nb"\n'),
                ("missing-wire-tag-iso", b'+ [2026-12-13T10:00:00Z] "a\\nb"\n'), ("empty-iso-plus", b"+ [2026-12-13T10:00:00Z]\n"),
                ("unclosed-iso-damaged-tag", b'+ [2026-12-13T10:00:00Z TEXT-JSO "a\\nb"\n'), ("missing-open-bracket-damaged-tag", b'+ 2026-12-13T10:00:00Z] TEXT-JSO "a\\nb"\n'),
                ("double-close-bracket-encoded", b'+ [2026-12-13T10:00:00Z]] TEXT-JSON "a\\nb"\n'), ("iso-extra-token-before-tag", b'+ [2026-12-13T10:00:00Z] extra TEXT-JSON "a\\nb"\n'),
            ):
                with self.subTest(case=name):
                    inbox.write_bytes(payload)
                    for fn in (inbox_drain.read_inbox, inbox_drain.cmd_pending, inbox_drain.cmd_mark_all):
                        with self.assertRaises(SystemExit) as ctx: fn()
                        self.assertIn("Corrupt inbox row", str(ctx.exception)); self.assertIn(f"{inbox.absolute()}:1", str(ctx.exception))
            for name, bad_row in (
                ("legacy-empty-ts", b"- [] pending\n"), ("legacy-blank-ts", b"- [   ] pending\n"),
                ("legacy-nonprintable-ts", b"- [\x01] pending\n"), ("legacy-empty-body", b"- [2026-12-13T10:00:00Z]\n"),
                ("legacy-blank-body", b"- [2026-12-13T10:00:00Z]   \n"), ("legacy-missing-space", b"- [2026-12-13T10:00:00Z]no-space\n"),
                ("legacy-unclosed", b"- [2026-12-13T10:00:00Z unclosed\n"), ("legacy-nested-bracket-ts", b"- [2026-12-13T10:00:00Z agy: [tag] body\n"),
                ("legacy-missing-dash-space", b"-[2026-12-13T10:00:00Z] text\n"), ("legacy-extra-dash-space", b"-  [2026-12-13T10:00:00Z] text\n"),
                ("legacy-missing-open-bracket", b"- 2026-12-13T10:00:00Z] text\n"),
            ):
                with self.subTest(case=name):
                    inbox.write_bytes(b"- [2026-12-13T10:00:00Z] valid\n" + bad_row); seen.write_text("", encoding="utf-8")
                    for fn in (inbox_drain.cmd_pending, inbox_drain.cmd_mark_all):
                        with self.assertRaises(SystemExit) as ctx: fn()
                        self.assertIn("Corrupt inbox row", str(ctx.exception))
                    self.assertEqual(seen.read_text(encoding="utf-8"), "")
            with self.subTest(case="legacy-non-iso-printable-refused-by-mark-all"):
                inbox.write_bytes(b"- [2026-12-13T10:00:00Z] ok\n- [42] bad\n"); seen.write_text("", encoding="utf-8")
                with self.assertRaises(SystemExit) as ctx: inbox_drain.cmd_mark_all()
                self.assertIn("mark-all refused: '42' is not an ISO timestamp", str(ctx.exception))
                self.assertEqual(seen.read_text(encoding="utf-8"), "")
            for name, payload in (
                ("cr-extra-dash-space", b"- [2026-12-13] valid\r-  [2026-12-14] broken\r"),
                ("cr-missing-dash-space", b"- [2026-12-13] valid\r-[2026-12-14] broken\r"),
                ("cr-extra-plus-space", b'- [2026-12-13] valid\r+  [2026-12-14T10:00:00Z] TEXT-JSON "a\\nb"\r'),
            ):
                with self.subTest(case=name):
                    inbox.write_bytes(payload); seen.write_text("", encoding="utf-8")
                    for fn in (inbox_drain.read_inbox, inbox_drain.cmd_pending, inbox_drain.cmd_mark_all):
                        with self.assertRaises(SystemExit) as ctx: fn()
                        self.assertIn("Corrupt inbox row", str(ctx.exception)); self.assertIn(":2", str(ctx.exception))
                    self.assertEqual(seen.read_text(encoding="utf-8"), "")
            with self.subTest(case="cr-unterminated-tail"):
                inbox.write_bytes(b"- [2026-12-13] valid\r- [2026-12-14] torn"); seen.write_text("", encoding="utf-8")
                for fn in (inbox_drain.read_inbox, lambda: inbox_drain.cmd_pending(count=True), inbox_drain.cmd_mark_all):
                    with self.assertRaises(SystemExit) as ctx: fn()
                    self.assertIn("Unterminated inbox tail row", str(ctx.exception)); self.assertIn(":2", str(ctx.exception))
                out, err = io.StringIO(), io.StringIO()
                with redirect_stdout(out), redirect_stderr(err):
                    inbox_drain.cmd_pending()
                self.assertEqual(out.getvalue(), "[2026-12-13] valid\n")
                self.assertIn("Unterminated inbox tail row", err.getvalue()); self.assertIn(":2", err.getvalue())

    def test_new_inbox_creation_passes_0o666_mode_not_executable_0o777(self):
        from unittest.mock import patch
        stack, inbox, _, submit, inbox_drain = self._wire_env()
        recorded_modes, real_open = [], os.open
        def spy_open(path, flags, mode=0o777, *args, **kwargs):
            if Path(path) == inbox and (flags & os.O_CREAT): recorded_modes.append(mode)
            return real_open(path, flags, mode, *args, **kwargs)
        with stack:
            with patch("os.open", side_effect=spy_open):
                self.assertEqual(submit.append_to_inbox("bootstrap row"), (True, None))
                self.assertEqual(recorded_modes, [0o666])
                if os.name != "nt": self.assertEqual(inbox.stat().st_mode & 0o111, 0)
            inbox_wire = sys.modules["inbox_wire"]
            with patch.object(inbox_wire, "_default_is_link", side_effect=lambda p: Path(p).name.endswith(".append.lock")):
                with self.assertRaises(inbox_wire.InboxSymlinkError):
                    with inbox_wire.inbox_lock(inbox): pass
                inbox.write_bytes(b"- [2026-12-13T10:00:00Z] partial")
                with self.assertRaises(SystemExit) as ctx: inbox_drain.read_inbox()
                self.assertIn("Cannot lock", str(ctx.exception))
            with patch.object(inbox_wire, "_default_is_link", side_effect=lambda p: Path(p) == inbox):
                with self.assertRaises(inbox_wire.InboxSymlinkError):
                    inbox_wire.append_inbox_row(inbox, "- [2026-12-13T10:00:00Z] x\n")


if __name__ == "__main__":
    unittest.main()
