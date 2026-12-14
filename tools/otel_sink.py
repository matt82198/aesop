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
import os
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import List, Dict, Any, Optional
import collections, http.client, io, json, re, secrets, socket, threading, types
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
        self.flushed = self.shut_down = False

    def export_spans(self, spans: List[SpanContext]):
        """Collect spans for inspection."""
        self.spans.extend(spans)

    def export_metrics(self, metrics: List[Metric]):
        """Collect metrics for inspection."""
        self.metrics.extend(metrics)

    def force_flush(self) -> bool: self.flushed = True; return True

    def shutdown(self):
        self.shut_down = True


def _unix_ns_int(ts: Optional[float]) -> int: return int(round((ts if ts is not None else time.time()) * 1_000_000_000))
def _unix_ns(ts: Optional[float]) -> str: return str(_unix_ns_int(ts))
def _otlp_value(val: Any) -> Dict[str, Any]:
    return {"boolValue": val} if isinstance(val, bool) else ({"intValue": str(val)} if isinstance(val, int) else ({"doubleValue": val} if isinstance(val, float) else {"stringValue": str(val)}))
def _otlp_attrs(attrs: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]: return [{"key": str(k), "value": _otlp_value(v)} for k, v in (attrs or {}).items()]
def _order_spans_parents_first(spans: List[SpanContext]) -> List[SpanContext]:
    by_id, depth = {id(s): s for s in spans}, {}
    def _d(sid: int, seen=()):
        if sid not in depth: p = by_id[sid].parent_span; depth[sid] = 1 + _d(id(p), (*seen, sid)) if (p is not None and id(p) in by_id and id(p) not in seen) else 0
        return depth[sid]
    return sorted(spans, key=lambda s: _d(id(s)))
def _build_otlp_traces_payload(spans: List[SpanContext]) -> Dict[str, Any]:
    id_map, trace_map = {id(s): secrets.token_hex(8) for s in spans}, {}
    def _tid(sp: SpanContext, seen=()) -> str:
        if id(sp) not in trace_map: p = sp.parent_span; trace_map[id(sp)] = _tid(p, (*seen, id(sp))) if (p is not None and id(p) in id_map and id(p) not in seen) else secrets.token_hex(16)
        return trace_map[id(sp)]
    otlp_spans = [{"traceId": _tid(s), "spanId": id_map[id(s)], "name": s.name, "kind": 1, "startTimeUnixNano": _unix_ns(s.start_time), "endTimeUnixNano": _unix_ns(s.end_time if s.end_time is not None else s.start_time), "attributes": _otlp_attrs(s.attributes), "events": [{"name": ev.name, "timeUnixNano": _unix_ns(ev.start_time), "attributes": _otlp_attrs(ev.attributes)} for ev in s.events], **({"parentSpanId": id_map[id(s.parent_span)]} if s.parent_span is not None and id(s.parent_span) in id_map else {})} for s in spans]
    return {"resourceSpans": [{"resource": {"attributes": _otlp_attrs({"service.name": "aesop"})}, "scopeSpans": [{"scope": {"name": "aesop.otel_sink"}, "spans": otlp_spans}]}]}
def _build_otlp_metrics_payload(metrics: List[Metric]) -> Dict[str, Any]:
    otlp_metrics = [{"name": m.name, **({"sum": {"dataPoints": [{"timeUnixNano": _unix_ns(m.timestamp), "asDouble": float(m.value), "attributes": _otlp_attrs(m.attributes)}], "aggregationTemporality": 2, "isMonotonic": True}} if m.metric_type == "counter" else ({"histogram": {"dataPoints": [{"timeUnixNano": _unix_ns(m.timestamp), "count": "1", "sum": float(m.value), "bucketCounts": ["1"], "explicitBounds": [], "attributes": _otlp_attrs(m.attributes)}], "aggregationTemporality": 2}} if m.metric_type == "histogram" else {"gauge": {"dataPoints": [{"timeUnixNano": _unix_ns(m.timestamp), "asDouble": float(m.value), "attributes": _otlp_attrs(m.attributes)}]}}))} for m in metrics]
    return {"resourceMetrics": [{"resource": {"attributes": _otlp_attrs({"service.name": "aesop"})}, "scopeMetrics": [{"scope": {"name": "aesop.otel_sink"}, "metrics": otlp_metrics}]}]}
def _sdk_resource() -> Any:
    try: from opentelemetry.sdk.resources import Resource; return Resource.create({"service.name": "aesop"})
    except ImportError: return types.SimpleNamespace(attributes={"service.name": "aesop"})
