#!/usr/bin/env python3
"""Read-only 6-surface fleet presence probe and AESOP-PIPE/1 server (Wave 1 Slice P3)."""
import argparse, ctypes, json, os, sqlite3, sys, time, urllib.request
from contextlib import closing
from pathlib import Path
from urllib.parse import urlparse

if str(Path(__file__).resolve().parent) not in sys.path: sys.path.insert(0, str(Path(__file__).resolve().parent))
from cross_llm_bus import CrossLlmBus, read_json, resolve_roots, tail_jsonl  # noqa: E402
from turn_frames import FrameWriter  # noqa: E402

def _pid_alive(pid: int) -> bool:
    if pid <= 0: return False
    if sys.platform == "win32":
        k32, code = ctypes.windll.kernel32, ctypes.c_ulong(); h = k32.OpenProcess(0x1000, False, int(pid))
        ok = bool(h and k32.GetExitCodeProcess(h, ctypes.byref(code)) and code.value == 259)
        if h: k32.CloseHandle(h)
        return ok
    try: os.kill(int(pid), 0); return True
    except OSError as exc: return isinstance(exc, PermissionError)

def _ro_rows(db: Path, sql: str) -> list:
    if not db.is_file(): return []
    try:
        with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
            conn.row_factory = sqlite3.Row; return [dict(r) for r in conn.execute(sql).fetchall()]
    except sqlite3.Error: return []

