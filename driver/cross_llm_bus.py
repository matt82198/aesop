#!/usr/bin/env python3
"""Read-only incremental Cross-LLM message bus sidecar (Wave 1 Slice P3)."""
import hashlib, json, logging, os, re, sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'templates/transfer-v1'))
from inbox_wire import parse_row

if __package__:
    from .activity_feed import valid_event
else:
    from activity_feed import valid_event

_LOG = logging.getLogger(__name__)
_SECRET_RE = re.compile(r"(?:gh[po]_[A-Za-z0-9_]{4,}|sk-[A-Za-z0-9_-]{4,})")
_PR_RE = re.compile(r"(?<![A-Za-z0-9_./-])([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)?#\d+@[0-9a-fA-F]{7,40})")
_INBOX_RE = re.compile(r"^-\s*\[([^\]]+)\]\s*([^:]+):\s*(.*)$")
_KV_RE = re.compile(r"\b(to|job_id|job|in_reply_to_ptr|in_reply_to|reply_to|session_id|thread_id|pr)=([^\s|]+)")

def resolve_roots(env=None) -> dict:
    e = os.environ if env is None else env; h = Path(e.get("HOME") or e.get("USERPROFILE") or os.path.expanduser("~")); a = Path(e.get("AESOP_HOME") or (h / ".aesop"))
    return {"aesop": a, "claude": Path(e.get("AESOP_CLAUDE_HOME") or (h / ".claude")), "codex": Path(e.get("AESOP_CODEX_HOME") or (h / ".codex")),
            "conductor": Path(e.get("AESOP_CONDUCTOR_HOME") or (h / "conductor3")),  # default ~/conductor3
            "ollama": (e.get("AESOP_OLLAMA_URL") or "http://127.0.0.1:11434").rstrip("/"),
            "activity": Path(e["AESOP_ACTIVITY_FEED"]) if e.get("AESOP_ACTIVITY_FEED") else (a / "state/chat/activity.jsonl")}

def read_json(p: Path):
    try: return json.loads(p.read_text(encoding="utf-8")) if p.is_file() else None
    except (OSError, ValueError): return None

def parse_jsonl(lines) -> list:
    out = []
    for ln in lines:
        try:
            if isinstance(o := json.loads(ln), dict): out.append(o)
        except (ValueError, RecursionError): pass
    return out

def tail_jsonl(p: Path, nbytes: int = 8192) -> list:
    if not p.is_file(): return []
    try:
        off = max(0, p.stat().st_size - nbytes)
        with open(p, "rb") as fh:
            lines, _ = _read_lines(fh, off, nbytes)
    except OSError: return []
    return parse_jsonl(lines)


def _read_lines(fh, offset, length):
    fh.seek(max(0, offset - 1))
    at_boundary = offset == 0 or fh.read(1) == b"\n"
    raw = fh.read(length)
    end = raw.rfind(b"\n") + 1
    frames = raw[:end].split(b"\n")[:-1]
    lines = []
    for frame in frames if at_boundary else frames[1:]:
        try:
            lines.append(frame.removesuffix(b"\r").decode("utf-8"))
        except UnicodeDecodeError:
            continue
    return lines, end

def _ts_ms(v) -> int:
    if isinstance(v, (int, float)) and not isinstance(v, bool): return int(v * 1000) if v < 10_000_000_000 else int(v)
    try: return int(datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp() * 1000) if v else 0
    except ValueError: return 0

def _norm_pr(text: str, r: dict = None):
    r = r or {}
    if r.get("repo") and (r.get("pr") or r.get("pr_number")) and (r.get("sha") or r.get("head_sha")):
        return f"{r['repo']}#{r.get('pr') or r.get('pr_number')}@{str(r.get('sha') or r.get('head_sha'))[:8].lower()}"
    hay = f"{r.get('pr_ref') or r.get('pr') or ''} {text or ''}"
    m = _PR_RE.search(hay) if ("#" in hay and "@" in hay) else None
    return f"{m.group(1).split('@')[0]}@{m.group(1).split('@')[1][:8].lower()}" if m else None