def _build_sdk_metrics_data(metrics: List[Metric]) -> Any:
    res, sdk_ms = _sdk_resource(), []
    try:
        from opentelemetry.sdk.metrics.export import AggregationTemporality as AT, Gauge, Histogram, HistogramDataPoint, Metric as SdkMetric, MetricsData, NumberDataPoint, ResourceMetrics, ScopeMetrics, Sum
        from opentelemetry.sdk.util.instrumentation import InstrumentationScope; scope, cum = InstrumentationScope("aesop.otel_sink"), AT.CUMULATIVE
    except ImportError:
        MetricsData = ResourceMetrics = ScopeMetrics = SdkMetric = Sum = Gauge = Histogram = NumberDataPoint = HistogramDataPoint = types.SimpleNamespace; scope, cum = types.SimpleNamespace(name="aesop.otel_sink"), 2
    for m in metrics:
        ts_ns, attrs, val = _unix_ns_int(m.timestamp), dict(m.attributes or {}), float(m.value)
        if m.metric_type == "counter": data = Sum(data_points=[NumberDataPoint(attributes=attrs, start_time_unix_nano=ts_ns, time_unix_nano=ts_ns, value=m.value)], aggregation_temporality=cum, is_monotonic=True)
        elif m.metric_type == "histogram": data = Histogram(data_points=[HistogramDataPoint(attributes=attrs, start_time_unix_nano=ts_ns, time_unix_nano=ts_ns, count=1, bucket_counts=[1], explicit_bounds=[], sum=val, min=val, max=val)], aggregation_temporality=cum)
        else: data = Gauge(data_points=[NumberDataPoint(attributes=attrs, start_time_unix_nano=ts_ns, time_unix_nano=ts_ns, value=m.value)])
        sdk_ms.append(SdkMetric(name=m.name, description="", unit="", data=data))
    return MetricsData(resource_metrics=[ResourceMetrics(resource=res, scope_metrics=[ScopeMetrics(scope=scope, metrics=sdk_ms, schema_url="")], schema_url="")])
def _export_failed(result: Any) -> bool: return result is False or getattr(result, "name", None) == "FAILURE"
def _check_grpc_partial_success(resp: Any, label: str) -> Optional[str]:
    if resp is None:
        return None
    if isinstance(resp, dict):
        if "partialSuccess" in resp and "partial_success" in resp:
            return f"{label}: duplicate partial_success keys in OTLP gRPC response"
        ps = resp.get("partialSuccess") if "partialSuccess" in resp else resp.get("partial_success")
    elif hasattr(resp, "partial_success"):
        ps = getattr(resp, "partial_success", None)
    elif hasattr(resp, "partialSuccess"):
        ps = getattr(resp, "partialSuccess", None)
    else:
        return None
    if ps is None:
        return None
    if isinstance(ps, (bool, int, float, str, bytes, list, tuple)):
        return f"{label}: invalid OTLP gRPC partial_success={ps!r}"
    counts: List[int] = []
    for key in ("rejected_spans", "rejectedSpans", "rejected_data_points", "rejectedDataPoints"):
        val = ps.get(key) if isinstance(ps, dict) else getattr(ps, key, None)
        if val is not None:
            try:
                counts.append(_nonneg_count(val, key))
            except Exception as exc:
                return f"{label}: {exc}"
    err_msgs: List[str] = []
    for key in ("error_message", "errorMessage"):
        em = ps.get(key) if isinstance(ps, dict) else getattr(ps, key, None)
        if em is not None:
            if not isinstance(em, str):
                return f"{label}: invalid OTLP gRPC partial_success.{key}={em!r}"
            if em.strip():
                err_msgs.append(em.strip())
    total_rejected = sum(counts)
    if total_rejected > 0 or err_msgs:
        detail = "; ".join(err_msgs) if err_msgs else "rejected"
        return f"{label}: OTLP gRPC partial_success rejected={total_rejected} ({detail})"
    return None
class _ObservedGrpcClient:
    def __init__(self, inner: Any, responses: List[Any]):
        self._inner = inner
        self._responses = responses
    def Export(self, *args: Any, **kwargs: Any) -> Any:
        resp = self._inner.Export(*args, **kwargs)
        self._responses.append(resp)
        return resp
    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)
def _metric_series_key(name: str, attrs: Optional[Dict[str, Any]]) -> tuple: return (name, tuple(sorted((str(k), str(v)) for k, v in (attrs or {}).items())))
def _batch_items(batch: Any, label: str) -> int:
    if label == "metrics" and hasattr(batch, "resource_metrics"): return sum(len(getattr(sm, "metrics", None) or ()) for rm in (batch.resource_metrics or ()) for sm in (getattr(rm, "scope_metrics", None) or ()))
    return len(batch) if hasattr(batch, "__len__") else int(batch is not None)