def collect_workers(env=None, now_ms=None, ollama_get=None) -> list:
    roots, now_ms = resolve_roots(env), (int(time.time() * 1000) if now_ms is None else int(now_ms))
    workers, open_ask, open_agy = [], {}, set()
    for ev in tail_jsonl(roots["activity"], 65536):
        jid, tp = ev.get("job"), ev.get("type")
        if jid and ev.get("kind") == "peer" and ev.get("to") == "agy":
            open_agy.add(jid) if tp == "start" else (open_agy.discard(jid) if tp == "end" else None)
        elif jid and ev.get("kind") != "peer" and tp in ("start", "tool_use", "end"):
            open_ask.pop(jid, None) if tp == "end" else open_ask.__setitem__(jid, "tool_use" if tp == "tool_use" else "streaming")
    qwen_st = "tool_use" if "tool_use" in open_ask.values() else ("streaming" if open_ask else "idle")
    base = roots["ollama"][:-3] if roots["ollama"].endswith("/v1") else roots["ollama"]
    host = (urlparse(base).hostname or "").lower()
    try:
        if host not in ("127.0.0.1", "localhost", "::1") and not host.startswith("127."): raise OSError("non-loopback")
        if ollama_get is not None: ps = ollama_get(f"{base}/api/ps")
        else:
            with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(f"{base}/api/ps", timeout=0.5) as r: ps = json.loads(r.read().decode("utf-8", errors="replace"))
        for m in ((ps or {}).get("models") or [{"name": "local:idle"}]):
            nm = str(m.get("name") or m.get("model") or "local"); tag = nm.split(":", 1)[1].split("-")[0] if ":" in nm else nm.split("/")[-1][:12]
            workers.append({"worker_id": f"qwen:{tag}", "surface": "qwen", "status": qwen_st, "metrics": {"vram_bytes": int(m.get("size_vram") or m.get("size") or 0), "ctx_window": int(m.get("context_length") or m.get("ctx_window") or 0)}})
    except Exception:
        workers.append({"worker_id": "qwen:offline", "surface": "qwen", "status": "offline", "metrics": {"vram_bytes": 0, "ctx_window": 0}})
    turns, items, queued = _ro_rows(roots["codex"] / "thread_history_1.sqlite", "SELECT * FROM thread_turns"), _ro_rows(roots["codex"] / "thread_history_1.sqlite", "SELECT * FROM thread_items"), _ro_rows(roots["codex"] / "queue_1.sqlite", "SELECT * FROM queued_items")
    for th in _ro_rows(roots["codex"] / "state_5.sqlite", "SELECT * FROM threads WHERE archived=0"):
        tid = str(th.get("id") or th.get("thread_id") or "")
        if tid and not any("guardian_review" in str(v) for v in th.values() if v):
            t_t, t_i = [r for r in turns if r.get("thread_id") == tid], [r for r in items if r.get("thread_id") == tid]
            t_q = [r for r in queued if r.get("thread_id") == tid and r.get("status") not in ("done", "completed", "cancelled")]
            lt, li = str((t_t[-1].get("status") or t_t[-1].get("state") or "") if t_t else "").lower(), (t_i[-1] if t_i else {})
            itp, ist = str(li.get("type") or li.get("kind") or "").lower(), str(li.get("status") or li.get("state") or "").lower()
            st = "blocked" if "block" in lt or "approval" in lt or "block" in ist or "approval" in itp else ("tool_use" if any(k in itp for k in ("tool", "command", "exec", "function")) and ist not in ("completed", "done", "failed", "cancelled") else ("streaming" if lt in ("in_progress", "running", "streaming", "active", "pending") or t_q else "idle"))
            workers.append({"worker_id": f"codex-app:{tid[:8]}", "surface": "codex-app", "status": st})
    ldir = roots["claude"] / "state/codex-lanes"
    for d in [p for p in (sorted(ldir.iterdir()) if ldir.is_dir() else []) if p.is_dir()]:
        ex, pt = ((d / "exit-code").read_text(encoding="utf-8").strip() if (d / "exit-code").is_file() else ""), ((d / "pid").read_text(encoding="utf-8").strip() if (d / "pid").is_file() else "")
        ev = {} if (ex or (pt.isdigit() and not _pid_alive(int(pt)))) else (tail_jsonl(d / "events.jsonl", 8192) or [{"type": "turn.started"}])[-1]
        etp, itp = str(ev.get("type") or "turn.completed").lower(), str((ev.get("item") or {}).get("type") or "").lower() if isinstance(ev.get("item"), dict) else ""
        st = "blocked" if "approval" in etp or "block" in etp else ("tool_use" if ("started" in etp and any(k in itp for k in ("tool", "command", "exec"))) or etp == "tool_use" else ("idle" if etp == "turn.completed" else "streaming"))
        workers.append({"worker_id": f"codex-cli:{d.name[-6:]}", "surface": "codex-cli", "status": st})
    peers = read_json(roots["aesop"] / "peers.json") or {}
    pids = ([peers["agy_pid"]] if isinstance(peers.get("agy_pid"), int) else []) + [
        int(t) for gd, pat in ((roots["aesop"] / "state", "agy-*.pid"), (roots["conductor"] / "state/peer-assignments", "*.pid"))
        for pf in (sorted(gd.glob(pat)) if gd.is_dir() else []) for t in [pf.read_text(encoding="utf-8", errors="replace").strip()] if t.isdigit()]
    seen = []
    for p in pids:
        if p not in seen and _pid_alive(p): seen.append(p); workers.append({"worker_id": f"agy:interactive-{len(seen)}", "surface": "agy-interactive", "status": "streaming" if open_agy else "idle", "pid": p})
    rslots = (read_json(roots["aesop"] / "state/agy-lanes/pool-state.json") or {}).get("slots", [])
    slist = [dict(v, slot=int(str(k).split("-")[-1])) for k, v in rslots.items() if isinstance(v, dict)] if isinstance(rslots, dict) else list(rslots)
    for i, sl in enumerate([s for s in slist if isinstance(s, dict)][:3], 1):
        rem, rst = max(0, int(sl.get("launch_at_ms") or 0) - now_ms), str(sl.get("status") or "idle")
        st = "staggered" if (rem > 0 or rst == "staggered") else ("tool_use" if rst == "tool_use" else ("streaming" if rst in ("running", "streaming", "busy") else "idle"))
        workers.append({"worker_id": f"agy-cli:slot-{int(sl.get('slot') or i)}", "surface": "agy-cli", "status": st, "cooldown_remaining_ms": rem})
    def _unacked(sid: str) -> int:
        rows = tail_jsonl(roots["claude"] / "state/handbacks" / str(sid) / "index.jsonl", 65536) if sid else []
        ack = {r.get("id") for r in rows if r.get("acked") or r.get("acked_at") or r.get("status") == "acked"}
        return sum(1 for r in rows if r.get("type") != "ack" and not r.get("acked") and not r.get("acked_at") and r.get("id") not in ack)
    sfiles = sorted((roots["claude"] / "sessions").glob("*.json")) if (roots["claude"] / "sessions").is_dir() else []
    if sfiles:
        sobjs = [(f, read_json(f) or {}) for f in sfiles]; sf, sess = next(((f, s) for f, s in sobjs if isinstance(s.get("pid"), int) and _pid_alive(s["pid"])), sobjs[-1])
        cu, sid = read_json(roots["claude"] / "state/context-usage.json") or {}, str(sess.get("session_id") or sess.get("id") or sf.stem)
        workers.append({"worker_id": "claude:orch", "surface": "claude", "status": "streaming" if (sess.get("busy") or sess.get("status") in ("busy", "streaming", "running")) else "idle", "ctx_pct": cu.get("ctx_pct", cu.get("pct", 0)), "unacked_handbacks": _unacked(sid)})
    lh_dir, proj = roots["claude"] / "state/lane-holdings", roots["claude"] / "projects"
    for hf in sorted(lh_dir.glob("*.json")) if lh_dir.is_dir() else []:
        hd = read_json(hf) or {}
        for it in (hd.get("live") or []):
            aid, sid = (str(it.get("agent_id") or it.get("id") or it) if isinstance(it, dict) else str(it)), str((it.get("session_id") if isinstance(it, dict) else None) or hd.get("session_id") or "")
            logs = sorted(proj.rglob(f"agent-{aid}*.jsonl")) if proj.is_dir() else []
            blk = (tail_jsonl(logs[-1], 8192) or [{}])[-1] if logs else {}
            cnt = (blk.get("message") or {}).get("content") if isinstance(blk.get("message"), dict) else None
            st = "tool_use" if blk.get("type") == "tool_use" or (isinstance(cnt, list) and any(isinstance(c, dict) and c.get("type") == "tool_use" for c in cnt)) else ("idle" if not blk or blk.get("type") in ("result", "done", "idle") or (isinstance(blk.get("message"), dict) and blk["message"].get("stop_reason") == "end_turn") else "streaming")
            workers.append({"worker_id": f"claude:haiku-{aid[:6]}", "surface": "claude", "status": st, "unacked_handbacks": _unacked(sid)})
    return workers

def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Read-only fleet presence probe."); ap.add_argument("--once", action="store_true"); ap.add_argument("--serve", action="store_true")
    if not ap.parse_args(argv).serve: sys.stdout.write(json.dumps({"workers": collect_workers(), "bus": CrossLlmBus().poll()}) + "\n"); return 0
    writer, bus = FrameWriter(sys.stdout.buffer), CrossLlmBus(); writer.control({"type": "hello", "protocol": 1, "engine": "driver.fleet_probe"})
    for raw in iter(sys.stdin.buffer.readline, b""):
        txt = raw.decode("utf-8", errors="replace").strip()
        if not txt: continue
        req = json.loads(txt)
        if req.get("op") == "shutdown": break
        if req.get("op") == "poll": writer.control({"type": "done", "id": req.get("id"), "ok": True, "workers": collect_workers(now_ms=req.get("now_ms")), "bus": bus.poll()})
    writer.end(0); return 0

if __name__ == "__main__": raise SystemExit(main())
