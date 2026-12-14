#!/usr/bin/env python3
"""
Test suite for tools/otel_sink.py — OpenTelemetry tracing integration.

Tests hermetic behavior: dry-run mode (no SDK), fake exporter, span structure,
metrics emission, Windows/Linux parity. No network, no external deps required.
"""

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from datetime import datetime, timezone
from unittest.mock import patch

# Ensure tools module is importable
repo_root = Path(__file__).parent.parent
if str(repo_root) not in sys.path:
    sys.path.insert(0, str(repo_root))

from tools.otel_sink import OTelSink, SpanContext, Metric


class TestOTelSinkDryRun(unittest.TestCase):
    """Test --dry-run mode (no SDK required, hand-rolled span tree)."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.state_dir = Path(self.temp_dir.name) / "state"
        self.state_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_dry_run_mode_prints_span_tree(self):
        """Verify --dry-run generates span tree output (no export)."""
        sink = OTelSink(state_dir=self.state_dir, dry_run=True)

        # Add a test span
        span = SpanContext(
            name="test_span",
            start_time=time.time(),
            end_time=time.time() + 1.0,
            attributes={"test": "value"}
        )
        sink.add_span(span)

        # Dry-run should not raise even without SDK
        output = sink.export()
        self.assertIsNotNone(output)
        # Output should be a string representation of the span tree
        self.assertIn("test_span", output)

    def test_dry_run_no_network(self):
        """Verify --dry-run produces output without OTLP endpoint."""
        sink = OTelSink(state_dir=self.state_dir, dry_run=True, endpoint=None)
        span = SpanContext(
            name="fleet_root",
            start_time=time.time(),
            end_time=time.time() + 10.0
        )
        sink.add_span(span)

        # Should complete without network access
        output = sink.export()
        self.assertIn("fleet_root", output)

    def test_missing_sdk_graceful_degradation(self):
        """Verify missing SDK is handled gracefully in dry-run."""
        # Temporarily hide opentelemetry to simulate missing SDK
        import sys
        hidden_modules = {}
        for module_name in list(sys.modules.keys()):
            if "opentelemetry" in module_name:
                hidden_modules[module_name] = sys.modules.pop(module_name)

        try:
            sink = OTelSink(state_dir=self.state_dir, dry_run=True)
            self.assertIsNotNone(sink)
        finally:
            # Restore modules
            sys.modules.update(hidden_modules)


class TestSpanContextConstruction(unittest.TestCase):
    """Test SpanContext creation and attributes."""

    def test_create_span_with_timestamps(self):
        """Verify SpanContext stores timestamps correctly."""
        start = time.time()
        end = start + 5.0

        span = SpanContext(
            name="test_operation",
            start_time=start,
            end_time=end,
            attributes={"status": "success"}
        )

        self.assertEqual(span.name, "test_operation")
        self.assertEqual(span.start_time, start)
        self.assertEqual(span.end_time, end)
        self.assertEqual(span.attributes["status"], "success")

    def test_span_duration_calculation(self):
        """Verify duration is calculated correctly."""
        start = time.time()
        end = start + 3.5

        span = SpanContext(
            name="operation",
            start_time=start,
            end_time=end
        )

        duration = span.end_time - span.start_time
        self.assertAlmostEqual(duration, 3.5, places=2)

    def test_span_with_nested_events(self):
        """Verify spans support nested events."""
        parent = SpanContext(
            name="parent",
            start_time=time.time(),
            end_time=time.time() + 10.0
        )

        child = SpanContext(
            name="child",
            start_time=time.time() + 1.0,
            end_time=time.time() + 5.0
        )

        parent.add_event(child)

        self.assertEqual(len(parent.events), 1)
        self.assertEqual(parent.events[0].name, "child")


class TestMetricConstruction(unittest.TestCase):
    """Test Metric creation and types."""

    def test_gauge_metric(self):
        """Verify gauge metric stores current value."""
        metric = Metric(
            name="active_agents",
            value=5,
            metric_type="gauge",
            timestamp=time.time()
        )

        self.assertEqual(metric.name, "active_agents")
        self.assertEqual(metric.value, 5)
        self.assertEqual(metric.metric_type, "gauge")

    def test_counter_metric(self):
        """Verify counter metric stores incremental value."""
        metric = Metric(
            name="gate_activations",
            value=2,
            metric_type="counter",
            timestamp=time.time()
        )

        self.assertEqual(metric.metric_type, "counter")
        self.assertEqual(metric.value, 2)

    def test_histogram_metric(self):
        """Verify histogram metric stores distribution."""
        metric = Metric(
            name="phase_duration",
            value=15.5,
            metric_type="histogram",
            timestamp=time.time(),
            attributes={"phase": "fix"}
        )

        self.assertEqual(metric.metric_type, "histogram")
        self.assertEqual(metric.attributes["phase"], "fix")


class TestOTelSinkIntegration(unittest.TestCase):
    """Integration tests: state surfaces → spans/metrics."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.state_dir = Path(self.temp_dir.name) / "state"
        self.state_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_read_heartbeats_as_spans(self):
        """Verify heartbeat files generate liveness spans."""
        heartbeat_dir = self.state_dir / "heartbeats"
        heartbeat_dir.mkdir(parents=True, exist_ok=True)

        # Create a heartbeat file
        now_epoch = str(int(time.time()))
        (heartbeat_dir / "watchdog").write_text(now_epoch + "\n")

        sink = OTelSink(state_dir=self.state_dir, dry_run=True)
        sink.ingest_heartbeats()

        # Check that heartbeat was processed
        self.assertTrue(len(sink.metrics) > 0 or len(sink.spans) > 0)

    def test_read_tracker_state_as_metrics(self):
        """Verify tracker.json generates status metrics."""
        tracker_file = self.state_dir / "tracker.json"
        tracker_data = {
            "items": [
                {"id": "item1", "status": "done"},
                {"id": "item2", "status": "in_progress"},
                {"id": "item3", "status": "ranked"}
            ]
        }
        tracker_file.write_text(json.dumps(tracker_data))

        sink = OTelSink(state_dir=self.state_dir, dry_run=True)
        sink.ingest_tracker_state()

        # Should generate metrics for item counts by status
        metric_names = {m.name for m in sink.metrics}
        self.assertIn("tracker.items.by_status", metric_names)

    def test_read_orchestrator_status(self):
        """Verify orchestrator-status.json generates phase span."""
        status_file = self.state_dir / "orchestrator-status.json"
        now_iso = datetime.now(timezone.utc).isoformat()
        status_data = {
            "phase": "fix",
            "activity": "running agents",
            "updated_at": now_iso
        }
        status_file.write_text(json.dumps(status_data))

        sink = OTelSink(state_dir=self.state_dir, dry_run=True)
        sink.ingest_orchestrator_status()

        # Should generate orchestrator span
        span_names = {s.name for s in sink.spans}
        self.assertIn("orchestrator.phase", span_names)

    def test_empty_state_no_crash(self):
        """Verify empty state dir doesn't crash."""
        sink = OTelSink(state_dir=self.state_dir, dry_run=True)

        # Should complete without error on empty state
        sink.ingest_heartbeats()
        sink.ingest_tracker_state()
        sink.ingest_orchestrator_status()

        output = sink.export()
        self.assertIsNotNone(output)


class TestFakeExporter(unittest.TestCase):
    """Test fake exporter for hermetic testing."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.state_dir = Path(self.temp_dir.name) / "state"
        self.state_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_injected_exporter_delivers_and_flushes_without_sdk(self):
        from io import StringIO
        from unittest.mock import patch
        from tools.otel_sink import FakeExporter

        for endpoint in (None, "grpc://collector:4317"):
            with self.subTest(endpoint=endpoint), patch.dict(os.environ), patch.dict(
                sys.modules, {"opentelemetry.sdk.trace": None}
            ), patch("sys.stderr", new_callable=StringIO) as stderr:
                os.environ.pop("OTEL_EXPORTER_OTLP_ENDPOINT", None)
                os.environ.pop("OTEL_EXPORTER_OTLP_PROTOCOL", None)
                exporter = FakeExporter()
                sink = OTelSink(state_dir=self.state_dir, endpoint=endpoint, exporter=exporter)
                span = SpanContext("wave", 1.0, 2.0)
                metric = Metric("agents", 3, "gauge", 2.0)
                sink.add_span(span)
                sink.add_metric(metric)

                result = sink.export()
                self.assertTrue(sink.last_export_ok, result)
                self.assertTrue(result.startswith("VERIFIED:"), result)
                self.assertEqual(exporter.spans, [span])
                self.assertEqual(exporter.metrics, [metric])
                self.assertTrue(exporter.flushed)
                self.assertTrue(exporter.shut_down)
                self.assertNotIn("opentelemetry-sdk", stderr.getvalue())

    def test_injected_export_failure_without_endpoint(self):
        from unittest.mock import patch
        from tools.otel_sink import FakeExporter

        class FailingExporter(FakeExporter):
            def export_spans(self, spans):
                super().export_spans(spans)
                return False

        exporter = FailingExporter()
        with patch.dict(os.environ):
            os.environ.pop("OTEL_EXPORTER_OTLP_ENDPOINT", None)
            sink = OTelSink(state_dir=self.state_dir, exporter=exporter)
        span = SpanContext("wave", 1.0, 2.0)
        sink.add_span(span)
        result = sink.export()
        self.assertEqual(exporter.spans, [span])
        self.assertFalse(sink.last_export_ok)
        self.assertTrue(result.startswith("ERROR:"), result)
        self.assertIn("export_spans", result)
        self.assertTrue(exporter.shut_down)

    def test_fake_exporter_collects_spans(self):
        """Verify fake exporter captures spans."""
        from tools.otel_sink import FakeExporter

        exporter = FakeExporter()

        span = SpanContext(
            name="test",
            start_time=time.time(),
            end_time=time.time() + 1.0
        )

        exporter.export_spans([span])

        self.assertEqual(len(exporter.spans), 1)
        self.assertEqual(exporter.spans[0].name, "test")

    def test_fake_exporter_collects_metrics(self):
        """Verify fake exporter captures metrics."""
        from tools.otel_sink import FakeExporter

        exporter = FakeExporter()

        metric = Metric(
            name="agents",
            value=3,
            metric_type="gauge",
            timestamp=time.time()
        )

        exporter.export_metrics([metric])

        self.assertEqual(len(exporter.metrics), 1)
        self.assertEqual(exporter.metrics[0].value, 3)


class TestCLIInterface(unittest.TestCase):
    """Test CLI argument parsing and modes."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.state_dir = Path(self.temp_dir.name) / "state"
        self.state_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_dry_run_flag_parsing(self):
        """Verify --dry-run flag is parsed correctly."""
        # This would be tested via CLI invocation in integration tests
        # For now, verify OTelSink accepts dry_run parameter
        sink = OTelSink(state_dir=self.state_dir, dry_run=True)
        self.assertTrue(sink.dry_run)

    def test_endpoint_env_var(self):
        """Verify OTEL_EXPORTER_OTLP_ENDPOINT env var is respected."""
        try:
            os.environ["OTEL_EXPORTER_OTLP_ENDPOINT"] = "http://localhost:4317"

            sink = OTelSink(state_dir=self.state_dir, dry_run=True)
            # Endpoint should be set from env var
            self.assertIsNotNone(sink.endpoint)
        finally:
            del os.environ["OTEL_EXPORTER_OTLP_ENDPOINT"]