class _ObservedExporter:
    def __init__(self, inner: Any, failures: List[str], counts: Dict[str, int], label: str, calls: Optional[Dict[str, int]] = None, series: Optional[Dict[tuple, int]] = None, lock: Optional[Any] = None):
        self._inner, self._failures, self._counts, self._label, self._calls, self._series = inner, failures, counts, label, ({} if calls is None else calls), series
        self._lock, self._call_lock = (threading.Lock() if lock is None else lock), threading.Lock()
        self._rpc_responses: List[Any] = []
        self._is_grpc = getattr(type(inner), "__module__", "").startswith("opentelemetry.exporter.otlp.proto.grpc")
        self._uninspectable_grpc = False
        if not self._wrap_grpc_client() and self._is_grpc:
            self._uninspectable_grpc = True
        elif self._is_grpc:
            self._track_grpc_client_replacement()
    def _wrap_grpc_client(self) -> bool:
        client = getattr(self._inner, "_client", None)
        if client is None or not callable(getattr(client, "Export", None)):
            return False
        if isinstance(client, _ObservedGrpcClient):
            self._rpc_responses = client._responses
            return True
        try:
            self._inner._client = _ObservedGrpcClient(client, self._rpc_responses)
        except Exception:
            return False
        return isinstance(getattr(self._inner, "_client", None), _ObservedGrpcClient)
    def _track_grpc_client_replacement(self) -> None:
        inner = self._inner
        cls = type(inner)
        if getattr(cls, "_aesop_grpc_client_tracked", False):
            return
        responses = self._rpc_responses
        try:
            class _TrackedGrpcExporter(cls):
                __slots__ = ()
                _aesop_grpc_client_tracked = True
                def __setattr__(self, name: str, value: Any) -> None:
                    if (
                        name == "_client"
                        and value is not None
                        and not isinstance(value, _ObservedGrpcClient)
                        and callable(getattr(value, "Export", None))
                    ):
                        value = _ObservedGrpcClient(value, responses)
                    super().__setattr__(name, value)
            _TrackedGrpcExporter.__name__ = cls.__name__
            _TrackedGrpcExporter.__qualname__ = cls.__qualname__
            _TrackedGrpcExporter.__module__ = cls.__module__
            inner.__class__ = _TrackedGrpcExporter
        except Exception:
            pass
    def export(self, batch: Any, *args: Any, **kwargs: Any) -> Any:
        with self._call_lock:
            if self._is_grpc:
                if self._wrap_grpc_client():
                    self._uninspectable_grpc = False
                    self._track_grpc_client_replacement()
                else:
                    self._uninspectable_grpc = True
            self._rpc_responses.clear()
            try: res = self._inner.export(batch, *args, **kwargs)
            except Exception as exc:
                with self._lock: self._failures.append(f"{self._label}: {exc}")
                raise
            ps_errs: List[str] = []
            if self._uninspectable_grpc:
                ps_errs.append(f"{self._label}: OTLP gRPC exporter lacks inspectable _client.Export")
            elif self._is_grpc and not _export_failed(res) and not any(r is not None for r in self._rpc_responses):
                ps_errs.append(f"{self._label}: OTLP gRPC export completed without observed collector response")
            for candidate in (
                *self._rpc_responses,
                res,
                getattr(self._inner, "_last_response", None),
                getattr(self._inner, "last_response", None),
            ):
                err = _check_grpc_partial_success(candidate, self._label)
                if err is not None:
                    ps_errs.append(err)
            with self._lock:
                if _export_failed(res): self._failures.append(f"{self._label}: {res}")
                elif ps_errs: self._failures.extend(ps_errs)
                else:
                    self._calls[self._label] = self._calls.get(self._label, 0) + 1; self._counts[self._label] = self._counts.get(self._label, 0) + _batch_items(batch, self._label)
                    if self._label == "spans": self._counts["events"] = self._counts.get("events", 0) + sum(len(ev) if (ev := getattr(x, "events", None)) is not None else 0 for x in (batch or ())); self._counts["dropped"] = self._counts.get("dropped", 0) + sum(max(int(getattr(x, "dropped_events", 0) or 0), int(getattr(getattr(x, "_events", None), "dropped", 0) or 0)) + max(int(getattr(x, "dropped_attributes", 0) or 0), int(getattr(getattr(x, "_attributes", None), "dropped", 0) or 0)) + sum(max(int(getattr(e, "dropped_attributes", 0) or 0), int(getattr(getattr(e, "_attributes", None), "dropped", 0) or 0), int(getattr(getattr(e, "attributes", None), "dropped", 0) or 0)) for e in (getattr(x, "events", None) or ())) for x in (batch or ()))
                    if self._label == "metrics" and self._series is not None:
                        for sm_m, dp in ((m, dp) for rm in (getattr(batch, "resource_metrics", None) or ()) for sm in (getattr(rm, "scope_metrics", None) or ()) for m in (getattr(sm, "metrics", None) or ()) for dp in (getattr(getattr(m, "data", None), "data_points", None) or ())): k = _metric_series_key(sm_m.name, getattr(dp, "attributes", None)); self._series[k] = self._series.get(k, 0) + int(getattr(dp, "count", 1) or 1)
            return res
    def force_flush(self, *args: Any, **kwargs: Any) -> Any:
        # A provider can report success even if its reader discarded a failed flush.
        try:
            result = self._inner.force_flush(*args, **kwargs)
        except Exception as exc:
            with self._lock:
                self._failures.append(f"{self._label}: force_flush failed: {exc}")
            raise
        if _export_failed(result):
            with self._lock:
                self._failures.append(f"{self._label}: force_flush failed: {result}")
        return result

    def __getattr__(self, name: str) -> Any: return getattr(self._inner, name)
