#!/usr/bin/env python3
"""
OpenTelemetry tracing integration for aesop.
INDEX: OpenTelemetry tracing integration (spans/metrics emitter for fleet observability)

Maps aesop observability data (fleet heartbeats, agent lifecycle events,
gate activations) onto OTel spans/metrics, emitting OTLP to a configurable
endpoint (env OTEL_EXPORTER_OTLP_ENDPOINT).

Modes:
  --dry-run: Print span tree to stdout (no network, no SDK required)
  Default: Export spans/metrics via OTLP to configured endpoint

Features:
  - No hard dependency on opentelemetry-sdk (optional extra)
  - Graceful ImportError when SDK absent
  - --dry-run works WITHOUT SDK (hand-rolled span-tree print for CI testing)
  - Hermetic: fake exporter for testing, no network in tests

CLI:
  python tools/otel_sink.py [--dry-run] [--endpoint URL] [--state-dir DIR]
    --dry-run: Print span tree instead of exporting
    --endpoint: OTLP endpoint (default: env OTEL_EXPORTER_OTLP_ENDPOINT)
    --state-dir: State directory (default: AESOP_STATE_ROOT or ./state)
"""

import argparse
import json
import os
import secrets
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import List, Dict, Any, Optional
from urllib import error as urllib_error, parse as urllib_parse, request as urllib_request

# Ensure tools module is importable
repo_root = Path(__file__).parent.parent
if str(repo_root) not in sys.path:
    sys.path.insert(0, str(repo_root))

from tools.common import get_state_dir
from state_store.read_api import ReadAPI


class SpanContext:
    """Represents an OpenTelemetry span (not the SDK span, just our model)."""

    def __init__(
        self,
        name: str,
        start_time: float,
        end_time: Optional[float] = None,
        attributes: Optional[Dict[str, Any]] = None,
        parent_span: Optional["SpanContext"] = None
    ):
        """Initialize a span context.

        Args:
            name: Span name (operation identifier)
            start_time: Start time as epoch seconds
            end_time: End time as epoch seconds (optional)
            attributes: Key-value attributes for the span
            parent_span: Optional parent span for nesting
        """
        self.name = name
        self.start_time = start_time
        self.end_time = end_time
        self.attributes = attributes or {}
        self.parent_span = parent_span
        self.events: List[SpanContext] = []

    def add_event(self, span: "SpanContext"):
        """Add a nested span event."""
        self.events.append(span)

    def duration_ms(self) -> float:
        """Return span duration in milliseconds."""
        if self.end_time is None:
            return 0.0
        return (self.end_time - self.start_time) * 1000.0


class Metric:
    """Represents an OpenTelemetry metric (gauge, counter, or histogram)."""

    def __init__(
        self,
        name: str,
        value: float,
        metric_type: str,  # "gauge", "counter", or "histogram"
        timestamp: float,
        attributes: Optional[Dict[str, Any]] = None
    ):
        """Initialize a metric.

        Args:
            name: Metric name (e.g., "fleet.agents.active")
            value: Numeric value
            metric_type: Type of metric ("gauge", "counter", or "histogram")
            timestamp: Metric timestamp as epoch seconds
            attributes: Optional labels/dimensions
        """
        self.name = name
        self.value = value
        self.metric_type = metric_type
        self.timestamp = timestamp
        self.attributes = attributes or {}


class FakeExporter:
    """Fake exporter for hermetic testing (no network, no SDK)."""

    def __init__(self):
        self.spans: List[SpanContext] = []
        self.metrics: List[Metric] = []
        self.flushed: bool = False
        self.shut_down: bool = False

    def export_spans(self, spans: List[SpanContext]):
        """Collect spans for inspection."""
        self.spans.extend(spans)

    def export_metrics(self, metrics: List[Metric]):
        """Collect metrics for inspection."""
        self.metrics.extend(metrics)

    def force_flush(self) -> bool:
        """Record flush and succeed."""
        self.flushed = True
        return True

    def shutdown(self):
        """Record shutdown."""
        self.shut_down = True


def _unix_ns(ts: Optional[float]) -> str:
    return str(int(round((ts if ts is not None else time.time()) * 1_000_000_000)))


def _otlp_value(val: Any) -> Dict[str, Any]:
    if isinstance(val, bool):
        return {"boolValue": val}
    if isinstance(val, int):
        return {"intValue": str(val)}
    if isinstance(val, float):
        return {"doubleValue": val}
    return {"stringValue": str(val)}