def _is_dual_post(a: dict, b: dict) -> bool:
    if {a["source"], b["source"]} != {"ui-inbox", "activity"}: return False
    if (a.get("job_id") and a["job_id"] == (b.get("job_id") or b.get("_act_job"))) or (b.get("job_id") and b["job_id"] == (a.get("job_id") or a.get("_act_job"))): return True
    return a["sender"] == b["sender"] and bool((a.get("pr_ref") and a["pr_ref"] == b.get("pr_ref")) or (a["ts_ms"] and b["ts_ms"] and abs(a["ts_ms"] - b["ts_ms"]) <= 10_000 and a["body"].strip() == b["body"].strip()))

class CrossLlmBus:
    def __init__(self, env=None):
        self.roots = resolve_roots(env); self.cursor_file = self.roots["aesop"] / "state/bus/tui-cursors.json"
        # Cumulative bytes of a file's middle that _tail could not read because it grew by more than the
        # between-polls window. Visible to callers; every skip is also logged. Never silently dropped.
        self.skipped_bytes = 0

    def _tail(self, path: Path, offsets: dict, max_bytes: int = 32768) -> list:
        if not path.is_file(): return []
        try: size = path.stat().st_size
        except OSError: return []
        key, prev = path.resolve().as_posix(), offsets.get(path.resolve().as_posix())
        if prev == size: return []
        off = max(0, size - max_bytes) if prev is None else (0 if size < prev else max(prev, size - 65536))
        try:
            with open(path, "rb") as fh:
                lines, consumed = _read_lines(fh, off, size - off)
        except OSError: return []
        if prev is not None and size >= prev and off > prev:  # counted only once the window was actually read
            self.skipped_bytes += off - prev
            _LOG.warning("cross_llm_bus: %s grew by %d bytes since the last poll; skipped %d unread bytes in its middle",
                         key, size - prev, off - prev)
        offsets[key] = off + consumed
        return lines

    def poll(self) -> list:
        st = {"offsets": {}, "ptrs": {}, "recent": [], **(read_json(self.cursor_file) or {})}
        offsets, ptrs, recent, raw = st["offsets"], st["ptrs"], list(st["recent"])[-64:], []
        def mk(src, ts, snd, rcp, body, r, sid=None):
            c = _SECRET_RE.sub("[REDACTED]", str(body or "")); c = c[:1021] + "..." if len(c) > 1024 else c
            return {"source": src, "ts_ms": _ts_ms(ts), "sender": str(snd), "recipient": str(rcp), "from_agent": str(snd), "to_agent": str(rcp), "id": r.get("id"), "body": c,
                    "job_id": (r.get("job_id") or r.get("job")) if src == "ui-inbox" else r.get("job_id"), "_act_job": r.get("job") if src == "activity" else None,
                    "in_reply_to_ptr": r.get("in_reply_to_ptr") or r.get("in_reply_to") or r.get("reply_to"), "session_id": r.get("session_id") or sid, "thread_id": r.get("thread_id"), "pr_ref": _norm_pr(c, r)}
        for ln in self._tail(self.roots["conductor"] / "state/ui-inbox.md", offsets):
            row = parse_row(ln)
            if row is None:
                continue
            iso, text = row
            if text.startswith("NOTE: "):
                raw.append(mk("ui-inbox", iso, "remote-inbox", "orch", text[6:], {}))
                continue
            if text != ln.partition("] ")[2] or ":" not in text:
                raw.append(mk("ui-inbox", iso, "dashboard", "orch", text, {}))
                continue
            if m := _INBOX_RE.match(ln.strip()):
                iso, snd, rest = m.groups(); parts = [p.strip() for p in rest.split("|")]; kvs = dict(_KV_RE.findall(parts[0]))
                bv = next((p[5:] for p in parts if p.startswith("body=")), rest if len(parts) == 1 else parts[0])
                raw.append(mk("ui-inbox", iso, snd.strip(), kvs.get("to", "orch"), f"{parts[0]} [{Path(bv).name}]" if bv.endswith(".md") and "inbox-msgs" in bv and parts[0] else bv, kvs))
        raw.extend(mk("activity", r.get("ts"), r.get("from") or "agent", r.get("to") or r.get("model") or "qwen", r.get("prompt"), r) for r in parse_jsonl(self._tail(self.roots["activity"], offsets)) if valid_event(r) and r["type"] == "start")
        hb = self.roots["claude"] / "state/handbacks"
        for idx, f in enumerate(sorted(hb.glob("*/index.jsonl"), key=lambda p: p.stat().st_mtime if p.is_file() else 0, reverse=True) if hb.is_dir() else []):
            if idx >= 12 and (k := f.resolve().as_posix()) not in offsets: offsets[k] = f.stat().st_size if f.is_file() else 0; continue
            raw.extend(mk("handback", r.get("ts") or r.get("timestamp"), (f"haiku:{a[:6]}" if len(a := str(r.get("agent_id") or "")) >= 12 and all(c in "0123456789abcdef" for c in a[1:]) else (a or r.get("from") or "haiku")), r.get("to") or "claude:orch", r.get("body") or r.get("summary") or r.get("message"), r, f.parent.name) for r in parse_jsonl(self._tail(f, offsets)) if r.get("type") not in ("ack", "index-ack") and r.get("kind") not in ("index-ack", "shape-confirmed", "fallback-ack"))
        raw.extend(mk("review", r.get("ts") or r.get("timestamp"), r.get("reviewer") or r.get("from") or "review-pipeline", r.get("to") or "claude:orch", r.get("body") or r.get("summary") or f"{r.get('verdict') or ''} {r.get('repo') or ''}#{r.get('pr') or r.get('pr_number') or ''}".strip("# "), r) for r in parse_jsonl(self._tail(self.roots["claude"] / "state/review-pipeline-outcomes.jsonl", offsets)))
        raw.sort(key=lambda e: e.get("ts_ms") or 0); out = []
        for ev in raw[-120:]:
            if any(_is_dual_post(ev, prev) for prev in recent): continue
            recent = (recent + [{k: ev.get(k) for k in ("source", "ts_ms", "sender", "body", "job_id", "_act_job", "pr_ref")}])[-64:]
            t1, t3 = ev.get("in_reply_to_ptr") or ev.get("job_id") or (ev.get("_act_job") if not ev.get("pr_ref") else None), ev.get("session_id") or ev.get("thread_id")
            sha8 = hashlib.sha256(f"{ev['source']}:{ev['ts_ms']}:{ev['sender']}:{ev['body']}".encode("utf-8")).hexdigest()[:8]
            cid = (ptrs.get(str(t1)) or f"t1:{t1}") if t1 else (f"t2:{ev['pr_ref']}" if ev.get("pr_ref") else (f"t3:{t3}" if t3 else f"evt:{sha8}"))
            for k in (ev.get("id"), ev.get("job_id"), ev.get("_act_job")):
                if k: ptrs[str(k)] = cid
            ev.pop("_act_job", None); out.append({**{k: v for k, v in ev.items() if v is not None}, "correlation_id": cid})
        if len(ptrs) > 512: ptrs = dict(list(ptrs.items())[-512:])
        self.cursor_file.parent.mkdir(parents=True, exist_ok=True); tmp = self.cursor_file.with_name(f"tui-cursors.{os.getpid()}.tmp")
        tmp.write_text(json.dumps({"offsets": offsets, "ptrs": ptrs, "recent": recent[-64:]}), encoding="utf-8"); os.replace(tmp, self.cursor_file)
        return out[-80:]