class _PostRedirectHandler(urllib_request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        src_s, dst_s = urllib_parse.urlparse(req.full_url).scheme.lower(), urllib_parse.urlparse(newurl).scheme.lower()
        if code not in (307, 308) or req.get_method() != "POST" or dst_s not in ("http", "https") or (src_s == "https" and dst_s != "https"): raise urllib_error.HTTPError(req.full_url, code, f"OTLP POST redirect {code} refused", headers, fp)
        return urllib_request.Request(newurl, data=req.data, headers={k: v for k, v in req.headers.items() if k.lower() not in ("host", "content-length", "authorization", "cookie")}, origin_req_host=req.origin_req_host, unverifiable=True, method="POST")
    def http_error_302(self, req, fp, code, msg, headers):
        if not (loc := headers.get("location") if headers else None): raise urllib_error.HTTPError(req.full_url, code, msg, headers, fp)
        if (hops := getattr(req, "_otlp_hops", 0) + 1) <= 5: new_req = self.redirect_request(req, fp, code, msg, headers, (newurl := urllib_parse.urljoin(req.full_url, loc)))
        try: fp.close()
        except Exception: pass
        if hops > 5: raise urllib_error.HTTPError(req.full_url, code, "OTLP redirect loop", headers, None)
        if (rem := (dl - time.monotonic()) if (dl := getattr(req, "_otlp_deadline", None)) is not None else (t if isinstance(t := getattr(req, "timeout", 10.0), (int, float)) else 10.0)) <= 0: raise TimeoutError(f"OTLP redirect timeout for {newurl}")
        new_req._otlp_hops, new_req._otlp_deadline = hops, dl; return self.parent.open(new_req, timeout=rem)
    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302
class _DeadlineSock:
    def __init__(self, sock: Any, dl: float): self._s, self._dl, self._refs, self._closed = sock, dl, 0, False
    def _arm(self) -> float:
        if (r := self._dl - time.monotonic()) <= 0: raise TimeoutError("OTLP deadline exceeded")
        self._s.settimeout(r); return r
    def recv(self, *a: Any, **k: Any): self._arm(); return self._s.recv(*a, **k)
    def recv_into(self, *a: Any, **k: Any): self._arm(); return self._s.recv_into(*a, **k)
    def sendall(self, data: Any, *a: Any):
        mv = memoryview(data).cast("B")
        while mv:
            if not (n := (self._arm(), self._s.send(mv, *a))[1]): raise ConnectionError("OTLP socket closed")
            mv = mv[n:]
    def settimeout(self, t: Optional[float]): self._s.settimeout(self._arm() if t is None else min(t, self._arm()))
    def makefile(self, mode: str = "r", buffering: Optional[int] = None, **kw: Any):
        if mode != "rb": return self._s.makefile(mode, buffering, **kw)
        self._refs += 1; raw = socket.SocketIO(self, "rb"); return raw if buffering == 0 else io.BufferedReader(raw)
    def _decref_socketios(self): self._refs = max(0, self._refs - 1); (self._closed and self._refs == 0 and self._s.close())
    def close(self): self._closed = True; (self._refs == 0 and self._s.close())
    def __getattr__(self, name: str) -> Any: return getattr(self._s, name)
def _resolve_addr(addr: tuple, rem_fn: Any) -> list:
    rem = rem_fn()
    done = threading.Event()
    out: Dict[str, Any] = {}

    def _worker() -> None:
        try:
            out["res"] = socket.getaddrinfo(addr[0], addr[1], 0, socket.SOCK_STREAM)
        except BaseException as exc:
            out["err"] = exc
        finally:
            done.set()

    threading.Thread(target=_worker, daemon=True).start()
    if not done.wait(timeout=rem):
        raise TimeoutError("OTLP deadline exceeded")
    rem_fn()
    if "err" in out:
        raise out["err"]
    return out["res"]


def _mk_otlp_conn(cls: Any, host: str, dl: Optional[float], **kw: Any) -> Any:
    c = cls(host, **kw); orig, ctx, _rem = c.connect, getattr(c, "_context", None), (lambda: r if (r := dl - time.monotonic()) > 0 else (_ for _ in ()).throw(TimeoutError("OTLP deadline exceeded")))
    def _dial(addr, _t=None, src=None, err=None):
        for item in [*_resolve_addr(addr, _rem), None]:
            try: r = s = None; r = _rem(); af, st, pr, _, sa = item if item else (_ for _ in ()).throw(err or OSError("getaddrinfo returns an empty list")); s = socket.socket(af, st, pr); s.settimeout(r); (src and s.bind(src)); s.connect(sa); return _DeadlineSock(s, dl)
            except OSError as e: err = e; (s and s.close()); ((r is None or item is None) and (_ for _ in ()).throw(e))
    def _c():
        try: c.timeout = _rem(); orig(); _rem(); c.sock = c.sock if isinstance(c.sock, _DeadlineSock) else _DeadlineSock(c.sock, dl)
        except BaseException: c.close(); raise
    return c if dl is None else (setattr(c, "_create_connection", _dial), setattr(c, "connect", _c), ctx is not None and setattr(c, "_context", types.SimpleNamespace(wrap_socket=lambda s, *a, **k: (raw := s._s if isinstance(s, _DeadlineSock) else s, raw.settimeout(_rem()), ws := ctx.wrap_socket(raw, *a, **k), _DeadlineSock(ws, dl) if dl - time.monotonic() > 0 else (ws.close(), _rem())[1])[3])), c)[3]
class _OTLPHandler(urllib_request.HTTPSHandler, urllib_request.HTTPHandler):
    def http_open(self, req): return self.do_open(lambda h, **kw: _mk_otlp_conn(http.client.HTTPConnection, h, getattr(req, "_otlp_deadline", None), **kw), req)
    def https_open(self, req): return self.do_open(lambda h, **kw: _mk_otlp_conn(http.client.HTTPSConnection, h, getattr(req, "_otlp_deadline", None), context=self._context, **kw), req)
_OTLP_OPENER = urllib_request.build_opener(_OTLPHandler(), _PostRedirectHandler())
_PS_PAIRS = (("rejectedSpans", "rejected_spans"), ("rejectedDataPoints", "rejected_data_points"), ("errorMessage", "error_message"))
_PS_KEYS, _MAX_OTLP_RESP = {k for pair in _PS_PAIRS for k in pair}, 65536
def _no_dup_pairs(pairs: List[tuple]) -> Dict[str, Any]:
    if len(out := dict(pairs)) != len(pairs): raise RuntimeError("Duplicate JSON key in OTLP response")
    return out
def _otlp_signal_url(endpoint: str, suffix: str) -> str:
    u = urllib_parse.urlsplit(endpoint); p = u.path.rstrip("/"); p = next((p[:-len(s)] for s in ("/v1/traces", "/v1/metrics") if p.endswith(s)), p)
    return urllib_parse.urlunsplit((u.scheme, u.netloc, f"{p}{suffix}", u.query, u.fragment))
def _nonneg_count(val: Any, key: str) -> int:
    if val is None or (isinstance(val, int) and not isinstance(val, bool) and val >= 0) or (isinstance(val, str) and val.isascii() and val.isdigit()): return 0 if val is None else int(val)
    raise RuntimeError(f"Invalid OTLP partialSuccess.{key}: {val!r}")
def _read_bounded(resp: Any, deadline: float, url: str) -> bytes:
    hdrs, cl, chunks, total, rd = getattr(resp, "headers", None), None, [], 0, (getattr(resp, "read1", None) or resp.read)
    if hdrs is not None and not getattr(resp, "chunked", False) and (raw_cls := (hdrs.get_all("Content-Length") if hasattr(hdrs, "get_all") else ([v] if (v := hdrs.get("Content-Length")) is not None else []))):
        vals = [int(s.strip()) for s in raw_cls if isinstance(s, str) and s.strip().isascii() and s.strip().isdigit()]
        if len(vals) != len(raw_cls) or len(set(vals)) != 1 or (cl := vals[0]) > _MAX_OTLP_RESP: raise RuntimeError(f"Invalid or oversized Content-Length for {url}")
    while not (callable(getattr(resp, "isclosed", None)) and resp.isclosed()):
        if (rem := deadline - time.monotonic()) <= 0: raise TimeoutError(f"OTLP response timeout for {url}")
        if (sock := getattr(getattr(getattr(resp, "fp", None), "raw", None), "_sock", None)) is not None and hasattr(sock, "settimeout"):
            if hasattr(sock, "fileno") and sock.fileno() < 0: break
            sock.settimeout(rem)
        if not (chunk := rd(min(8192, _MAX_OTLP_RESP + 1 - total))): break
        if (total := total + len(chunk)) > _MAX_OTLP_RESP: raise RuntimeError(f"OTLP response exceeded {_MAX_OTLP_RESP} bytes for {url}")
        chunks.append(chunk)
    if (isinstance(rem_l := getattr(resp, "length", None), int) and rem_l > 0) or (cl is not None and total != cl): raise RuntimeError(f"Truncated OTLP response ({total} bytes) for {url}")
    return b"".join(chunks)


_CT_TOKEN = r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+"
_CT_MEDIA_TYPE_RE = re.compile(rf"({_CT_TOKEN}/{_CT_TOKEN})")
_CT_PARAM_RE = re.compile(
    rf'[ \t]*;[ \t]*({_CT_TOKEN})=(?:({_CT_TOKEN})|"((?:[^"\\\r\n]|\\[\t !-~])*)")'
)
_CT_UNESCAPE_RE = re.compile(r"\\(.)")


def _check_otlp_content_type(resp: Any, url: str) -> None:
    hdrs = getattr(resp, "headers", None)
    if hdrs is None:
        raise RuntimeError(f"Unexpected OTLP Content-Type None for {url}")
    if hasattr(hdrs, "get_all"):
        raw_cts = hdrs.get_all("Content-Type") or []
    elif isinstance(hdrs, dict):
        raw_cts = [
            v for k, v in hdrs.items()
            if isinstance(k, str) and k.lower() == "content-type"
        ]
    else:
        v = hdrs.get("Content-Type")
        raw_cts = [] if v is None else [v]

    if len(raw_cts) != 1 or not isinstance(raw_cts[0], str):
        raise RuntimeError(f"Unexpected OTLP Content-Type {raw_cts!r} for {url}")
    raw_ct = raw_cts[0]
    if "\r" in raw_ct or "\n" in raw_ct:
        raise RuntimeError(f"Unexpected OTLP Content-Type {raw_cts!r} for {url}")

    val = raw_ct.strip(" \t")
    media_match = _CT_MEDIA_TYPE_RE.match(val)
    if media_match is None or media_match.group(1).lower() != "application/json":
        raise RuntimeError(f"Unexpected OTLP Content-Type {raw_cts!r} for {url}")

    pos = media_match.end()
    seen_params = set()
    while pos < len(val):
        param_match = _CT_PARAM_RE.match(val, pos)
        if param_match is None:
            raise RuntimeError(f"Unexpected OTLP Content-Type {raw_cts!r} for {url}")
        param_name = param_match.group(1).lower()
        if param_name in seen_params:
            raise RuntimeError(f"Unexpected OTLP Content-Type {raw_cts!r} for {url}")
        seen_params.add(param_name)

        token_val = param_match.group(2)
        if token_val is not None:
            param_val = token_val
        else:
            param_val = _CT_UNESCAPE_RE.sub(r"\1", param_match.group(3))

        if param_name == "charset" and param_val.lower() != "utf-8":
            raise RuntimeError(f"Unexpected OTLP Content-Type {raw_cts!r} for {url}")
        pos = param_match.end()


def _post_otlp_json(url: str, payload: Dict[str, Any], timeout: float = 10.0) -> None:
    req = urllib_request.Request(url, data=json.dumps(payload).encode("utf-8"), headers={"Content-Type": "application/json"}, method="POST"); req._otlp_deadline = (deadline := time.monotonic() + timeout)
    with _OTLP_OPENER.open(req, timeout=max(0.001, deadline - time.monotonic())) as resp:
        if (status := getattr(resp, "status", 200)) != 200: raise RuntimeError(f"OTLP collector returned HTTP {status} for {url}")
        _check_otlp_content_type(resp, url)
        if not (raw := _read_bounded(resp, deadline, url)) or not raw.strip(): raise RuntimeError(f"OTLP collector returned empty response body for {url}")
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_no_dup_pairs)
        if not isinstance(data, dict) or (set(data) - {"partialSuccess", "partial_success"}) or ("partialSuccess" in data and "partial_success" in data): raise RuntimeError(f"Unexpected OTLP response {data!r} for {url}")
        if (ps := data.get("partialSuccess") if "partialSuccess" in data else data.get("partial_success")) is not None:
            if not isinstance(ps, dict) or (set(ps) - _PS_KEYS) or any(a in ps and b in ps for a, b in _PS_PAIRS): raise RuntimeError(f"Invalid OTLP partialSuccess {ps!r} for {url}")
            counts, em = [_nonneg_count(ps.get(k), k) for k in ("rejectedSpans", "rejected_spans", "rejectedDataPoints", "rejected_data_points")], (ps.get("errorMessage") if "errorMessage" in ps else ps.get("error_message"))
            if (em is not None and not isinstance(em, str)) or any(c > 0 for c in counts) or (em or "").strip(): raise RuntimeError(f"OTLP collector partialSuccess rejected={sum(counts)} ({(em if isinstance(em, str) else repr(em)) or 'rejected'}) for {url}")