class TestWindowsLinuxParity(unittest.TestCase):
    """Test cross-platform path handling and behavior."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.state_dir = Path(self.temp_dir.name) / "state"
        self.state_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_path_resolution_cross_platform(self):
        """Verify state_dir paths resolve correctly on all platforms."""
        # Use absolute path to avoid platform-specific issues
        abs_state_dir = self.state_dir.resolve()

        sink = OTelSink(state_dir=abs_state_dir, dry_run=True)

        # Should handle Path objects and strings
        self.assertIsNotNone(sink.state_dir)

    def test_timestamp_iso_format(self):
        """Verify timestamps use ISO 8601 format (cross-platform)."""
        sink = OTelSink(state_dir=self.state_dir, dry_run=True)

        now = datetime.now(timezone.utc).isoformat()

        # Should be parseable as ISO 8601
        datetime.fromisoformat(now.replace("Z", "+00:00"))


class _LocalOTLPCollector:
    def __init__(self, status_code=200, response_body=b"{}", route_status=None, redirect_to=None, content_type="application/json"):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer; import threading
        self.status_code, self.response_body, self.route_status, self.redirect_to, self.content_type, self.requests, outer = status_code, response_body, route_status or {}, redirect_to, content_type, [], self
        class Handler(BaseHTTPRequestHandler):
            def _reply(self, method, raw=b""):
                outer.requests.append({"method": method, "path": self.path, "host": self.headers.get("Host"), "body": json.loads(raw.decode("utf-8")) if raw else {}})
                code = outer.route_status.get(self.path, outer.status_code); self.send_response(code)
                if (loc := outer.redirect_to.get(self.path) if isinstance(outer.redirect_to, dict) else outer.redirect_to) and 300 <= code < 400: self.send_header("Location", loc)
                if isinstance(outer.content_type, (list, tuple)):
                    for ct in outer.content_type:
                        self.send_header("Content-Type", ct)
                elif outer.content_type is not None:
                    self.send_header("Content-Type", outer.content_type)
                self.send_header("Content-Length", str(len(outer.response_body))); self.end_headers(); self.wfile.write(outer.response_body)
            def do_POST(self): self._reply("POST", self.rfile.read(int(self.headers.get("Content-Length", "0"))))
            def do_GET(self): self._reply("GET")
            def log_message(self, format, *args): return
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler); self.url = f"http://127.0.0.1:{self._server.server_address[1]}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True); self._thread.start()
    def close(self): self._server.shutdown(); self._server.server_close(); self._thread.join(timeout=5)
class TestOTLPRealDeliveryAndFailureModes(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("OTEL_EXPORTER_OTLP_PROTOCOL", None)
        self.temp_dir = tempfile.TemporaryDirectory(); self.state_dir = Path(self.temp_dir.name) / "state"; (self.state_dir / "heartbeats").mkdir(parents=True, exist_ok=True)
        (self.state_dir / "heartbeats" / "watchdog").write_text(f"{int(time.time())}\n", encoding="utf-8"); (self.state_dir / "tracker.json").write_text(json.dumps({"items": [{"id": "i1", "status": "done"}]}), encoding="utf-8"); (self.state_dir / "orchestrator-status.json").write_text(json.dumps({"phase": "verify", "activity": "otlp", "updated_at": datetime.now(timezone.utc).isoformat()}), encoding="utf-8")
    def tearDown(self): self.temp_dir.cleanup()
    def _run_cli(self, args, env_extra=None):
        import subprocess; env = {**{k: v for k, v in os.environ.items() if k != "OTEL_EXPORTER_OTLP_ENDPOINT"}, **(env_extra or {})}
        return subprocess.run([sys.executable, str(repo_root / "tools" / "otel_sink.py")] + args, capture_output=True, encoding="utf-8", errors="replace", env=env, timeout=20)
    def test_sdk_lazy_init_and_partial_init_rollback(self):
        import types; from unittest.mock import patch
        def _mk_mods(fail, sh, made, starts):
            _fail = lambda st: (_ for _ in ()).throw(ImportError(st) if (fail or "").endswith("_imp") else RuntimeError(st)) if fail in (st, st + "_imp") else None; _bump = lambda k: (sh.__setitem__(k, sh[k] + 1) or True)
            _tp = lambda resource=None: (made.__setitem__("tp", made["tp"] + 1) or types.SimpleNamespace(add_span_processor=lambda p: None, get_tracer=lambda _: types.SimpleNamespace(start_span=lambda n, **k: starts.append(n) or types.SimpleNamespace(add_event=lambda *a, **kw: None, end=lambda **kw: None)), force_flush=lambda: True, shutdown=lambda: _bump("tp")))
            _mp = lambda metric_readers, resource=None: (made.__setitem__("mp", made["mp"] + 1), _fail("m_prov"), types.SimpleNamespace(get_meter=lambda _: (_fail("m_get") or types.SimpleNamespace()), force_flush=lambda: True, shutdown=lambda: _bump("mp")))[2]
            return {**{n: types.ModuleType(n) for n in ("opentelemetry", "opentelemetry.sdk", "opentelemetry.exporter", "opentelemetry.exporter.otlp", "opentelemetry.exporter.otlp.proto", "opentelemetry.exporter.otlp.proto.grpc")}, "opentelemetry.trace": types.SimpleNamespace(set_span_in_context=lambda sp: sp), "opentelemetry.sdk.trace": types.SimpleNamespace(TracerProvider=_tp), "opentelemetry.sdk.trace.export": types.SimpleNamespace(BatchSpanProcessor=lambda e: (made.__setitem__("bsp", made["bsp"] + 1), _fail("bsp"))[0] or types.SimpleNamespace(exporter=e)), "opentelemetry.exporter.otlp.proto.grpc.trace_exporter": types.SimpleNamespace(OTLPSpanExporter=lambda endpoint: types.SimpleNamespace(export=lambda b: types.SimpleNamespace(name="SUCCESS"), shutdown=lambda: _bump("se"))), "opentelemetry.sdk.metrics": types.SimpleNamespace(MeterProvider=_mp), "opentelemetry.sdk.metrics.export": types.SimpleNamespace(PeriodicExportingMetricReader=lambda e: (made.__setitem__("mr", made["mr"] + 1), _fail("m_rdr"))[0] or types.SimpleNamespace(exporter=e, shutdown=lambda: _bump("mr"))), "opentelemetry.exporter.otlp.proto.grpc.metric_exporter": types.SimpleNamespace(OTLPMetricExporter=lambda endpoint: (_fail("m_exp") or types.SimpleNamespace(export=lambda b: types.SimpleNamespace(name="SUCCESS"), shutdown=lambda: _bump("me"))))}
        made, sh, starts = {"tp": 0, "mp": 0, "bsp": 0, "mr": 0}, dict.fromkeys(("tp", "mp", "mr", "me", "se"), 0), []
        with patch.dict(sys.modules, _mk_mods(None, sh, made, starts)): s0 = OTelSink(state_dir=self.state_dir, endpoint="grpc://collector:4317", dry_run=False); self.assertEqual(made, {"tp": 0, "mp": 0, "bsp": 0, "mr": 0}); out1 = s0.export(); self.assertTrue(s0.last_export_ok and out1.startswith("VERIFIED:"), out1); starts.clear(); s0.add_span(SpanContext("s1", 1.0, 2.0))
        with patch.dict(sys.modules, _mk_mods("m_exp_imp", (sh := dict.fromkeys(("tp", "mp", "mr", "me", "se"), 0)), made, starts)): out2 = s0.export(); self.assertTrue(out2.startswith("ERROR:") and not s0.last_export_ok and sh["tp"] == 1 and starts == [], (out2, sh, starts))
        for stage in ("bsp", "m_exp", "m_rdr", "m_prov", "m_get"):
            with patch.dict(sys.modules, _mk_mods(stage, (sh := dict.fromkeys(("tp", "mp", "mr", "me", "se"), 0)), made, starts)): s = OTelSink(state_dir=self.state_dir, endpoint="grpc://collector:4317", dry_run=False); out = s.export(); self.assertTrue(out.startswith("ERROR:") and not s.last_export_ok and not hasattr(s, "_tracer") and sh == {"tp": 1, "mp": int(stage == "m_get"), "mr": int(stage == "m_prov"), "me": int(stage == "m_rdr"), "se": int(stage == "bsp")}, (stage, out, sh))
    @patch.dict(os.environ, OTEL_EXPORTER_OTLP_PROTOCOL="http/json")
    def test_local_collector_receives_spans_events_and_metrics_and_cli_exits_0(self):
        collector = _LocalOTLPCollector(200); self.addCleanup(collector.close); sink = OTelSink(state_dir=self.state_dir, endpoint=collector.url, dry_run=False); sink.ingest_all()
        parent = SpanContext("wave.run", 1700000000.0, 1700000002.5, {"wave": 4, "ok": True}); parent.add_event(SpanContext("lane.done", 1700000001.0, 1700000001.5, {"lane": "a"})); sink.add_span(parent); sink.add_metric(Metric("gate.runs", 3, "counter", 1700000002.0, {"gate": "py"})); sink.add_metric(Metric("phase.sec", 1.5, "histogram", 1700000002.0, {"phase": "fix"})); out = sink.export(); self.assertTrue(sink.last_export_ok and out.startswith("VERIFIED:"), out); by_path = {r["path"]: r for r in collector.requests}
        spans, metrics = {s["name"]: s for s in by_path["/v1/traces"]["body"]["resourceSpans"][0]["scopeSpans"][0]["spans"]}, {m["name"]: m for m in by_path["/v1/metrics"]["body"]["resourceMetrics"][0]["scopeMetrics"][0]["metrics"]}; self.assertTrue(spans["wave.run"]["events"][0]["name"] == "lane.done" and "sum" in metrics["gate.runs"] and "histogram" in metrics["phase.sec"])
        collector.requests.clear(); proc = self._run_cli(["--endpoint", collector.url, "--state-dir", str(self.state_dir)]); self.assertTrue(proc.returncode == 0 and "VERIFIED:" in proc.stdout and {r["path"] for r in collector.requests} == {"/v1/traces", "/v1/metrics"}, proc.stderr)
    @patch.dict(os.environ, OTEL_EXPORTER_OTLP_PROTOCOL="http/json")
    def test_cli_exits_nonzero_and_dry_run_sdk_checks(self):
        import socket, types; from unittest.mock import patch; bad_collector, ok_collector = _LocalOTLPCollector(503), _LocalOTLPCollector(200); self.addCleanup(bad_collector.close); self.addCleanup(ok_collector.close)
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock: sock.bind(("127.0.0.1", 0)); closed_url = f"http://127.0.0.1:{sock.getsockname()[1]}"
        for extra in ([], ["--endpoint", closed_url], ["--endpoint", bad_collector.url]): proc = self._run_cli(extra + ["--state-dir", str(self.state_dir)]); self.assertTrue(proc.returncode != 0 and "ERROR:" in proc.stderr + proc.stdout, (extra, proc.stderr))
        dry = self._run_cli(["--dry-run", "--state-dir", str(self.state_dir)], env_extra={"OTEL_EXPORTER_OTLP_ENDPOINT": ok_collector.url}); self.assertTrue(dry.returncode == 0 and "PREVIEW" in dry.stdout and ok_collector.requests == [])
        with patch.dict(sys.modules, {"opentelemetry": types.ModuleType("opentelemetry"), "opentelemetry.sdk": None, "opentelemetry.sdk.trace": None}): self.assertFalse(OTelSink(state_dir=self.state_dir, dry_run=True)._sdk_available)
    @patch.dict(os.environ, OTEL_EXPORTER_OTLP_PROTOCOL="http/json")
    def test_delivery_failure_modes_and_sdk_parity_table(self):
        import enum, errno, socket, threading, types; from urllib import error as urllib_error, parse as urllib_parse, request as urllib_request; from unittest.mock import patch; from tools import otel_sink; from tools.otel_sink import FakeExporter, _PostRedirectHandler
        class Result(enum.Enum): SUCCESS = 0; FAILURE = 1
        def _raw_srv(fn):
            srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM); srv.bind(("127.0.0.1", 0)); srv.listen(2); self.addCleanup(srv.close)
            def _run():
                with srv.accept()[0] as c:
                    c.settimeout(0.5); h, _, r = c.recv(4096).partition(b"\r\n\r\n"); cl = next((int(l.split(b":", 1)[1]) for l in h.split(b"\r\n")[1:] if l.lower().startswith(b"content-length:")), 0)
                    while len(r) < cl and (d := c.recv(4096)): r += d
                    try: fn(c); c.shutdown(socket.SHUT_WR)
                    except OSError: pass
            t = threading.Thread(target=_run, daemon=True); t.start(); return f"http://127.0.0.1:{srv.getsockname()[1]}", t
        u_tr, t_tr = _raw_srv(lambda c: c.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 100\r\n\r\n{}")); s_tr = OTelSink(state_dir=self.state_dir, endpoint=u_tr, dry_run=False); s_tr.add_span(SpanContext("tr", 1.0, 2.0)); o_tr = s_tr.export(); t_tr.join(timeout=2); self.assertTrue(not s_tr.last_export_ok and "Truncated" in o_tr, o_tr)
        def _trickle(c):
            for chunk in (b"HTTP/1.1 ", b"200 OK\r\n", b"X-Slow: 1\r\n", b"X-More: 2\r\n", b"\r\n{}"): time.sleep(0.1); c.sendall(chunk)
        u_hd, t_hd = _raw_srv(_trickle); t0 = time.monotonic()
        with self.assertRaises((TimeoutError, urllib_error.URLError)): otel_sink._post_otlp_json(f"{u_hd}/v1/traces", {}, timeout=0.25)
        self.assertLess(time.monotonic() - t0, 1.2); t_hd.join(timeout=2); col_202 = _LocalOTLPCollector(202, response_body=b"{}"); self.addCleanup(col_202.close); s_202 = OTelSink(state_dir=self.state_dir, endpoint=col_202.url, dry_run=False); s_202.ingest_all(); o_202 = s_202.export(); self.assertTrue(not s_202.last_export_ok and o_202.startswith("ERROR:"), o_202)
        for body in (b"", b"   \n", b"not-json", b"{" + b" " * 65536 + b"}", b'{"error":"unauthorized"}', b'{"partialSuccess":{"unknown":1}}', b'{"partialSuccess":{"rejectedSpans":1,"rejectedSpans":0}}', b'{"partialSuccess":{"rejectedSpans":1}}', b'{"partial_success":{"rejected_spans":1}}', b'{"partialSuccess":{"rejected_data_points":"1"}}', b'{"partial_success":{"error_message":"bad"}}', b'{"partialSuccess":{"rejectedDataPoints":"2"}}', b'{"partialSuccess":{"rejectedSpans":[]}}', b'{"partialSuccess":{"rejectedSpans":0.5}}', b'{"partialSuccess":{"rejectedSpans":true}}', b'{"partialSuccess":{"rejectedSpans":-1}}', b'{"partialSuccess":{"rejectedSpans":""}}', b'{"partialSuccess":{"rejectedSpans":"\xd9\xa2"}}', b'{"partialSuccess":{"errorMessage":"dropped"}}', b'{"partialSuccess":{"errorMessage":123}}'): col = _LocalOTLPCollector(200, response_body=body); self.addCleanup(col.close); s = OTelSink(state_dir=self.state_dir, endpoint=col.url, dry_run=False); s.ingest_all(); out = s.export(); self.assertTrue(not s.last_export_ok and out.startswith("ERROR:"), (len(body), out))
        class _SlowResp:
            def __init__(self, status=200, auto_close=False):
                self.status = status
                self.headers = {"Content-Type": "application/json"}
                self.ts = []
                self.reads = 0
                self.closed = False
                self.auto_close = auto_close
                self.fp = types.SimpleNamespace(raw=types.SimpleNamespace(_sock=types.SimpleNamespace(settimeout=lambda v: (_ for _ in ()).throw(OSError(errno.EBADF, "Bad file descriptor")) if self.closed else self.ts.append(v), fileno=lambda: -1 if self.closed else 5)))
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def isclosed(self): return self.closed
            def read(self, n=-1): raise AssertionError("buffered read used instead of read1")
            def read1(self, n=-1): self.reads += 1; return (setattr(self, "closed", True) or b"{}") if self.auto_close else (b"{}" if n < 0 else b" ")
        it_s, resps = iter([0.0, 4.0, 8.0, 12.0]), ((_SlowResp(200), False, lambda r, o: "timeout" in o.lower() and r.reads > 0 and r.ts and all(0 < x < 10.0 for x in r.ts)), (_SlowResp(200, True), True, lambda r, o: r.isclosed()), (_SlowResp(500), False, lambda r, o: r.reads == 0))
        for resp, want_ok, fn in resps:
            with patch.object(otel_sink._OTLP_OPENER, "open", return_value=resp), patch.object(otel_sink, "time", types.SimpleNamespace(monotonic=lambda: next(it_s, 12.0), time=time.time)): s_x = OTelSink(state_dir=self.state_dir, endpoint="http://127.0.0.1:1", dry_run=False); s_x.add_span(SpanContext("x", 1.0, 2.0)); o_x = s_x.export(); self.assertTrue(s_x.last_export_ok is want_ok and o_x.startswith("VERIFIED:" if want_ok else "ERROR:") and fn(resp, o_x), (o_x, resp.reads, resp.ts))
        ok_dst = _LocalOTLPCollector(200, response_body=b'{"partial_success":{"rejected_spans":0,"rejected_data_points":"0"}}'); self.addCleanup(ok_dst.close)
        for code, target, body, want, mono in ((301, ok_dst.url + "/v1/traces", b"{}", False, None), (302, ok_dst.url + "/v1/traces", b"{}", False, None), (303, ok_dst.url + "/v1/traces", b"{}", False, None), (307, "file:///tmp/x", b"{}", False, None), (307, ok_dst.url + "/v1/traces", b"x" * 100_000, True, None), (307, {f"/h{i}" if i else "/v1/traces": f"/h{i+1}" for i in range(6)}, b"{}", False, None), (307, ok_dst.url + "/v1/traces", b"{}", False, iter([0.0, 0.0, 11.0]))):
            ok_dst.requests.clear(); red = _LocalOTLPCollector(code, response_body=body, redirect_to=target); self.addCleanup(red.close); s_r = OTelSink(state_dir=self.state_dir, endpoint=red.url, dry_run=False); s_r.add_span(SpanContext("r", 1.0, 2.0))
            with patch.object(otel_sink, "time", otel_sink.time if mono is None else types.SimpleNamespace(monotonic=lambda: next(mono, 11.0), time=time.time)): out_r = s_r.export()
            self.assertTrue(s_r.last_export_ok is want and out_r.startswith("VERIFIED:" if want else "ERROR:"), (code, target, out_r)); self.assertEqual([(r["method"], r["path"], r["host"]) for r in ok_dst.requests], [("POST", "/v1/traces", urllib_parse.urlparse(ok_dst.url).netloc)] if want else [])
        closed_fp, h_r = [], _PostRedirectHandler(); h_r.parent = types.SimpleNamespace(open=lambda r, timeout=None: "ok"); self.assertEqual((h_r.http_error_302(urllib_request.Request("http://a.example/v1/traces", data=b"{}", method="POST"), types.SimpleNamespace(read=lambda *a: (_ for _ in ()).throw(AssertionError("drained")), close=lambda: closed_fp.append(1)), 307, "Temp", {"location": ok_dst.url + "/v1/traces"}), closed_fp), ("ok", [1]))
        with self.assertRaises(urllib_error.HTTPError): _PostRedirectHandler().redirect_request(urllib_request.Request("https://a.example/v1/traces", data=b"{}", method="POST"), None, 307, "Temporary", {}, "http://b.example/v1/traces")
        now, ga, socks = [0.0], [(2, 1, 6, "", (f"10.0.0.{i}", 443)) for i in (1, 2, 3)], []; _mk_s = lambda st=0.0, rt=0.0, fail=False: type("_S", (), {"__init__": lambda self: setattr(self, "ts", []) or setattr(self, "cl", 0) or setattr(self, "buf", bytearray(b"HTTP/1.1 200 OK\r\n\r\n")), "settimeout": lambda self, v: self.ts.append(v), "setsockopt": lambda self, *a: None, "connect": lambda self, sa: (now.__setitem__(0, now[0] + 6.0), (_ for _ in ()).throw(OSError("no"))) if fail else None, "send": lambda self, mv, *a: (now.__setitem__(0, st), len(mv))[1], "sendall": lambda self, b, *a: now.__setitem__(0, st), "recv_into": lambda self, b: (now.__setitem__(0, rt), n := min(len(b), len(self.buf)), b.__setitem__(slice(0, n), self.buf[:n]), self.buf.__delitem__(slice(0, n)), n)[4], "makefile": lambda self, *a, **k: __import__("io").BytesIO(bytes(self.buf)), "close": lambda self: setattr(self, "cl", self.cl + 1)})(); ps = [patch.object(otel_sink, "time", types.SimpleNamespace(monotonic=lambda: now[0])), patch.object(otel_sink.socket, "getaddrinfo", side_effect=lambda *a: ga[:1] if a[0] == "proxy" else ga), patch.object(otel_sink.socket, "socket", side_effect=lambda *a: socks.pop(0))]; [self.addCleanup(p.stop) or p.start() for p in ps]; s1, w1 = _mk_s(st=11.0), []; socks.append(s1); c1 = otel_sink._mk_otlp_conn(otel_sink.http.client.HTTPSConnection, "proxy", 10.0, context=types.SimpleNamespace(wrap_socket=lambda s, **k: w1.append(s) or s)); c1.set_tunnel("dst", 443); self.assertRaisesRegex(TimeoutError, "OTLP deadline exceeded", c1.connect); self.assertTrue(w1 == [] and s1.cl >= 1, (w1, s1.cl)); now[0] = 0.0; s2, w2, ws2 = _mk_s(st=4.0, rt=6.0), [], types.SimpleNamespace(close=lambda: None); socks.append(s2); c2 = otel_sink._mk_otlp_conn(otel_sink.http.client.HTTPSConnection, "proxy", 10.0, context=types.SimpleNamespace(wrap_socket=lambda s, **k: w2.append((s, list(s.ts))) or ws2)); c2.set_tunnel("dst", 443); c2.connect(); self.assertTrue(len(w2) == 1 and w2[0][0] is s2 and w2[0][1][-1] == 4.0 and isinstance(c2.sock, otel_sink._DeadlineSock) and c2.sock._s is ws2, (w2, c2.sock)); now[0] = 0.0; m3 = [_mk_s(fail=True) for _ in range(3)]; socks.extend(m3); c3 = otel_sink._mk_otlp_conn(otel_sink.http.client.HTTPConnection, "multi", 10.0); self.assertRaisesRegex(TimeoutError, "OTLP deadline exceeded", c3.connect); self.assertTrue(len(socks) == 1 and [x.ts for x in m3[:2]] == [[10.0], [4.0]] and m3[0].cl == 1 and m3[1].cl == 1 and m3[2].cl == 0, (len(socks), [(x.ts, x.cl) for x in m3])); [p.stop() for p in ps]
        col_m = _LocalOTLPCollector(200, route_status={"/v1/traces": 500}); self.addCleanup(col_m.close); s_m = OTelSink(state_dir=self.state_dir, endpoint=f"{col_m.url}?tenant=a", dry_run=False); s_m.add_metric(Metric("only.metric", 1, "gauge", 1700000000.0)); self.assertTrue(s_m.export().startswith("VERIFIED:") and s_m.last_export_ok and [r["path"] for r in col_m.requests] == ["/v1/metrics?tenant=a"]); s_e = OTelSink(state_dir=self.state_dir, endpoint=col_m.url, dry_run=False); self.assertTrue(s_e.export().startswith("ERROR:") and not s_e.last_export_ok)
        ok_dst.requests.clear(); s_t = OTelSink(state_dir=self.state_dir, endpoint=f"{ok_dst.url}?tenant=b", dry_run=False); r1, r2 = SpanContext("root1", 1.0, 2.0), SpanContext("root2", 1.0, 2.0); s_t.add_span(SpanContext("child1", 1.1, 1.5, parent_span=r1)); s_t.add_span(r1); s_t.add_span(r2); self.assertTrue(s_t.export().startswith("VERIFIED:") and ok_dst.requests[0]["path"] == "/v1/traces?tenant=b"); by_nm = {x["name"]: x for x in ok_dst.requests[0]["body"]["resourceSpans"][0]["scopeSpans"][0]["spans"]}; self.assertTrue(by_nm["root1"]["traceId"] == by_nm["child1"]["traceId"] != by_nm["root2"]["traceId"])
        for name, overrides, ok in (("ok_enum", {"export_spans": lambda self, sp: Result.SUCCESS, "export_metrics": lambda self, mt: Result.SUCCESS}, True), ("span_false", {"export_spans": lambda self, sp: False}, False), ("span_fail", {"export_spans": lambda self, sp: Result.FAILURE}, False), ("metric_false", {"export_metrics": lambda self, mt: False}, False), ("flush_false", {"force_flush": lambda self: False}, False), ("shut_false", {"shutdown": lambda self: (setattr(self, "shut_down", True) or False)}, False)): exp = type(f"Exp_{name}", (FakeExporter,), overrides)(); s = OTelSink(state_dir=self.state_dir, dry_run=False, exporter=exp); s.ingest_all(); out = s.export(); self.assertTrue(s.last_export_ok is ok and exp.shut_down and out.startswith("VERIFIED:" if ok else "ERROR:"), (name, out))
        for has_shut in (True, False): shut = []; exp = types.SimpleNamespace(export_spans=lambda sp: None, export_metrics=lambda mt: None, **({"shutdown": lambda: shut.append(1)} if has_shut else {"force_flush": lambda: True})); s = OTelSink(state_dir=self.state_dir, dry_run=False, exporter=exp); out = s.export(); self.assertTrue(not s.last_export_ok and out.startswith("ERROR:") and bool(shut) is has_shut, (has_shut, shut, out))
        def _flush_list(items, payload, drop=False, empty=False):
            for it in (() if drop else items):
                try: it.exporter.export([] if empty else payload)
                except Exception: pass
            return True
        orig_bmd = getattr(otel_sink, "_build_sdk_metrics_data", None)
        for mode, ok in (("ok", True), ("span_fail", False), ("metric_raise", False), ("attr_err", False), ("unsampled", False), ("empty_batch", False), ("partial_span", False), ("partial_metric", False), ("drop_event", False), ("drop_sdk_ev", False), ("drop_sdk_attr", False)):
            calls, procs = {"starts": [], "shut_t": 0, "shut_m": 0, "mb": [], "res": []}, []
            def _mk_tracer(resource=None):
                pl, st = [], []; procs.append(pl); calls["res"].append(resource)
                def _start(nm, **kw): calls["starts"].append((nm, kw.get("context"))); evs = list(); sp = types.SimpleNamespace(name=nm, events=evs, dropped_events=int(mode == "drop_event"), _events=types.SimpleNamespace(dropped=int(mode == "drop_sdk_ev")), _attributes=types.SimpleNamespace(dropped=int(mode == "drop_sdk_attr")), add_event=lambda *a, **k: None if mode == "drop_event" else evs.append(1), end=lambda **k: None); st.append(sp); return sp
                return types.SimpleNamespace(add_span_processor=pl.append, get_tracer=lambda _: types.SimpleNamespace(start_span=_start), force_flush=lambda pl=pl, st=st: _flush_list(pl, st[:1] if mode == "partial_span" else list(st), drop=(mode == "unsampled"), empty=(mode == "empty_batch")), shutdown=lambda: (calls.__setitem__("shut_t", calls["shut_t"] + 1) or True))
            def _mk_meter(metric_readers, resource=None): calls["res"].append(resource); return types.SimpleNamespace(get_meter=lambda _: types.SimpleNamespace(), force_flush=lambda: True, shutdown=lambda: (calls.__setitem__("shut_m", calls["shut_m"] + 1) or True))
            def _m_exp(batch):
                if mode in ("metric_raise", "attr_err"): raise (RuntimeError("grpc down") if mode == "metric_raise" else AttributeError("old sdk"))
                calls["mb"].append(batch); return Result.SUCCESS
            mods = {**{n: types.ModuleType(n) for n in ("opentelemetry", "opentelemetry.sdk", "opentelemetry.exporter", "opentelemetry.exporter.otlp", "opentelemetry.exporter.otlp.proto", "opentelemetry.exporter.otlp.proto.grpc")}, "opentelemetry.trace": types.SimpleNamespace(set_span_in_context=lambda sp: f"ctx:{sp.name}"), "opentelemetry.sdk.trace": types.SimpleNamespace(TracerProvider=_mk_tracer), "opentelemetry.sdk.trace.export": types.SimpleNamespace(BatchSpanProcessor=lambda e: types.SimpleNamespace(exporter=e)), "opentelemetry.exporter.otlp.proto.grpc.trace_exporter": types.SimpleNamespace(OTLPSpanExporter=lambda endpoint: types.SimpleNamespace(export=lambda b: Result.FAILURE if mode == "span_fail" else Result.SUCCESS)), "opentelemetry.sdk.metrics": types.SimpleNamespace(MeterProvider=_mk_meter), "opentelemetry.sdk.metrics.export": types.SimpleNamespace(PeriodicExportingMetricReader=lambda e: types.SimpleNamespace(exporter=e)), "opentelemetry.exporter.otlp.proto.grpc.metric_exporter": types.SimpleNamespace(OTLPMetricExporter=lambda endpoint: types.SimpleNamespace(export=_m_exp))}
            bmd_ctx = patch.object(otel_sink, "_build_sdk_metrics_data", side_effect=lambda ms: orig_bmd(ms[:1])) if mode == "partial_metric" else patch.dict(sys.modules, {})
            with patch.dict(os.environ, OTEL_EXPORTER_OTLP_PROTOCOL="grpc"), patch.dict(sys.modules, mods), bmd_ctx:
                s = OTelSink(state_dir=self.state_dir, endpoint="grpc://collector:4317", dry_run=False); p = SpanContext("root", 10.0, 12.0); p.add_event(SpanContext("ev1", 10.5, 10.6)); s.add_span(SpanContext("child", 11.0, 11.5, parent_span=p)); s.add_span(p); s.add_metric(Metric("g1", 1, "gauge", 1700000002.0, {"k": "a"})); s.add_metric(Metric("c1", 2, "counter", 1700000005.0, {"k": "b"})); out = s.export()
                if mode == "ok":
                    got_ts = {(m.name, dp.time_unix_nano) for b in calls["mb"] for rm in getattr(b, "resource_metrics", ()) for sm in getattr(rm, "scope_metrics", ()) for m in getattr(sm, "metrics", ()) for dp in getattr(getattr(m, "data", None), "data_points", ())}; self.assertTrue(got_ts == {("g1", 1700000002000000000), ("c1", 1700000005000000000)} and len(calls["res"]) >= 2 and calls["res"][0] == calls["res"][1] and getattr(calls["res"][0], "attributes", {}).get("service.name") == "aesop", (calls["mb"], calls["res"]))
                    out2 = s.export(); self.assertTrue(s.last_export_ok and out2.startswith("VERIFIED:") and calls["shut_t"] == 2 and len(procs) == 2 and s._span_exporter._lock is s._metric_exporter._lock is s._sdk_export_lock, (out2, calls)); s_n = OTelSink(state_dir=self.state_dir, endpoint="grpc://collector:4317", dry_run=False); sp_n = SpanContext("s_none", None, None); sp_n.add_event(SpanContext("ev_none", None, None)); s_n.add_span(sp_n); o_n = s_n.export(); self.assertTrue(s_n.last_export_ok and o_n.startswith("VERIFIED:"), o_n)
                if mode in ("ok", "span_fail"): s0 = OTelSink(state_dir=self.state_dir, endpoint="grpc://collector:4317", dry_run=False); o0 = s0.export(); self.assertTrue(s0.last_export_ok is (mode == "ok") and o0.startswith("VERIFIED:" if mode == "ok" else "ERROR:"), (mode, o0))
            self.assertTrue(s.last_export_ok is ok and calls["shut_t"] >= 1 and calls["shut_m"] >= 1 and calls["starts"][:2] == [("root", None), ("child", "ctx:root")] and out.startswith("VERIFIED:" if ok else "ERROR:"), (mode, out, calls))
    def test_observed_exporter_locking_and_dropped_spans(self):
        import threading, types; from tools.otel_sink import _ObservedExporter
        lk, held, ent, rel, st, counts, calls = threading.Lock(), [], threading.Event(), threading.Event(), {"act": 0, "max": 0}, {}, {}
        _B = type("_B", (), {"__bool__": lambda self: True, "__len__": lambda self: (held.append(lk.locked()) or 1), "__iter__": lambda self: iter((types.SimpleNamespace(),))}); b1, b2 = _B(), _B()
        obs = _ObservedExporter(types.SimpleNamespace(export=lambda b: (st.__setitem__("act", st["act"] + 1), st.__setitem__("max", max(st["max"], st["act"])), (ent.set(), rel.wait(2)) if b is b1 else None, st.__setitem__("act", st["act"] - 1), True)[4]), [], counts, "spans", calls, lock=lk)
        t1, t2 = threading.Thread(target=obs.export, args=(b1,)), threading.Thread(target=obs.export, args=(b2,)); t1.start(); self.assertTrue(ent.wait(2) and obs._call_lock.locked()); t2.start(); rel.set(); t1.join(2); t2.join(2); self.assertEqual((st["max"], counts["spans"], calls["spans"], held), (1, 2, 2, [True, True]))
        dc, sl, acq = {}, threading.Lock(), [0]; dobs = _ObservedExporter(types.SimpleNamespace(export=lambda b: True), [], dc, "spans"); dobs.export([types.SimpleNamespace(_events=types.SimpleNamespace(dropped=1), _attributes=types.SimpleNamespace(dropped=2)), types.SimpleNamespace(dropped_events=1, _events=types.SimpleNamespace(dropped=1))]); self.assertEqual(dc["dropped"], 4); dobs.export([types.SimpleNamespace(events=[types.SimpleNamespace(dropped_attributes=1, _attributes=types.SimpleNamespace(dropped=1)), types.SimpleNamespace(_attributes=types.SimpleNamespace(dropped=2)), types.SimpleNamespace(attributes=types.SimpleNamespace(dropped=3))])]); self.assertEqual(dc["dropped"], 10)
        spy = type("_Spy", (), {"__enter__": lambda self: (acq.__setitem__(0, acq[0] + 1) or sl.__enter__()), "__exit__": lambda self, *a: sl.__exit__(*a)})(); s = OTelSink(state_dir=self.state_dir, endpoint="grpc://collector:4317", dry_run=False); s._sdk_export_lock, s._sdk_available, s._sdk_shut_down, s._tracer = spy, True, False, types.SimpleNamespace(); s._trace_provider = s._meter_provider = types.SimpleNamespace(force_flush=lambda: True, shutdown=lambda: True); s._span_exporter = _ObservedExporter(types.SimpleNamespace(export=lambda b: True), s._sdk_export_failures, s._sdk_export_counts, "spans", s._sdk_export_calls); self.assertTrue(s._export_otlp().startswith("VERIFIED:") and acq[0] >= 2)
        s2 = OTelSink(state_dir=self.state_dir, endpoint="grpc://collector:4317", dry_run=False); sp2 = SpanContext("sp", 1.0, 2.0); sp2.add_event(SpanContext("ev", 1.1, 1.2)); s2.add_span(sp2); s2._sdk_available, s2._sdk_shut_down, s2._tracer = True, False, types.SimpleNamespace(start_span=lambda *a, **k: types.SimpleNamespace(add_event=lambda *a, **k: None, end=lambda **k: None)); s2._span_exporter = _ObservedExporter(types.SimpleNamespace(export=lambda b: True), s2._sdk_export_failures, s2._sdk_export_counts, "spans", s2._sdk_export_calls); s2._trace_provider, s2._meter_provider = types.SimpleNamespace(force_flush=lambda: (s2._span_exporter.export([types.SimpleNamespace(events=[types.SimpleNamespace(dropped_attributes=1)])]), True)[1], shutdown=lambda: True), types.SimpleNamespace(force_flush=lambda: True, shutdown=lambda: True); res2 = s2.export(); self.assertTrue((not s2.last_export_ok) and res2.startswith("ERROR:"), res2)

    def test_getaddrinfo_bounded_by_deadline(self):
        import http.client
        import socket
        import threading
        import types
        from unittest.mock import patch
        from urllib import error as urllib_error
        from tools import otel_sink

        # 1. Stalled DNS via _mk_otlp_conn must fail within the deadline
        gate1 = threading.Event()
        self.addCleanup(gate1.set)

        def _stalled_dns_1(*_args, **_kwargs):
            gate1.wait(1.5)
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 80))]

        with patch.object(otel_sink.socket, "getaddrinfo", side_effect=_stalled_dns_1):
            conn = otel_sink._mk_otlp_conn(
                http.client.HTTPConnection,
                "slow.dns.invalid",
                time.monotonic() + 0.1,
            )
            t0 = time.monotonic()
            with self.assertRaisesRegex(TimeoutError, "OTLP deadline exceeded"):
                conn.connect()
            elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 0.6)

        # 2. Stalled DNS end-to-end via _post_otlp_json must fail closed within the deadline
        gate2 = threading.Event()
        self.addCleanup(gate2.set)

        def _stalled_dns_2(*_args, **_kwargs):
            gate2.wait(1.5)
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 4318))]

        with patch.object(otel_sink.socket, "getaddrinfo", side_effect=_stalled_dns_2):
            t0 = time.monotonic()
            with self.assertRaises((TimeoutError, urllib_error.URLError)):
                otel_sink._post_otlp_json(
                    "http://slow.dns.invalid:4318/v1/traces", {}, timeout=0.1
                )
            elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 0.6)

        # 3. Fake-clock deadline expiry during getaddrinfo raises without creating any socket
        now = [0.0]
        sockets_created = []

        def _advancing_dns(*_args, **_kwargs):
            now[0] = 11.0
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 80))]

        with (
            patch.object(
                otel_sink, "time", types.SimpleNamespace(monotonic=lambda: now[0])
            ),
            patch.object(otel_sink.socket, "getaddrinfo", side_effect=_advancing_dns),
            patch.object(
                otel_sink.socket,
                "socket",
                side_effect=lambda *a, **k: sockets_created.append((a, k)),
            ),
        ):
            conn = otel_sink._mk_otlp_conn(
                http.client.HTTPConnection, "slow.dns.invalid", 10.0
            )
            with self.assertRaisesRegex(TimeoutError, "OTLP deadline exceeded"):
                conn.connect()
        self.assertEqual(sockets_created, [])

        # 4. socket.gaierror propagates from getaddrinfo
        with patch.object(
            otel_sink.socket,
            "getaddrinfo",
            side_effect=socket.gaierror(-2, "name not resolved"),
        ):
            conn = otel_sink._mk_otlp_conn(
                http.client.HTTPConnection,
                "bad.dns.invalid",
                time.monotonic() + 1.0,
            )
            with self.assertRaises(socket.gaierror):
                conn.connect()

    @patch.dict(os.environ, OTEL_EXPORTER_OTLP_PROTOCOL="http/json")
    def test_http_response_requires_otlp_json_content_type(self):
        plain_col = _LocalOTLPCollector(200, response_body=b"{}", content_type="text/plain")
        self.addCleanup(plain_col.close)
        proc = self._run_cli(["--endpoint", plain_col.url, "--state-dir", str(self.state_dir)])
        self.assertNotEqual(proc.returncode, 0, f"expected CLI failure on text/plain, got stdout={proc.stdout!r}")
        self.assertIn("ERROR:", proc.stderr + proc.stdout)

        sink = OTelSink(state_dir=self.state_dir, endpoint=plain_col.url, dry_run=False)
        sink.ingest_all()
        out = sink.export()
        self.assertFalse(sink.last_export_ok, out)
        self.assertTrue(out.startswith("ERROR:"), out)

        accepted_types = (
            "application/json",
            "Application/JSON",
            "application/json; charset=utf-8",
            'application/json; charset="UTF-8"',
            'application/json; charset=utf-8; profile="https://example.test/a;b"',
        )
        for ct in accepted_types:
            col = _LocalOTLPCollector(200, response_body=b"{}", content_type=ct)
            self.addCleanup(col.close)
            s = OTelSink(state_dir=self.state_dir, endpoint=col.url, dry_run=False)
            s.add_span(SpanContext("ok", 1.0, 2.0))
            res = s.export()
            self.assertTrue(s.last_export_ok, f"expected accept for {ct!r}, got {res!r}")
            self.assertTrue(res.startswith("VERIFIED:"), f"expected VERIFIED for {ct!r}, got {res!r}")

        rejected_types = (
            "text/plain",
            "text/html",
            "application/x-protobuf",
            "application/problem+json",
            None,
            ["application/json", "text/plain"],
            "application/json, text/plain",
            "application/json; badparam",
            'application/json; charset="utf-8',
            "application/json; charset=utf-8; charset=utf-8",
            "application/json; charset=iso-8859-1",
        )
        for ct in rejected_types:
            col = _LocalOTLPCollector(200, response_body=b"{}", content_type=ct)
            self.addCleanup(col.close)
            s = OTelSink(state_dir=self.state_dir, endpoint=col.url, dry_run=False)
            s.add_span(SpanContext("bad", 1.0, 2.0))
            res = s.export()
            self.assertFalse(s.last_export_ok, f"expected reject for {ct!r}, got {res!r}")
            self.assertTrue(res.startswith("ERROR:"), f"expected ERROR for {ct!r}, got {res!r}")

    def _make_grpc_sdk_modules(self, span_exporter_factory, metric_exporter_factory):
        import types

        def _mk_tracer(resource=None):
            processors = []
            spans = []

            def _start(name, **kw):
                sp = types.SimpleNamespace(
                    name=name,
                    events=[],
                    add_event=lambda *a, **k: None,
                    end=lambda **k: None,
                )
                spans.append(sp)
                return sp

            def _flush():
                for proc in processors:
                    proc.exporter.export(list(spans))
                return True

            return types.SimpleNamespace(
                add_span_processor=processors.append,
                get_tracer=lambda _: types.SimpleNamespace(start_span=_start),
                force_flush=_flush,
                shutdown=lambda: True,
            )

        def _mk_meter(metric_readers, resource=None):
            return types.SimpleNamespace(
                get_meter=lambda _: types.SimpleNamespace(),
                force_flush=lambda: True,
                shutdown=lambda: True,
            )

        return {
            **{
                n: types.ModuleType(n)
                for n in (
                    "opentelemetry",
                    "opentelemetry.sdk",
                    "opentelemetry.exporter",
                    "opentelemetry.exporter.otlp",
                    "opentelemetry.exporter.otlp.proto",
                    "opentelemetry.exporter.otlp.proto.grpc",
                )
            },
            "opentelemetry.trace": types.SimpleNamespace(set_span_in_context=lambda sp: sp),
            "opentelemetry.sdk.trace": types.SimpleNamespace(TracerProvider=_mk_tracer),
            "opentelemetry.sdk.trace.export": types.SimpleNamespace(
                BatchSpanProcessor=lambda e: types.SimpleNamespace(exporter=e)
            ),
            "opentelemetry.exporter.otlp.proto.grpc.trace_exporter": types.SimpleNamespace(
                OTLPSpanExporter=span_exporter_factory
            ),
            "opentelemetry.sdk.metrics": types.SimpleNamespace(MeterProvider=_mk_meter),
            "opentelemetry.sdk.metrics.export": types.SimpleNamespace(
                PeriodicExportingMetricReader=lambda e: types.SimpleNamespace(exporter=e)
            ),
            "opentelemetry.exporter.otlp.proto.grpc.metric_exporter": types.SimpleNamespace(
                OTLPMetricExporter=metric_exporter_factory
            ),
        }

    @patch.dict(os.environ, OTEL_EXPORTER_OTLP_PROTOCOL="grpc")
    def test_sdk_initialization_attaches_observed_exporters(self):
        from types import SimpleNamespace
        from tools.otel_sink import _ObservedExporter

        mods = self._make_grpc_sdk_modules(SimpleNamespace, SimpleNamespace)
        trace = mods["opentelemetry.sdk.trace.export"]
        metrics = mods["opentelemetry.sdk.metrics.export"]
        with patch.dict(sys.modules, mods), patch.object(
            trace, "BatchSpanProcessor", wraps=trace.BatchSpanProcessor
        ) as processor, patch.object(
            metrics, "PeriodicExportingMetricReader", wraps=metrics.PeriodicExportingMetricReader
        ) as reader:
            sink = OTelSink(state_dir=self.state_dir, endpoint="http://collector:4317")
            sink._init_exporter()
        for factory, exporter in ((processor, sink._span_exporter), (reader, sink._metric_exporter)):
            factory.assert_called_once_with(exporter)
            self.assertIsInstance(exporter, _ObservedExporter)
            self.assertIs(exporter._failures, sink._sdk_export_failures)

    def _delivery_cli(self):
        from io import StringIO
        from tools import otel_sink

        argv = ["otel_sink.py", "--endpoint", "http://collector:4317", "--state-dir", str(self.state_dir)]
        with patch.object(sys, "argv", argv), patch.object(sys, "stdout", StringIO()) as out, \
                patch.object(sys, "stderr", StringIO()) as err, self.assertRaises(SystemExit) as exit_cli:
            otel_sink.main()
        return exit_cli.exception.code, out.getvalue(), err.getvalue()

    @patch.dict(os.environ, OTEL_EXPORTER_OTLP_PROTOCOL="grpc")
    def test_delivery_cli_grpc_rejection_and_success(self):
        from types import SimpleNamespace

        def exporter(response):
            class GrpcExporter:
                __module__ = "opentelemetry.exporter.otlp.proto.grpc"

                def __init__(self, endpoint):
                    self._client = SimpleNamespace(Export=lambda batch: response)

                def export(self, batch):
                    self._client.Export(batch)
                    return True

            return GrpcExporter

        for signal in ("spans", "metrics", None):
            rejected = {"partial_success": {"rejected_spans": 1}}
            points = {"partial_success": {"rejected_data_points": 1}}
            mods = self._make_grpc_sdk_modules(
                exporter(rejected if signal == "spans" else {}),
                exporter(points if signal == "metrics" else {}),
            )
            with self.subTest(signal=signal), patch.dict(sys.modules, mods):
                code, out, err = self._delivery_cli()
                if signal is None:
                    self.assertEqual(code, 0, err)
                    self.assertIn("VERIFIED:", out)
                else:
                    self.assertEqual(code, 1, out)
                    self.assertIn(f"ERROR: OTLP SDK export failed: {signal}:", err)
                    self.assertIn("rejected=1", err)
                    self.assertNotIn("VERIFIED:", out)

    @patch.dict(os.environ, OTEL_EXPORTER_OTLP_PROTOCOL="grpc")
    def test_delivery_cli_failed_flush(self):
        from types import SimpleNamespace

        for failure in ("provider", "exporter", "exception", None):
            def flush_exporter(timeout_millis):
                if failure == "exception":
                    raise TimeoutError("flush timeout")
                return failure != "exporter"

            def exporter(endpoint):
                return SimpleNamespace(export=lambda batch: True, force_flush=flush_exporter)

            def meter(metric_readers, resource):
                def flush():
                    # A reader can discard the exporter's result and report success.
                    try:
                        metric_readers[0].exporter.force_flush(timeout_millis=1000)
                    except TimeoutError:
                        pass
                    return failure != "provider"

                return SimpleNamespace(get_meter=lambda _: None, force_flush=flush, shutdown=lambda: True)

            mods = self._make_grpc_sdk_modules(exporter, exporter)
            mods["opentelemetry.sdk.metrics"].MeterProvider = meter
            with self.subTest(failure=failure), patch.dict(sys.modules, mods):
                code, out, err = self._delivery_cli()
                if failure is None:
                    self.assertEqual(code, 0, err)
                    self.assertIn("VERIFIED:", out)
                    continue
                self.assertEqual(code, 1, out)
                self.assertIn("ERROR: OTLP SDK", err)
                self.assertIn("flush", err)
                if failure != "provider":
                    self.assertIn("metrics:", err)
                self.assertNotIn("VERIFIED:", out)

    @patch.dict(os.environ, OTEL_EXPORTER_OTLP_PROTOCOL="http/json")
    def test_delivery_cli_http_rejection(self):
        from io import BytesIO

        def response(body):
            stream = BytesIO(body)
            stream.headers = {"Content-Type": "application/json"}
            return stream

        replies = [response(b"{}"), response(b'{"partialSuccess":{"rejectedDataPoints":1}}')]
        with patch("tools.otel_sink._OTLP_OPENER.open", side_effect=replies):
            code, out, err = self._delivery_cli()
        self.assertEqual(code, 1, out)
        self.assertIn("OTLP collector partialSuccess rejected=1", err)
        self.assertNotIn("VERIFIED:", out)

    def test_grpc_span_partial_success_rejected_fails_closed(self):
        import types
        from unittest.mock import patch

        for ps in (
            types.SimpleNamespace(rejected_spans=1, error_message=""),
            types.SimpleNamespace(rejected_spans=0, error_message="quota exceeded"),
        ):
            class _FakeGrpcSpanExporter:
                __module__ = "opentelemetry.exporter.otlp.proto.grpc.trace_exporter"

                def __init__(self, endpoint=None):
                    self._client = types.SimpleNamespace(
                        Export=lambda req, *a, **kw: types.SimpleNamespace(partial_success=ps)
                    )

                def export(self, batch):
                    self._client.Export(batch)
                    return types.SimpleNamespace(name="SUCCESS")

            class _FakeGrpcMetricExporter:
                __module__ = "opentelemetry.exporter.otlp.proto.grpc.metric_exporter"

                def __init__(self, endpoint=None):
                    self._client = types.SimpleNamespace(
                        Export=lambda req, *a, **kw: types.SimpleNamespace(
                            partial_success=types.SimpleNamespace(
                                rejected_data_points=0, error_message=""
                            )
                        )
                    )

                def export(self, batch):
                    self._client.Export(batch)
                    return types.SimpleNamespace(name="SUCCESS")

            mods = self._make_grpc_sdk_modules(_FakeGrpcSpanExporter, _FakeGrpcMetricExporter)
            with patch.dict(sys.modules, mods):
                sink = OTelSink(
                    state_dir=self.state_dir, endpoint="grpc://collector:4317", dry_run=False
                )
                sink.add_span(SpanContext("span.one", 1.0, 2.0))
                out = sink.export()
            self.assertFalse(sink.last_export_ok, f"expected fail for {ps!r}, got {out!r}")
            self.assertTrue(out.startswith("ERROR:"), f"expected ERROR for {ps!r}, got {out!r}")

    def test_grpc_metric_partial_success_rejected_fails_closed(self):
        import types
        from unittest.mock import patch

        cases = (
            (types.SimpleNamespace(rejected_data_points=2, error_message=""), "rejected=2"),
            (types.SimpleNamespace(rejected_data_points=0, error_message="metric quota exceeded"), "metric quota exceeded"),
        )
        for ps, expected_detail in cases:
            metric_rpc_calls = []

            class _FakeGrpcSpanExporter:
                __module__ = "opentelemetry.exporter.otlp.proto.grpc.trace_exporter"

                def __init__(self, endpoint=None):
                    self._client = types.SimpleNamespace(
                        Export=lambda req, *a, **kw: types.SimpleNamespace(
                            partial_success=types.SimpleNamespace(rejected_spans=0, error_message="")
                        )
                    )

                def export(self, batch):
                    self._client.Export(batch)
                    return types.SimpleNamespace(name="SUCCESS")

            class _FakeGrpcMetricExporter:
                __module__ = "opentelemetry.exporter.otlp.proto.grpc.metric_exporter"

                def __init__(self, endpoint=None):
                    def _rpc_export(req, *a, **kw):
                        metric_rpc_calls.append(req)
                        return types.SimpleNamespace(partial_success=ps)

                    self._client = types.SimpleNamespace(Export=_rpc_export)

                def export(self, batch):
                    self._client.Export(batch)
                    return types.SimpleNamespace(name="SUCCESS")

            mods = self._make_grpc_sdk_modules(_FakeGrpcSpanExporter, _FakeGrpcMetricExporter)
            with patch.dict(sys.modules, mods):
                sink = OTelSink(
                    state_dir=self.state_dir, endpoint="grpc://collector:4317", dry_run=False
                )
                sink.add_metric(Metric("fleet.agents", 3, "gauge", 1700000000.0))
                out = sink.export()
            self.assertEqual(len(metric_rpc_calls), 1, f"expected metric RPC call for {ps!r}, got {out!r}")
            self.assertFalse(sink.last_export_ok, f"expected fail for {ps!r}, got {out!r}")
            self.assertTrue(out.startswith("ERROR:"), f"expected ERROR for {ps!r}, got {out!r}")
            self.assertIn("partial_success", out, f"expected partial_success error for {ps!r}, got {out!r}")
            self.assertIn(expected_detail, out, f"expected {expected_detail!r} in {out!r}")

    def test_grpc_empty_proto3_partial_success_verifies(self):
        import types
        from unittest.mock import patch

        class _FakeGrpcSpanExporter:
            __module__ = "opentelemetry.exporter.otlp.proto.grpc.trace_exporter"

            def __init__(self, endpoint=None):
                self._client = types.SimpleNamespace(
                    Export=lambda req, *a, **kw: types.SimpleNamespace(
                        partial_success=types.SimpleNamespace(rejected_spans=0, error_message="")
                    )
                )

            def export(self, batch):
                self._client.Export(batch)
                return types.SimpleNamespace(name="SUCCESS")

        class _FakeGrpcMetricExporter:
            __module__ = "opentelemetry.exporter.otlp.proto.grpc.metric_exporter"

            def __init__(self, endpoint=None):
                self._client = types.SimpleNamespace(
                    Export=lambda req, *a, **kw: types.SimpleNamespace(
                        partial_success=types.SimpleNamespace(
                            rejected_data_points=0, error_message=""
                        )
                    )
                )

            def export(self, batch):
                self._client.Export(batch)
                return types.SimpleNamespace(name="SUCCESS")

        mods = self._make_grpc_sdk_modules(_FakeGrpcSpanExporter, _FakeGrpcMetricExporter)
        with patch.dict(sys.modules, mods):
            sink = OTelSink(
                state_dir=self.state_dir, endpoint="grpc://collector:4317", dry_run=False
            )
            sink.add_span(SpanContext("span.ok", 1.0, 2.0))
            sink.add_metric(Metric("fleet.ok", 1, "gauge", 1700000000.0))
            out = sink.export()
        self.assertTrue(sink.last_export_ok, out)
        self.assertTrue(out.startswith("VERIFIED:"), out)

    def test_exporter_return_value_partial_success_fails_closed(self):
        import types
        from unittest.mock import patch

        span_res = types.SimpleNamespace(
            name="SUCCESS",
            partial_success=types.SimpleNamespace(rejected_spans=1, error_message=""),
        )
        mods = self._make_grpc_sdk_modules(
            lambda endpoint=None: types.SimpleNamespace(export=lambda b: span_res),
            lambda endpoint=None: types.SimpleNamespace(
                export=lambda b: types.SimpleNamespace(name="SUCCESS")
            ),
        )
        with patch.dict(sys.modules, mods):
            sink = OTelSink(
                state_dir=self.state_dir, endpoint="grpc://collector:4317", dry_run=False
            )
            sink.add_span(SpanContext("span.ret", 1.0, 2.0))
            out = sink.export()
        self.assertFalse(sink.last_export_ok, out)
        self.assertTrue(out.startswith("ERROR:"), out)

    def test_grpc_exporter_without_inspectable_client_fails_closed(self):
        import types
        from unittest.mock import patch

        class _OpaqueGrpcSpanExporter:
            __module__ = "opentelemetry.exporter.otlp.proto.grpc.trace_exporter"

            def __init__(self, endpoint=None):
                pass

            def export(self, batch):
                return types.SimpleNamespace(name="SUCCESS")

        class _OpaqueGrpcMetricExporter:
            __module__ = "opentelemetry.exporter.otlp.proto.grpc.metric_exporter"

            def __init__(self, endpoint=None):
                pass

            def export(self, batch):
                return types.SimpleNamespace(name="SUCCESS")

        mods = self._make_grpc_sdk_modules(_OpaqueGrpcSpanExporter, _OpaqueGrpcMetricExporter)
        with patch.dict(sys.modules, mods):
            sink = OTelSink(
                state_dir=self.state_dir, endpoint="grpc://collector:4317", dry_run=False
            )
            sink.add_span(SpanContext("span.opaque", 1.0, 2.0))
            out = sink.export()
        self.assertFalse(sink.last_export_ok, out)
        self.assertTrue(out.startswith("ERROR:"), out)

    def test_grpc_success_without_observed_response_fails_closed(self):
        import types
        from unittest.mock import patch
        from tools.otel_sink import _ObservedExporter

        # 1. Direct _ObservedExporter: gRPC exporter returns SUCCESS while _rpc_responses is empty
        class _BypassGrpcSpanExporter:
            __module__ = "opentelemetry.exporter.otlp.proto.grpc.trace_exporter"

            def __init__(self, endpoint=None):
                self._client = types.SimpleNamespace(
                    Export=lambda req, *a, **kw: types.SimpleNamespace(
                        partial_success=types.SimpleNamespace(rejected_spans=0, error_message="")
                    )
                )

            def export(self, batch):
                # Simulates client replacement bypassing wrapper (e.g. __dict__ swap during retry)
                self.__dict__["_client"] = types.SimpleNamespace(
                    Export=lambda req, *a, **kw: types.SimpleNamespace(
                        partial_success=types.SimpleNamespace(rejected_spans=1, error_message="silent drop")
                    )
                )
                self._client.Export(batch)
                return types.SimpleNamespace(name="SUCCESS")

        failures, counts, calls = [], {}, {}
        obs = _ObservedExporter(_BypassGrpcSpanExporter(), failures, counts, "spans", calls)
        obs.export([types.SimpleNamespace(events=[])])
        self.assertEqual(counts.get("spans", 0), 0, f"unobserved gRPC batch must not be credited: {counts}")
        self.assertEqual(calls.get("spans", 0), 0, f"unobserved gRPC call must not be credited: {calls}")
        self.assertTrue(failures, "expected failure recorded when gRPC export has no observed collector response")

        # 2. End-to-end OTelSink: both span and metric gRPC exporters returning SUCCESS without observed response
        class _CleanGrpcSpanExporter:
            __module__ = "opentelemetry.exporter.otlp.proto.grpc.trace_exporter"

            def __init__(self, endpoint=None):
                self._client = types.SimpleNamespace(
                    Export=lambda req, *a, **kw: types.SimpleNamespace(
                        partial_success=types.SimpleNamespace(rejected_spans=0, error_message="")
                    )
                )

            def export(self, batch):
                self._client.Export(batch)
                return types.SimpleNamespace(name="SUCCESS")

        class _BypassGrpcMetricExporter:
            __module__ = "opentelemetry.exporter.otlp.proto.grpc.metric_exporter"

            def __init__(self, endpoint=None):
                self._client = types.SimpleNamespace(
                    Export=lambda req, *a, **kw: types.SimpleNamespace(
                        partial_success=types.SimpleNamespace(rejected_data_points=0, error_message="")
                    )
                )

            def export(self, batch):
                # Returns SUCCESS without calling wrapped _client.Export
                return types.SimpleNamespace(name="SUCCESS")

        mods_span = self._make_grpc_sdk_modules(_BypassGrpcSpanExporter, _BypassGrpcMetricExporter)
        with patch.dict(sys.modules, mods_span):
            sink = OTelSink(state_dir=self.state_dir, endpoint="grpc://collector:4317", dry_run=False)
            sink.add_span(SpanContext("span.unobserved", 1.0, 2.0))
            out = sink.export()
        self.assertFalse(sink.last_export_ok, out)
        self.assertTrue(out.startswith("ERROR:"), out)

        mods_metric = self._make_grpc_sdk_modules(_CleanGrpcSpanExporter, _BypassGrpcMetricExporter)
        with patch.dict(sys.modules, mods_metric):
            sink_m = OTelSink(state_dir=self.state_dir, endpoint="grpc://collector:4317", dry_run=False)
            sink_m.add_metric(Metric("metric.unobserved", 1, "gauge", 1700000000.0))
            out_m = sink_m.export()
        self.assertFalse(sink_m.last_export_ok, out_m)
        self.assertTrue(out_m.startswith("ERROR:"), out_m)

    def test_grpc_client_replacement_during_retry_retains_observation(self):
        import types
        from unittest.mock import patch
        from tools.otel_sink import _ObservedExporter

        def _make_retry_span_exporter(retry_ps):
            class _RetryGrpcSpanExporter:
                __module__ = "opentelemetry.exporter.otlp.proto.grpc.trace_exporter"

                def __init__(self, endpoint=None):
                    def _fail_first(req, *a, **kw):
                        raise RuntimeError("transient UNAVAILABLE")

                    self._client = types.SimpleNamespace(Export=_fail_first)

                def export(self, batch):
                    try:
                        self._client.Export(batch)
                    except RuntimeError:
                        self._client = types.SimpleNamespace(
                            Export=lambda req, *a, **kw: types.SimpleNamespace(partial_success=retry_ps)
                        )
                        self._client.Export(batch)
                    return types.SimpleNamespace(name="SUCCESS")

            return _RetryGrpcSpanExporter

        class _CleanGrpcMetricExporter:
            __module__ = "opentelemetry.exporter.otlp.proto.grpc.metric_exporter"

            def __init__(self, endpoint=None):
                self._client = types.SimpleNamespace(
                    Export=lambda req, *a, **kw: types.SimpleNamespace(
                        partial_success=types.SimpleNamespace(rejected_data_points=0, error_message="")
                    )
                )

            def export(self, batch):
                self._client.Export(batch)
                return types.SimpleNamespace(name="SUCCESS")

        # 1. Retry after client replacement with partial_success rejection must fail closed with partial_success
        mods_rej = self._make_grpc_sdk_modules(
            _make_retry_span_exporter(types.SimpleNamespace(rejected_spans=1, error_message="dropped on retry")),
            _CleanGrpcMetricExporter,
        )
        with patch.dict(sys.modules, mods_rej):
            sink_rej = OTelSink(state_dir=self.state_dir, endpoint="grpc://collector:4317", dry_run=False)
            sink_rej.add_span(SpanContext("span.retry.rej", 1.0, 2.0))
            out_rej = sink_rej.export()
        self.assertFalse(sink_rej.last_export_ok, out_rej)
        self.assertTrue(out_rej.startswith("ERROR:"), out_rej)
        self.assertIn("partial_success", out_rej)
        self.assertIn("dropped on retry", out_rej)

        # 2. Retry after client replacement with clean collector response verifies
        mods_ok = self._make_grpc_sdk_modules(
            _make_retry_span_exporter(types.SimpleNamespace(rejected_spans=0, error_message="")),
            _CleanGrpcMetricExporter,
        )
        with patch.dict(sys.modules, mods_ok):
            sink_ok = OTelSink(state_dir=self.state_dir, endpoint="grpc://collector:4317", dry_run=False)
            sink_ok.add_span(SpanContext("span.retry.ok", 1.0, 2.0))
            out_ok = sink_ok.export()
        self.assertTrue(sink_ok.last_export_ok, out_ok)
        self.assertTrue(out_ok.startswith("VERIFIED:"), out_ok)

        # 3. Client replaced via __dict__ between exports is re-wrapped on next export
        class _SwappableGrpcExporter:
            __module__ = "opentelemetry.exporter.otlp.proto.grpc.trace_exporter"

            def __init__(self):
                self._client = types.SimpleNamespace(
                    Export=lambda req, *a, **kw: types.SimpleNamespace(
                        partial_success=types.SimpleNamespace(rejected_spans=0, error_message="")
                    )
                )

            def export(self, batch):
                self._client.Export(batch)
                return types.SimpleNamespace(name="SUCCESS")

        inner = _SwappableGrpcExporter()
        failures, counts, calls = [], {}, {}
        obs = _ObservedExporter(inner, failures, counts, "spans", calls)
        obs.export([types.SimpleNamespace(events=[])])
        self.assertEqual((counts.get("spans"), calls.get("spans"), failures), (1, 1, []))

        inner.__dict__["_client"] = types.SimpleNamespace(
            Export=lambda req, *a, **kw: types.SimpleNamespace(
                partial_success=types.SimpleNamespace(rejected_spans=2, error_message="replaced client drop")
            )
        )
        obs.export([types.SimpleNamespace(events=[])])
        self.assertEqual(counts.get("spans"), 1, f"rejected batch must not be credited: {counts}")
        self.assertTrue(any("partial_success" in f and "replaced client drop" in f for f in failures), failures)

    def _make_fake_grpc_sdk(self, captured):
        import types
        Result = types.SimpleNamespace(SUCCESS=types.SimpleNamespace(name="SUCCESS"))
        procs = []

        def _mk_tracer(resource=None):
            def _start_span(name, **kw):
                sp = types.SimpleNamespace(
                    name=name,
                    events=[],
                    add_event=lambda n, **ek: sp.events.append(n),
                    end=lambda **ek: None,
                )
                return sp

            def _force_flush():
                for p in procs:
                    p.exporter.export([types.SimpleNamespace(events=[])])
                return True

            return types.SimpleNamespace(
                add_span_processor=lambda p: procs.append(p),
                get_tracer=lambda _: types.SimpleNamespace(start_span=_start_span),
                force_flush=_force_flush,
                shutdown=lambda: True,
            )

        def _mk_meter(metric_readers, resource=None):
            return types.SimpleNamespace(
                get_meter=lambda _: types.SimpleNamespace(),
                force_flush=lambda: True,
                shutdown=lambda: True,
            )

        def _mk_span_exporter(endpoint):
            captured["span_endpoints"].append(endpoint)
            return types.SimpleNamespace(export=lambda b: Result.SUCCESS, shutdown=lambda: True)

        def _mk_metric_exporter(endpoint):
            captured["metric_endpoints"].append(endpoint)
            return types.SimpleNamespace(export=lambda b: Result.SUCCESS, shutdown=lambda: True)

        return {
            **{
                n: types.ModuleType(n)
                for n in (
                    "opentelemetry",
                    "opentelemetry.sdk",
                    "opentelemetry.exporter",
                    "opentelemetry.exporter.otlp",
                    "opentelemetry.exporter.otlp.proto",
                    "opentelemetry.exporter.otlp.proto.grpc",
                )
            },
            "opentelemetry.trace": types.SimpleNamespace(set_span_in_context=lambda sp: sp),
            "opentelemetry.sdk.trace": types.SimpleNamespace(TracerProvider=_mk_tracer),
            "opentelemetry.sdk.trace.export": types.SimpleNamespace(
                BatchSpanProcessor=lambda e: types.SimpleNamespace(exporter=e)
            ),
            "opentelemetry.exporter.otlp.proto.grpc.trace_exporter": types.SimpleNamespace(
                OTLPSpanExporter=_mk_span_exporter
            ),
            "opentelemetry.sdk.metrics": types.SimpleNamespace(MeterProvider=_mk_meter),
            "opentelemetry.sdk.metrics.export": types.SimpleNamespace(
                PeriodicExportingMetricReader=lambda e: types.SimpleNamespace(exporter=e)
            ),
            "opentelemetry.exporter.otlp.proto.grpc.metric_exporter": types.SimpleNamespace(
                OTLPMetricExporter=_mk_metric_exporter
            ),
        }

    def test_http_json_protocol_selection_posts_both_signals(self):
        from io import BytesIO
        from tools import otel_sink

        def response(*args, **kwargs):
            body = BytesIO(b"{}")
            body.headers = {"Content-Type": "application/json"}
            return body

        endpoint = "http://localhost:4317"
        for env, kwargs in (
            ({}, {"protocol": "http/json"}),
            ({"OTEL_EXPORTER_OTLP_PROTOCOL": "http/json"}, {}),
            ({"OTEL_EXPORTER_OTLP_PROTOCOL": "grpc"}, {"protocol": "http/json"}),
        ):
            with self.subTest(env=env, kwargs=kwargs), patch.dict(os.environ, env), patch.object(
                otel_sink._OTLP_OPENER, "open", side_effect=response
            ) as opened, patch.object(OTelSink, "_init_exporter") as init_grpc:
                sink = OTelSink(state_dir=self.state_dir, endpoint=endpoint, **kwargs)
                sink.add_span(SpanContext("wave", 1.0, 2.0))
                sink.add_metric(Metric("agents", 3, "gauge", 2.0))
                result = sink.export()
                self.assertTrue(sink.last_export_ok, result)
                init_grpc.assert_not_called()
                traces, metrics = [call.args[0] for call in opened.call_args_list]
                for request, signal in ((traces, "traces"), (metrics, "metrics")):
                    self.assertEqual(request.get_method(), "POST")
                    self.assertEqual(request.full_url, f"{endpoint}/v1/{signal}")
                    self.assertEqual(request.get_header("Content-type"), "application/json")
                spans = json.loads(traces.data)["resourceSpans"][0]["scopeSpans"][0]["spans"]
                points = json.loads(metrics.data)["resourceMetrics"][0]["scopeMetrics"][0]["metrics"]
                self.assertEqual(spans[0]["name"], "wave")
                self.assertEqual(points[0]["name"], "agents")

    def test_default_protocol_is_grpc_even_on_http_endpoint(self):
        endpoint = "http://localhost:4318"
        captured = {"span_endpoints": [], "metric_endpoints": []}
        with patch.dict(sys.modules, self._make_fake_grpc_sdk(captured)), patch(
            "tools.otel_sink._post_otlp_json"
        ) as post:
            sink = OTelSink(state_dir=self.state_dir, endpoint=endpoint)
            sink.add_span(SpanContext("wave", 1.0, 2.0))
            result = sink.export()
            self.assertTrue(sink.last_export_ok, result)
            post.assert_not_called()
            self.assertEqual(captured["span_endpoints"], [endpoint])
            self.assertEqual(captured["metric_endpoints"], [endpoint])

    def test_unsupported_protocol_argument_never_falls_back(self):
        for protocol in ("http/protobuf", "  "):
            with self.subTest(protocol=protocol), patch.dict(
                os.environ, OTEL_EXPORTER_OTLP_PROTOCOL="grpc"
            ), patch.object(OTelSink, "_init_exporter") as init_grpc, patch(
                "tools.otel_sink._post_otlp_json"
            ) as post:
                sink = OTelSink(state_dir=self.state_dir, endpoint="http://localhost:4317", protocol=protocol)
                result = sink.export()
                self.assertFalse(sink.last_export_ok, result)
                self.assertTrue(result.startswith("ERROR:"), result)
                self.assertIn("Unsupported OTLP protocol", result)
                init_grpc.assert_not_called()
                post.assert_not_called()

    def test_grpc_http_scheme_routing_and_scheme_preservation(self):
        """http://localhost:4317 routes to gRPC SDK preserving scheme verbatim."""
        from unittest.mock import patch
        from tools import otel_sink

        cases = [
            ("http://localhost:4317", {"OTEL_EXPORTER_OTLP_PROTOCOL": "grpc"}, None),
            ("http://localhost:4317", {}, "grpc"),
            ("http://localhost:4317", {}, None),
            ("http://localhost:4317/", {}, None),
        ]
        for ep, env_patch, proto_arg in cases:
            captured = {"span_endpoints": [], "metric_endpoints": []}
            mods = self._make_fake_grpc_sdk(captured)
            clean_env = {k: v for k, v in os.environ.items() if k != "OTEL_EXPORTER_OTLP_PROTOCOL"}
            clean_env.update(env_patch)
            with patch.dict(os.environ, clean_env, clear=True), patch.dict(sys.modules, mods), patch.object(
                otel_sink, "_post_otlp_json", side_effect=AssertionError("unexpected HTTP JSON POST")
            ):
                kw = {"protocol": proto_arg} if proto_arg is not None else {}
                s = OTelSink(state_dir=self.state_dir, endpoint=ep, dry_run=False, **kw)
                s.add_span(SpanContext("grpc.span", 1.0, 2.0))
                s.add_metric(Metric("grpc.metric", 1, "gauge", 2.0))
                res = s.export()
                self.assertTrue(s.last_export_ok, (ep, env_patch, proto_arg, res))
                self.assertTrue(res.startswith("VERIFIED:"), (ep, env_patch, proto_arg, res))
                self.assertEqual(captured["span_endpoints"], [ep])
                self.assertEqual(captured["metric_endpoints"], [ep])

    def test_grpc_protocol_overrides_local_http_collector(self):
        """OTEL_EXPORTER_OTLP_PROTOCOL=grpc routes http://127.0.0.1:<port> to gRPC with 0 HTTP requests."""
        from unittest.mock import patch

        col = _LocalOTLPCollector(200)
        self.addCleanup(col.close)
        captured = {"span_endpoints": [], "metric_endpoints": []}
        mods = self._make_fake_grpc_sdk(captured)
        with patch.dict(os.environ, {"OTEL_EXPORTER_OTLP_PROTOCOL": "grpc"}), patch.dict(sys.modules, mods):
            s = OTelSink(state_dir=self.state_dir, endpoint=col.url, dry_run=False)
            s.add_span(SpanContext("grpc.local", 1.0, 2.0))
            s.add_metric(Metric("grpc.local.m", 2, "counter", 2.0))
            res = s.export()
            self.assertTrue(s.last_export_ok, res)
            self.assertTrue(res.startswith("VERIFIED:"), res)
            self.assertEqual(captured["span_endpoints"], [col.url])
            self.assertEqual(captured["metric_endpoints"], [col.url])
            self.assertEqual(col.requests, [])

    def test_explicit_http_json_protocol_overrides_port_4317(self):
        """OTEL_EXPORTER_OTLP_PROTOCOL=http/json wins even on port 4317."""
        from unittest.mock import patch
        from tools import otel_sink

        posted = []
        with patch.dict(os.environ, {"OTEL_EXPORTER_OTLP_PROTOCOL": "http/json"}), patch.object(
            otel_sink, "_post_otlp_json", side_effect=lambda url, payload: posted.append(url)
        ):
            s = OTelSink(state_dir=self.state_dir, endpoint="http://localhost:4317", dry_run=False)
            s.add_span(SpanContext("http.span", 1.0, 2.0))
            s.add_metric(Metric("http.metric", 3, "gauge", 2.0))
            res = s.export()
            self.assertTrue(s.last_export_ok, res)
            self.assertTrue(res.startswith("VERIFIED:"), res)
            self.assertEqual(
                posted,
                ["http://localhost:4317/v1/traces", "http://localhost:4317/v1/metrics"],
            )

    def test_unsupported_protocol_and_mismatched_endpoint_fail_closed(self):
        """Unsupported protocol or http/json with non-HTTP endpoint fails closed in API and CLI."""
        from unittest.mock import patch

        col = _LocalOTLPCollector(200)
        self.addCleanup(col.close)
        captured = {"span_endpoints": [], "metric_endpoints": []}
        mods = self._make_fake_grpc_sdk(captured)

        bad_cases = [
            (col.url, {"OTEL_EXPORTER_OTLP_PROTOCOL": "http/protobuf"}, "Unsupported OTLP protocol"),
            (col.url, {"OTEL_EXPORTER_OTLP_PROTOCOL": "bogus"}, "Unsupported OTLP protocol"),
            ("grpc://collector:4317", {"OTEL_EXPORTER_OTLP_PROTOCOL": "http/json"}, "http/json"),
        ]
        for ep, env_patch, expected_msg in bad_cases:
            with patch.dict(os.environ, env_patch), patch.dict(sys.modules, mods):
                s = OTelSink(state_dir=self.state_dir, endpoint=ep, dry_run=False)
                s.add_span(SpanContext("bad.proto", 1.0, 2.0))
                res = s.export()
                self.assertFalse(s.last_export_ok, (ep, env_patch, res))
                self.assertTrue(res.startswith("ERROR:"), (ep, env_patch, res))
                self.assertIn(expected_msg, res)

            proc = self._run_cli(
                ["--endpoint", ep, "--state-dir", str(self.state_dir)],
                env_extra=env_patch,
            )
            self.assertNotEqual(proc.returncode, 0, (ep, env_patch, proc.stdout, proc.stderr))
            self.assertIn("ERROR:", proc.stderr + proc.stdout)
        self.assertEqual(col.requests, [])
        self.assertEqual(captured["span_endpoints"], [])

    def test_cli_protocol_flag_wired_to_otel_sink(self):
        """CLI --protocol grpc is accepted and wired to OTelSink(protocol=...)."""
        from unittest.mock import MagicMock, patch
        from tools import otel_sink

        fake_sink = MagicMock()
        fake_sink.last_export_ok = True
        fake_sink.export.return_value = "VERIFIED: ok"
        with patch.object(otel_sink, "OTelSink", return_value=fake_sink) as mock_cls, patch.object(
            sys,
            "argv",
            ["otel_sink.py", "--endpoint", "http://localhost:4317", "--protocol", "grpc", "--state-dir", str(self.state_dir)],
        ):
            with self.assertRaises(SystemExit) as ctx:
                otel_sink.main()
            self.assertEqual(ctx.exception.code, 0)
            mock_cls.assert_called_once()
            self.assertEqual(mock_cls.call_args.kwargs.get("protocol"), "grpc")

        dry = self._run_cli(
            ["--dry-run", "--protocol", "grpc", "--endpoint", "http://localhost:4317", "--state-dir", str(self.state_dir)]
        )
        self.assertEqual(dry.returncode, 0, dry.stderr)


if __name__ == "__main__":
    unittest.main()