def _otlp_attrs(attrs: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [{"key": str(k), "value": _otlp_value(v)} for k, v in (attrs or {}).items()]


def _build_otlp_traces_payload(spans: List[SpanContext]) -> Dict[str, Any]:
    trace_id = secrets.token_hex(16)
    id_map = {id(s): secrets.token_hex(8) for s in spans}
    otlp_spans = []
    for s in spans:
        entry: Dict[str, Any] = {
            "traceId": trace_id,
            "spanId": id_map[id(s)],
            "name": s.name,
            "kind": 1,
            "startTimeUnixNano": _unix_ns(s.start_time),
            "endTimeUnixNano": _unix_ns(s.end_time if s.end_time is not None else s.start_time),
            "attributes": _otlp_attrs(s.attributes),
            "events": [
                {"name": ev.name, "timeUnixNano": _unix_ns(ev.start_time), "attributes": _otlp_attrs(ev.attributes)}
                for ev in s.events
            ],
        }
        if s.parent_span is not None and id(s.parent_span) in id_map:
            entry["parentSpanId"] = id_map[id(s.parent_span)]
        otlp_spans.append(entry)
    return {
        "resourceSpans": [{
            "resource": {"attributes": _otlp_attrs({"service.name": "aesop"})},
            "scopeSpans": [{"scope": {"name": "aesop.otel_sink"}, "spans": otlp_spans}],
        }]
    }


def _build_otlp_metrics_payload(metrics: List[Metric]) -> Dict[str, Any]:
    otlp_metrics = []
    for m in metrics:
        ts_ns = _unix_ns(m.timestamp)
        attrs = _otlp_attrs(m.attributes)
        if m.metric_type == "counter":
            dp = {"timeUnixNano": ts_ns, "asDouble": float(m.value), "attributes": attrs}
            otlp_metrics.append({"name": m.name, "sum": {"dataPoints": [dp], "aggregationTemporality": 2, "isMonotonic": True}})
        elif m.metric_type == "histogram":
            dp = {"timeUnixNano": ts_ns, "count": "1", "sum": float(m.value), "bucketCounts": ["1"], "explicitBounds": [], "attributes": attrs}
            otlp_metrics.append({"name": m.name, "histogram": {"dataPoints": [dp], "aggregationTemporality": 2}})
        else:
            dp = {"timeUnixNano": ts_ns, "asDouble": float(m.value), "attributes": attrs}
            otlp_metrics.append({"name": m.name, "gauge": {"dataPoints": [dp]}})
    return {
        "resourceMetrics": [{
            "resource": {"attributes": _otlp_attrs({"service.name": "aesop"})},
            "scopeMetrics": [{"scope": {"name": "aesop.otel_sink"}, "metrics": otlp_metrics}],
        }]
    }


def _post_otlp_json(url: str, payload: Dict[str, Any], timeout: float = 10.0) -> None:
    body = json.dumps(payload).encode("utf-8")
    req = urllib_request.Request(url, data=body, headers={"Content-Type": "application/json"}, method="POST")
    with urllib_request.urlopen(req, timeout=timeout) as resp:
        resp.read()
        status = getattr(resp, "status", 200)
        if not (200 <= status < 300):
            raise RuntimeError(f"OTLP collector returned HTTP {status} for {url}")


class OTelSink:
    """Main OpenTelemetry sink: ingests state surfaces, emits spans/metrics."""

    def __init__(
        self,
        state_dir: Optional[Path] = None,
        endpoint: Optional[str] = None,
        dry_run: bool = False,
        exporter: Optional[Any] = None,
    ):
        """Initialize OTel sink.

        Args:
            state_dir: State directory (default: from common.get_state_dir())
            endpoint: OTLP endpoint (default: env OTEL_EXPORTER_OTLP_ENDPOINT)
            dry_run: If True, print preview span tree instead of exporting
            exporter: Optional exporter implementing export_spans/export_metrics/force_flush/shutdown
        """
        self.state_dir = Path(state_dir) if state_dir else get_state_dir()
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.api = ReadAPI(self.state_dir)
        self.endpoint = endpoint or os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT")
        self.dry_run = dry_run
        self._exporter = exporter
        self.last_export_ok = False
        self.spans: List[SpanContext] = []
        self.metrics: List[Metric] = []
        self._sdk_available = False

        self._check_sdk_availability()
        if not dry_run and not exporter and self.endpoint and not self._is_http_endpoint() and self._sdk_available:
            self._init_exporter()

    def _is_http_endpoint(self) -> bool:
        if not self.endpoint:
            return False
        parsed = urllib_parse.urlparse(self.endpoint)
        return parsed.scheme in ("http", "https") and bool(parsed.netloc)

    def _check_sdk_availability(self):
        """Check if opentelemetry-sdk (not just API namespace) is installed."""
        try:
            import opentelemetry.sdk.trace  # noqa: F401 -- import-success check
            self._sdk_available = True
        except (ImportError, ModuleNotFoundError):
            self._sdk_available = False
        if not self._sdk_available and not self.dry_run and self.endpoint and not self._is_http_endpoint():
            print(
                "WARNING: opentelemetry-sdk not installed for non-HTTP endpoint. "
                "Install opentelemetry-sdk or use an HTTP OTLP endpoint / --dry-run.",
                file=sys.stderr,
            )

    def _init_exporter(self):
        """Initialize the real OTLP exporter (if SDK available)."""
        if not self._sdk_available or self.dry_run or not self.endpoint:
            return

        try:
            from opentelemetry.sdk.trace import TracerProvider
            from opentelemetry.sdk.trace.export import BatchSpanProcessor
            from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
            from opentelemetry.sdk.metrics import MeterProvider
            from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
            from opentelemetry.exporter.otlp.proto.grpc.metric_exporter import OTLPMetricExporter

            # Initialize tracing
            self._trace_provider = TracerProvider()
            otlp_exporter = OTLPSpanExporter(endpoint=self.endpoint)
            self._trace_provider.add_span_processor(BatchSpanProcessor(otlp_exporter))

            # Initialize metrics
            metric_exporter = OTLPMetricExporter(endpoint=self.endpoint)
            self._metrics_reader = PeriodicExportingMetricReader(metric_exporter)
            self._meter_provider = MeterProvider(metric_readers=[self._metrics_reader])

            self._tracer = self._trace_provider.get_tracer(__name__)
            self._meter = self._meter_provider.get_meter(__name__)
        except ImportError as e:
            print(
                f"WARNING: Failed to initialize OTLP exporter: {e}",
                file=sys.stderr
            )
            self._sdk_available = False

    def ingest_heartbeats(self):
        """Ingest heartbeat files as liveness metrics and spans."""
        heartbeat_dir = self.state_dir / "heartbeats"
        if not heartbeat_dir.exists():
            return

        now = time.time()

        for hb_file in heartbeat_dir.iterdir():
            if not hb_file.is_file():
                continue

            try:
                content = hb_file.read_text().strip().split("\n")
                epoch_str = content[0].strip()
                epoch = int(epoch_str)
                age_s = max(0, now - epoch)

                # Metric: heartbeat freshness
                metric = Metric(
                    name=f"heartbeat.fresh.{hb_file.name}",
                    value=age_s,
                    metric_type="gauge",
                    timestamp=now,
                    attributes={"component": hb_file.name}
                )
                self.metrics.append(metric)

                # Span: heartbeat event
                span = SpanContext(
                    name=f"heartbeat.{hb_file.name}",
                    start_time=epoch,
                    end_time=now,
                    attributes={
                        "component": hb_file.name,
                        "age_seconds": age_s
                    }
                )
                self.spans.append(span)

            except (ValueError, IndexError):
                continue

    def ingest_tracker_state(self):
        """Ingest tracker state as metrics (items by status) via read API facade."""
        data = self.api.read_tracker_snapshot()
        if not data:
            return

        items = data.get("items", [])
        now = time.time()

        # Count items by status
        status_counts: Dict[str, int] = {}
        for item in items:
            status = item.get("status", "unknown")
            status_counts[status] = status_counts.get(status, 0) + 1

        # Create metrics for each status
        for status, count in status_counts.items():
            metric = Metric(
                name="tracker.items.by_status",
                value=count,
                metric_type="gauge",
                timestamp=now,
                attributes={"status": status}
            )
            self.metrics.append(metric)

        # Total items metric
        total_metric = Metric(
            name="tracker.items.total",
            value=len(items),
            metric_type="gauge",
            timestamp=now
        )
        self.metrics.append(total_metric)

    def ingest_orchestrator_status(self):
        """Ingest orchestrator status as orchestrator phase span via read API facade."""
        data = self.api.read_orchestrator_status()
        if not data:
            return

        phase = data.get("phase", "unknown")
        activity = data.get("activity", "")
        updated_at_str = data.get("updated_at", "")

        now = time.time()

        # Try to parse updated_at for span timing
        try:
            normalized = updated_at_str.replace("Z", "+00:00")
            updated_at = datetime.fromisoformat(normalized)
            updated_epoch = updated_at.timestamp()
        except (ValueError, TypeError):
            updated_epoch = now - 60  # Assume updated 1 min ago if unparseable

        span = SpanContext(
            name="orchestrator.phase",
            start_time=updated_epoch,
            end_time=now,
            attributes={
                "phase": phase,
                "activity": activity
            }
        )
        self.spans.append(span)

        # Metric: current phase
        metric = Metric(
            name="orchestrator.phase",
            value=1,  # Always 1; distinguish phases via attributes
            metric_type="gauge",
            timestamp=now,
            attributes={"phase": phase}
        )
        self.metrics.append(metric)

    def ingest_event_store(self):
        """Ingest agent lifecycle events from state_store as agent spans."""
        try:
            from state_store.store import EventStore
        except ImportError:
            return

        db_path = self.state_dir / "tracker_events.db"
        if not db_path.exists():
            return

        try:
            store = EventStore(str(db_path))
            events = store.read_all()
        except Exception:
            return

        now = time.time()

        # Fold events into agent spans by agent_id
        agent_spans: Dict[str, Dict[str, float]] = {}

        for event in events:
            event_type = event.get("type")
            payload = event.get("payload", {})
            agent_id = payload.get("agent_id")
            ts = payload.get("timestamp", event.get("ts", now))

            if not agent_id:
                continue

            if agent_id not in agent_spans:
                agent_spans[agent_id] = {
                    "dispatch": None,
                    "start": None,
                    "end": None,
                    "status": "unknown"
                }

            if event_type == "agent_dispatched":
                agent_spans[agent_id]["dispatch"] = ts
                agent_spans[agent_id]["start"] = ts
            elif event_type == "agent_working":
                if agent_spans[agent_id]["start"] is None:
                    agent_spans[agent_id]["start"] = ts
            elif event_type == "agent_done":
                agent_spans[agent_id]["end"] = ts
                agent_spans[agent_id]["status"] = "done"
            elif event_type == "agent_stalled":
                agent_spans[agent_id]["end"] = ts
                agent_spans[agent_id]["status"] = "stalled"

        # Create spans from agent lifecycle data
        for agent_id, timing in agent_spans.items():
            start = timing["start"] or now - 60
            end = timing["end"] or now

            span = SpanContext(
                name=f"agent.{agent_id}",
                start_time=start,
                end_time=end,
                attributes={
                    "agent_id": agent_id,
                    "status": timing["status"]
                }
            )
            self.spans.append(span)

    def add_span(self, span: SpanContext):
        """Manually add a span (for testing)."""
        self.spans.append(span)

    def add_metric(self, metric: Metric):
        """Manually add a metric (for testing)."""
        self.metrics.append(metric)

    def export(self) -> str:
        """Export spans/metrics or render dry-run preview."""
        if self.dry_run:
            self.last_export_ok = True
            return self._export_dry_run()
        if self._exporter is not None or self.endpoint:
            return self._export_otlp()
        self.last_export_ok = False
        return "ERROR: No endpoint configured (PREVIEW requires --dry-run)."

    def _export_dry_run(self) -> str:
        """Export as formatted preview span tree (no network, no SDK required)."""
        lines = []
        lines.append("=== OpenTelemetry Span Tree (PREVIEW --dry-run, not exported) ===\n")

        # Spans
        if self.spans:
            lines.append("Spans:")
            for span in self.spans:
                duration_ms = span.duration_ms()
                attrs_str = ", ".join(
                    f"{k}={v}" for k, v in span.attributes.items()
                ) if span.attributes else ""
                attrs_suffix = f" [{attrs_str}]" if attrs_str else ""

                lines.append(
                    f"  - {span.name}: {duration_ms:.1f}ms{attrs_suffix}"
                )

                if span.events:
                    for event in span.events:
                        event_duration_ms = event.duration_ms()
                        event_attrs_str = ", ".join(
                            f"{k}={v}" for k, v in event.attributes.items()
                        ) if event.attributes else ""
                        event_attrs_suffix = f" [{event_attrs_str}]" if event_attrs_str else ""
                        lines.append(
                            f"    - {event.name}: {event_duration_ms:.1f}ms{event_attrs_suffix}"
                        )
            lines.append("")

        # Metrics
        if self.metrics:
            lines.append("Metrics:")
            for metric in self.metrics:
                attrs_str = ", ".join(
                    f"{k}={v}" for k, v in metric.attributes.items()
                ) if metric.attributes else ""
                attrs_suffix = f" {{{attrs_str}}}" if attrs_str else ""

                lines.append(
                    f"  - {metric.name} ({metric.metric_type}): {metric.value}{attrs_suffix}"
                )
            lines.append("")

        lines.append(f"Total spans: {len(self.spans)}")
        lines.append(f"Total metrics: {len(self.metrics)}")

        return "\n".join(lines)

    def _export_otlp(self) -> str:
        """Convert, transmit, and flush recorded spans and metrics via OTLP."""
        self.last_export_ok = False
        try:
            if self._exporter is not None:
                self._exporter.export_spans(list(self.spans))
                self._exporter.export_metrics(list(self.metrics))
                if hasattr(self._exporter, "force_flush") and self._exporter.force_flush() is False:
                    return "ERROR: Export flush returned False"
                if hasattr(self._exporter, "shutdown"):
                    self._exporter.shutdown()
                self.last_export_ok = True
                return f"VERIFIED: Exported {len(self.spans)} spans and {len(self.metrics)} metrics via exporter"

            if self._is_http_endpoint():
                base = self.endpoint.rstrip("/")
                for suffix in ("/v1/traces", "/v1/metrics"):
                    if base.endswith(suffix):
                        base = base[: -len(suffix)]
                _post_otlp_json(f"{base}/v1/traces", _build_otlp_traces_payload(self.spans))
                if self.metrics:
                    _post_otlp_json(f"{base}/v1/metrics", _build_otlp_metrics_payload(self.metrics))
                self.last_export_ok = True
                return f"VERIFIED: Exported {len(self.spans)} spans and {len(self.metrics)} metrics to {self.endpoint}"

            if not self._sdk_available or not hasattr(self, "_tracer"):
                return "ERROR: SDK not available for non-HTTP OTLP export"

            for s in self.spans:
                sdk_span = self._tracer.start_span(s.name, start_time=int(s.start_time * 1_000_000_000), attributes=s.attributes)
                for ev in s.events:
                    sdk_span.add_event(ev.name, attributes=ev.attributes, timestamp=int(ev.start_time * 1_000_000_000))
                sdk_span.end(end_time=int((s.end_time if s.end_time is not None else s.start_time) * 1_000_000_000))
            for m in self.metrics:
                if m.metric_type == "counter":
                    self._meter.create_counter(m.name).add(m.value, attributes=m.attributes)
                elif m.metric_type == "histogram":
                    self._meter.create_histogram(m.name).record(m.value, attributes=m.attributes)
                else:
                    self._meter.create_gauge(m.name).set(m.value, attributes=m.attributes)
            flushed_t = self._trace_provider.force_flush()
            flushed_m = self._meter_provider.force_flush()
            self._trace_provider.shutdown()
            self._meter_provider.shutdown()
            if flushed_t is False or flushed_m is False:
                return "ERROR: OTLP SDK flush failed"
            self.last_export_ok = True
            return f"VERIFIED: Exported {len(self.spans)} spans and {len(self.metrics)} metrics to {self.endpoint}"
        except (urllib_error.HTTPError, urllib_error.URLError, OSError, RuntimeError, ValueError) as e:
            self.last_export_ok = False
            return f"ERROR: Export failed: {e}"

    def ingest_all(self):
        """Ingest all available state surfaces."""
        self.ingest_heartbeats()
        self.ingest_tracker_state()
        self.ingest_orchestrator_status()
        self.ingest_event_store()


def main():
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter
    )

    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print span tree instead of exporting (no SDK required)"
    )

    parser.add_argument(
        "--endpoint",
        default=None,
        help="OTLP endpoint (default: env OTEL_EXPORTER_OTLP_ENDPOINT)"
    )

    parser.add_argument(
        "--state-dir",
        default=None,
        help="State directory (default: AESOP_STATE_ROOT or ./state)"
    )

    args = parser.parse_args()

    state_dir = Path(args.state_dir) if args.state_dir else None

    sink = OTelSink(
        state_dir=state_dir,
        endpoint=args.endpoint,
        dry_run=args.dry_run
    )

    # Ingest all available state
    sink.ingest_all()

    # Export
    output = sink.export()
    if not sink.last_export_ok:
        print(output, file=sys.stderr)
        sys.exit(1)
    print(output)
    sys.exit(0)


if __name__ == "__main__":
    main()