class OTelSink:
    """Main OpenTelemetry sink: ingests state surfaces, emits spans/metrics."""

    def __init__(
        self,
        state_dir: Optional[Path] = None,
        endpoint: Optional[str] = None,
        dry_run: bool = False,
        exporter: Optional[Any] = None,
        protocol: Optional[str] = None,
    ):
        """Initialize OTel sink.

        Args:
            state_dir: State directory (default: from common.get_state_dir())
            endpoint: OTLP endpoint (default: env OTEL_EXPORTER_OTLP_ENDPOINT)
            dry_run: If True, print preview span tree instead of exporting
            exporter: Optional exporter implementing export_spans/export_metrics/force_flush/shutdown
            protocol: 'grpc' or 'http/json'. Defaults to OTEL_EXPORTER_OTLP_PROTOCOL, then 'grpc'.
        """
        self.state_dir = Path(state_dir) if state_dir else get_state_dir()
        self.state_dir.mkdir(parents=True, exist_ok=True)

        # Initialize read API facade for state surfaces
        self.api = ReadAPI(self.state_dir)

        # Get endpoint and protocol from parameters or env vars
        self.endpoint = endpoint or os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT")
        if protocol is None:
            protocol = os.environ.get("OTEL_EXPORTER_OTLP_PROTOCOL", "grpc")
        self.protocol = protocol.strip().lower()

        self.dry_run = dry_run
        self._exporter, self.last_export_ok = exporter, False
        self.spans: List[SpanContext] = []
        self.metrics: List[Metric] = []
        self._sdk_available = False
        self._sdk_export_failures: List[str] = []; self._sdk_export_counts: Dict[str, int] = {}; self._sdk_export_calls: Dict[str, int] = {}; self._sdk_metric_series: Dict[tuple, int] = {}; self._sdk_export_lock = threading.Lock(); self._span_exporter: Optional[Any] = None; self._metric_exporter: Optional[Any] = None; self._sdk_shut_down = True

        # An injected exporter handles delivery even when an endpoint is configured.
        if self._exporter is None:
            self._check_sdk_availability()

    def _is_http_endpoint(self) -> bool:
        p = urllib_parse.urlparse(self.endpoint) if self.endpoint else None; return bool(p and p.scheme in ("http", "https") and p.netloc)

    def _resolve_transport(self) -> str:
        if self.protocol == "grpc":
            return "grpc"
        if self.protocol == "http/json":
            if not self._is_http_endpoint():
                raise ValueError(f"OTLP http/json protocol requires an http/https endpoint, got {self.endpoint!r}")
            return "http/json"
        raise ValueError(f"Unsupported OTLP protocol {self.protocol!r}; expected 'grpc' or 'http/json'")

    def _check_sdk_availability(self):
        """Check if opentelemetry-sdk is available."""
        try:
            import opentelemetry.sdk.trace  # noqa: F401 -- import-success check
            self._sdk_available = True
        except (ImportError, ModuleNotFoundError):
            self._sdk_available = False
        try:
            needs_grpc = bool(self.endpoint) and self._resolve_transport() == "grpc"
        except ValueError:
            needs_grpc = False
        if not self._sdk_available and not self.dry_run and needs_grpc:
            print("WARNING: opentelemetry-sdk not installed for gRPC OTLP endpoint. Install opentelemetry-sdk or use an HTTP/JSON OTLP endpoint / --dry-run.", file=sys.stderr)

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

            tp = mp = se = me = mr = None; attached = False
            try:
                res = _sdk_resource(); tp = TracerProvider(resource=res)
                se = _ObservedExporter(OTLPSpanExporter(endpoint=self.endpoint), self._sdk_export_failures, self._sdk_export_counts, "spans", self._sdk_export_calls, lock=self._sdk_export_lock)
                tp.add_span_processor(BatchSpanProcessor(se)); attached = True
                me = _ObservedExporter(OTLPMetricExporter(endpoint=self.endpoint), self._sdk_export_failures, self._sdk_export_counts, "metrics", self._sdk_export_calls, self._sdk_metric_series, lock=self._sdk_export_lock)
                mr = PeriodicExportingMetricReader(me); mp = MeterProvider(resource=res, metric_readers=[mr])
                self._trace_provider, self._span_exporter, self._metric_exporter, self._metrics_reader, self._meter_provider, self._tracer, self._meter, self._sdk_shut_down = tp, se, me, mr, mp, tp.get_tracer(__name__), mp.get_meter(__name__), False
            except BaseException:
                for obj in (mp, tp, None if mp else mr, None if mr else me, None if attached else se):
                    if obj is not None and callable(getattr(obj, "shutdown", None)):
                        try: obj.shutdown()
                        except Exception: pass
                raise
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
        """Export spans/metrics.

        In --dry-run mode, returns a formatted string representation of the span tree.
        In normal mode, exports via OTLP/HTTP, injected exporter, or SDK.

        Returns:
            str: In dry-run mode, span tree as string. In normal mode, status message.
        """
        if self.dry_run:
            self.last_export_ok = True
            return self._export_dry_run()
        if self._exporter is not None or self.endpoint:
            return self._export_otlp()
        self.last_export_ok = False
        return "ERROR: No endpoint configured (PREVIEW requires --dry-run)."

    def _export_dry_run(self) -> str:
        """Export as formatted span tree (no network, no SDK required)."""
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
                shut_fail, missing = False, [m for m in ("export_spans", "export_metrics", "force_flush", "shutdown") if not callable(getattr(self._exporter, m, None))]
                try:
                    if missing: return f"ERROR: Exporter missing required methods: {', '.join(missing)}"
                    if _export_failed(self._exporter.export_spans(list(self.spans))): return "ERROR: Exporter export_spans failed"
                    if _export_failed(self._exporter.export_metrics(list(self.metrics))): return "ERROR: Exporter export_metrics failed"
                    if _export_failed(self._exporter.force_flush()): return "ERROR: Export flush returned False"
                finally:
                    if callable(getattr(self._exporter, "shutdown", None)) and _export_failed(self._exporter.shutdown()): shut_fail = True
                if shut_fail: return "ERROR: Exporter shutdown failed"
                self.last_export_ok = True; return f"VERIFIED: Exported {len(self.spans)} spans and {len(self.metrics)} metrics via exporter"
            if self._resolve_transport() == "http/json":
                if self.spans or not self.metrics: _post_otlp_json(_otlp_signal_url(self.endpoint, "/v1/traces"), _build_otlp_traces_payload(self.spans))
                if self.metrics: _post_otlp_json(_otlp_signal_url(self.endpoint, "/v1/metrics"), _build_otlp_metrics_payload(self.metrics))
                self.last_export_ok = True; return f"VERIFIED: Exported {len(self.spans)} spans and {len(self.metrics)} metrics to {self.endpoint}"
            with self._sdk_export_lock: self._sdk_export_failures.clear(); self._sdk_export_counts.clear(); self._sdk_export_calls.clear(); self._sdk_metric_series.clear()
            if self._sdk_shut_down or not hasattr(self, "_tracer"): self._init_exporter()
            if not self._sdk_available or self._sdk_shut_down or not hasattr(self, "_tracer"): return "ERROR: SDK not available for non-HTTP OTLP export"
            sdk_spans, flushed_t, flushed_m, shut_t, shut_m = {}, None, None, None, None
            try: from opentelemetry.trace import set_span_in_context
            except ImportError: set_span_in_context = None
            try:
                for s in _order_spans_parents_first(self.spans):
                    st_ns = _unix_ns_int(s.start_time); kw: Dict[str, Any] = {"start_time": st_ns, "attributes": s.attributes}
                    if s.parent_span is not None and id(s.parent_span) in sdk_spans and set_span_in_context is not None: kw["context"] = set_span_in_context(sdk_spans[id(s.parent_span)])
                    sdk_span = self._tracer.start_span(s.name, **kw); sdk_spans[id(s)] = sdk_span
                    for ev in s.events: sdk_span.add_event(ev.name, attributes=ev.attributes, timestamp=_unix_ns_int(ev.start_time))
                    sdk_span.end(end_time=_unix_ns_int(s.end_time) if s.end_time is not None else st_ns)
                if self.metrics and getattr(self, "_metric_exporter", None) is not None: self._metric_exporter.export(_build_sdk_metrics_data(self.metrics))
                if not self.spans and not self.metrics and getattr(self, "_span_exporter", None) is not None: self._span_exporter.export(())
                flushed_t, flushed_m = self._trace_provider.force_flush(), self._meter_provider.force_flush()
            finally:
                self._sdk_shut_down = True
                try: shut_t = self._trace_provider.shutdown()
                finally: shut_m = self._meter_provider.shutdown()
            if any(_export_failed(r) for r in (flushed_t, flushed_m, shut_t, shut_m)): return "ERROR: OTLP SDK flush/shutdown failed"
            with self._sdk_export_lock: failures, counts, calls, series = list(self._sdk_export_failures), dict(self._sdk_export_counts), dict(self._sdk_export_calls), dict(self._sdk_metric_series)
            if failures: return f"ERROR: OTLP SDK export failed: {'; '.join(failures)}"
            expected = collections.Counter(_metric_series_key(m.name, m.attributes) for m in self.metrics)
            if (self.spans and counts.get("spans", 0) != len(self.spans)) or counts.get("dropped", 0) > 0 or counts.get("events", 0) < sum(len(s.events) for s in self.spans) or any(series.get(k, 0) < c for k, c in expected.items()) or (not self.spans and not self.metrics and calls.get("spans", 0) <= 0): return "ERROR: OTLP SDK completed without observed signal delivery"
            self.last_export_ok = True; return f"VERIFIED: Exported {len(self.spans)} spans and {len(self.metrics)} metrics to {self.endpoint}"
        except Exception as e:
            self.last_export_ok = False; return f"ERROR: Export failed: {e}"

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
        "--protocol",
        default=None,
        help="OTLP protocol: 'grpc' or 'http/json' (default: env OTEL_EXPORTER_OTLP_PROTOCOL)"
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
        dry_run=args.dry_run,
        protocol=args.protocol
    )

    # Ingest all available state
    sink.ingest_all()

    # Export
    output = sink.export()
    if not sink.last_export_ok: print(output, file=sys.stderr); sys.exit(1)
    print(output)

    sys.exit(0)


if __name__ == "__main__":
    main()
