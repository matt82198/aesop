#!/usr/bin/env python3
"""Read-provenance fact guard and lossless CAS return digest."""
import json, re, sys
from pathlib import Path
from urllib.parse import urlsplit
DRIVER_DIR = Path(__file__).resolve().parent
if str(DRIVER_DIR) not in sys.path: sys.path.insert(0, str(DRIVER_DIR))
from turn_ptr_loop import POINTER_STICKY_CTX, execute_ptr_tool, get_cas  # noqa: E402
from turn_stream import _default_connect  # noqa: E402

DEFAULT_QWEN_MODEL, MODEL_UNAVAILABLE_LINE, ALLOWED_PREFIXES = "qwen3-coder:30b", "MODEL_UNAVAILABLE: Qwen digest omitted", ("SUMMARY:", "CHANGES:", "NEXT:")
_HEX_RE = re.compile(r"(?<![0-9A-Za-z_])[0-9a-fA-F]{7,64}(?![0-9A-Za-z_])")
_QTY_RE = re.compile(r"(?<![0-9A-Za-z_])([+-]?)(\d+(?:\.\d+)?)\s?(KB|MB|GB|B|ms|s)?(?![0-9A-Za-z_])", re.IGNORECASE)  # sign, magnitude, unit
_URL_RE, _STATUS_RE, _STATUS_CANON = re.compile(r"https?://\S+"), re.compile(r"\b(PASS|PASSED|FAIL|FAILED|ERROR|OK)\b", re.IGNORECASE), {"PASSED": "PASS", "FAILED": "FAIL"}
_PR_RE, _PATH_RE = re.compile(r"(?:(?:\bPR\s*#?)|(?<!\w)#)(\d+)\b", re.IGNORECASE), re.compile(r"(?<![0-9A-Za-z_:])(?:(?:\.{0,2}/|[A-Za-z]:/|[A-Za-z0-9_.-]+/)[A-Za-z0-9_./-]+|[A-Za-z0-9_.-]+\.(?:py|mjs|js|ts|json|md|yml|yaml|toml|sh|txt|log))(?![0-9A-Za-z_])")

class DigestText(str):
    def __new__(cls, text: str, *, output_ptr: str, model=None, kept_lines=(), dropped_count=0, degraded=False):
        obj = super().__new__(cls, text); obj.output_ptr, obj.model, obj.kept_lines, obj.dropped_count, obj.degraded = output_ptr, model, tuple(kept_lines), dropped_count, degraded; return obj

def _quantities(text: str) -> set:
    """Signed magnitudes with their unit, normalised: "-1", "50ms", "20100"; a leading "+" is dropped."""
    return {("-" if sign == "-" else "") + num + (unit or "").lower() for sign, num, unit in _QTY_RE.findall(text)}
def _empty_corpus() -> dict:
    return {"hex": set(), "paths": set(), "prs": set(), "numbers": set(), "urls": set(), "statuses": set(), "path_statuses": set()}
def _scan_text(text: str, corpus: dict) -> None:
    corpus["urls"].update(u.rstrip(".,:;)]}'\"") for u in _URL_RE.findall(text))  # full URLs are checked as whole tokens, not ignored
    cleaned = _URL_RE.sub(" ", text).replace("\\", "/")
    corpus["statuses"].update(_STATUS_CANON.get(s.upper(), s.upper()) for s in _STATUS_RE.findall(cleaned))
    corpus["hex"].update(h.lower() for h in _HEX_RE.findall(cleaned) if any(ch in "abcdefABCDEF" for ch in h))
    corpus["paths"].update(p.rstrip(".,:;)]}") for p in _PATH_RE.findall(cleaned))
    for ln in cleaned.splitlines():
        ln_paths = {p.rstrip(".,:;)]}") for p in _PATH_RE.findall(ln)}
        ln_statuses = {_STATUS_CANON.get(s.upper(), s.upper()) for s in _STATUS_RE.findall(ln)}
        for p in ln_paths:
            for st in ln_statuses: corpus["path_statuses"].add((p, st))
    for pr in _PR_RE.findall(cleaned): corpus["prs"].add(f"#{pr}"); corpus["numbers"].add(pr)
    corpus["numbers"].update(_quantities(cleaned))

def _walk_facts(val, corpus: dict) -> None:
    if isinstance(val, str): _scan_text(val, corpus)
    elif isinstance(val, int) and not isinstance(val, bool): corpus["numbers"].add(str(val))
    elif isinstance(val, (dict, list, tuple, set)):
        for v in (val.values() if isinstance(val, dict) else val): _walk_facts(v, corpus)
def build_allowed_corpus(input_text, output_envelope, read_slices) -> dict:
    corpus = _empty_corpus()
    if input_text: _scan_text(str(input_text), corpus)
    if isinstance(output_envelope, dict) and "facts_extract" in output_envelope: _walk_facts(output_envelope["facts_extract"], corpus)
    for sl in (read_slices or ()): _scan_text(sl.decode("utf-8", errors="replace") if isinstance(sl, bytes) else (sl.get("text", "") if isinstance(sl, dict) else str(sl)), corpus)
    return corpus
def filter_grounded_lines(lines, corpus: dict) -> tuple:
    kept, dropped = [], 0
    for raw in (lines.splitlines() if isinstance(lines, str) else list(lines or ())):
        if not (line := str(raw).strip()): continue
        if line.startswith("#") or not line.startswith(ALLOWED_PREFIXES): dropped += 1; continue
        found = _empty_corpus(); _scan_text(line.split(":", 1)[1], found)
        if not (found["hex"] <= corpus["hex"]): dropped += 1; continue
        if not (found["paths"] <= corpus["paths"] and found["prs"] <= corpus["prs"] and found["numbers"] <= corpus["numbers"]): dropped += 1; continue
        if not (found["urls"] <= corpus["urls"] and found["statuses"] <= corpus["statuses"]): dropped += 1; continue  # unverified links and status claims that the source does not record
        if found["path_statuses"] and (corpus.get("path_statuses") or len(corpus.get("paths", ())) > 1) and not (found["path_statuses"] <= corpus.get("path_statuses", set())): dropped += 1; continue
        kept.append(line)
    return kept, dropped

class DigestCancelled(Exception):
    """The digest request was cancelled while waiting on Ollama."""

def _http_json(base: str, method: str, path: str, payload=None, timeout_s: float = 3.0, connect=None, cancel=None):
    if cancel is not None and cancel.cancelled: raise DigestCancelled()
    parts = urlsplit(base); conn = (connect or _default_connect)(parts.scheme or "http", parts.hostname or "127.0.0.1", parts.port, timeout_s)
    try:
        conn.connect()
        if cancel is not None and getattr(conn, "sock", None) is not None: cancel.bind(conn.sock)
        if cancel is not None and cancel.cancelled: raise DigestCancelled()
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
        conn.request(method, path, body=body, headers={"content-type": "application/json", "content-length": str(len(body))} if body is not None else {})
        resp = conn.getresponse(); raw = resp.read()
        if cancel is not None and cancel.cancelled: raise DigestCancelled()
        return json.loads(raw.decode("utf-8", errors="replace")) if 200 <= resp.status < 300 else None
    except DigestCancelled: raise
    except Exception:
        if cancel is not None and cancel.cancelled: raise DigestCancelled()
        return None
    finally:
        if cancel is not None: cancel.unbind()
        conn.close()

class DigestRefused(Exception):
    """The digest endpoint or model is refused by the turn gate; no digest connection is opened."""
    def __init__(self, reason: str):
        super().__init__(reason); self.reason = reason
def summarize_return_lossless(output_ptr, cas, *, ollama_url="http://127.0.0.1:11434", model=None, direct=False, connect=None, gate=None, cancel=None) -> DigestText:
    if cancel is not None and cancel.cancelled: raise DigestCancelled()
    if gate is not None and (reason := gate(model)): raise DigestRefused(reason)  # endpoint and requested model pass the turn gate before any connection
    store = get_cas(cas); env_obj = store.get_envelope(output_ptr); pid, head_block = env_obj["ptr_id"], "\n".join(env_obj.get("head_lines") or ())
    lc = env_obj.get("line_count")
    lc_part = f", {lc} lines" if isinstance(lc, int) and not isinstance(lc, bool) else ""
    header = f"RETURN_PTR: {pid} ({env_obj['byte_len']} B{lc_part})"
    fallback = lambda chosen=None: DigestText("\n".join(p for p in (header, head_block, MODEL_UNAVAILABLE_LINE) if p), output_ptr=pid, model=chosen, degraded=True)
    if direct: return fallback(model)
    base, chosen = re.sub(r"/v1$", "", str(ollama_url or "http://127.0.0.1:11434").rstrip("/")), model
    if not chosen:
        if not isinstance((ps := _http_json(base, "GET", "/api/ps", connect=connect, cancel=cancel)), dict): return fallback(None)
        chosen = next((str(m.get("name") or m.get("model") or "") for m in (ps.get("models") or ()) if isinstance(m, dict) and "qwen" in str(m.get("name") or m.get("model") or "").lower()), DEFAULT_QWEN_MODEL)
    if gate is not None and (reason := gate(chosen)): raise DigestRefused(reason)  # a model discovered on /api/ps is gated too
    sliced = execute_ptr_tool({"name": "ptr_slice", "arguments": {"ptr_id": pid, "start": 0, "end": 4096}}, store, [])
    reply = _http_json(base, "POST", "/api/chat", {"model": chosen, "stream": False, "options": {"num_ctx": POINTER_STICKY_CTX}, "messages": [{"role": "system", "content": "Summarize strictly using SUMMARY:, CHANGES:, NEXT: lines only. No # headings or unattested facts."}, {"role": "user", "content": sliced["text"]}]}, timeout_s=15.0, connect=connect, cancel=cancel)
    msg = reply.get("message") if isinstance(reply, dict) else None
    content = msg.get("content") if isinstance(msg, dict) else None
    if not isinstance(content, str) or not content.strip(): return fallback(chosen)
    kept, dropped = filter_grounded_lines(content, build_allowed_corpus("", env_obj, [sliced["text"]]))
    return DigestText("\n".join(p for p in (header, head_block, "\n".join(kept)) if p), output_ptr=pid, model=chosen, kept_lines=kept, dropped_count=dropped, degraded=False)
