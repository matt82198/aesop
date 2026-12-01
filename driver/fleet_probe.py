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

def _live_exe_pids(target_exes: set) -> dict:
    out = {k: [] for k in target_exes}
    if sys.platform == "win32":
        class PE32(ctypes.Structure):
            _fields_ = [("dwSize", ctypes.c_ulong), ("cntUsage", ctypes.c_ulong), ("th32ProcessID", ctypes.c_ulong), ("th32DefaultHeapID", ctypes.c_size_t),
                        ("th32ModuleID", ctypes.c_ulong), ("cntThreads", ctypes.c_ulong), ("th32ParentProcessID", ctypes.c_ulong), ("pcPriClassBase", ctypes.c_long),
                        ("dwFlags", ctypes.c_ulong), ("szExeFile", ctypes.c_wchar * 260)]
        k32 = ctypes.windll.kernel32; snap = k32.CreateToolhelp32Snapshot(2, 0)
        if snap == ctypes.c_void_p(-1).value or snap < 0: return out
        try:
            pe = PE32(); pe.dwSize = ctypes.sizeof(PE32)
            ok = k32.Process32FirstW(snap, ctypes.byref(pe))
            while ok:
                nm = pe.szExeFile.lower()
                if nm in out: out[nm].append(int(pe.th32ProcessID))
                ok = k32.Process32NextW(snap, ctypes.byref(pe))
        finally: k32.CloseHandle(snap)
    return out

def _ro_conn(db: Path):
    if not db.is_file(): return None
    c = sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True); c.row_factory = sqlite3.Row; return c

def _cols(c, tbl: str) -> set: return {r[1] for r in c.execute(f"PRAGMA table_info({tbl})").fetchall()} if c else set()

def _codex_workers(codex_root: Path) -> list:
    out, sdb, hdb, qdb = [], codex_root / "state_5.sqlite", codex_root / "thread_history_1.sqlite", codex_root / "queue_1.sqlite"
    if not sdb.is_file(): return out
    try:
        with closing(_ro_conn(sdb)) as sc:
            tc = _cols(sc, "threads")
            if not tc: return out
            ord_by = "recency_at_ms DESC" if "recency_at_ms" in tc else ("updated_at_ms DESC" if "updated_at_ms" in tc else "rowid DESC")
            threads = [dict(r) for r in sc.execute(f"SELECT * FROM threads WHERE archived=0 ORDER BY {ord_by} LIMIT 24").fetchall()]
        qtids = set()
        if qdb.is_file():
            with closing(_ro_conn(qdb)) as qc:
                if "thread_id" in _cols(qc, "queued_items"):
                    qtids = {str(r["thread_id"]) for r in map(dict, qc.execute("SELECT * FROM queued_items LIMIT 200")) if r.get("status") not in ("done", "completed", "cancelled")}
        hc = _ro_conn(hdb)
        try:
            tcols, icols = _cols(hc, "thread_turns"), (_cols(hc, "thread_items") - {"item_json"})
            isel = ", ".join(sorted(icols)) if icols else "*"
            for th in threads:
                tid = str(th.get("id") or th.get("thread_id") or "")
                if not tid or any("guardian_review" in str(v) for v in th.values() if v): continue
                lt_r = dict(hc.execute("SELECT * FROM thread_turns WHERE thread_id=? ORDER BY rowid DESC LIMIT 1", (tid,)).fetchone() or {}) if "thread_id" in tcols else {}
                li = dict(hc.execute(f"SELECT {isel} FROM thread_items WHERE thread_id=? ORDER BY rowid DESC LIMIT 1", (tid,)).fetchone() or {}) if "thread_id" in icols else {}
                lt, itp = str(lt_r.get("status") or lt_r.get("state") or "").lower(), str(li.get("type") or li.get("kind") or li.get("item_type") or "").lower()
                ist = str(li.get("status") or li.get("state") or ("completed" if "completed_at_ms" in li and li.get("completed_at_ms") is not None else ("running" if "completed_at_ms" in li and li else ""))).lower()
                st = "blocked" if "block" in lt or "approval" in lt or "block" in ist or "approval" in itp else ("tool_use" if any(k in itp for k in ("tool", "command", "exec", "function")) and ist not in ("completed", "done", "failed", "cancelled") else ("streaming" if lt in ("in_progress", "running", "streaming", "active", "pending") or tid in qtids else "idle"))
                out.append({"worker_id": f"codex-app:{tid[:8]}", "surface": "codex-app", "status": st})
                if len(out) >= 6: break
        finally:
            if hc: hc.close()
    except sqlite3.Error: pass
    return out

def _agent_log_status(log_path: Path, age_s: float, held_live: bool) -> str:
    blk = (tail_jsonl(log_path, 8192) or [{}])[-1] if log_path and log_path.is_file() else {}
    cnt = (blk.get("message") or {}).get("content") if isinstance(blk.get("message"), dict) else None
    done = blk.get("type") in ("result", "done", "idle") or (isinstance(blk.get("message"), dict) and blk["message"].get("stop_reason") == "end_turn")
    if not held_live and (done or age_s > 75): return "idle"
    if blk.get("type") == "tool_use" or (isinstance(cnt, list) and any(isinstance(c, dict) and c.get("type") == "tool_use" for c in cnt)): return "tool_use"
    return "idle" if (not blk and not held_live) or done else "streaming"

def collect_workers(env=None, now_ms=None, ollama_get=None) -> list:
    e = os.environ if env is None else env
    roots, now_ms = resolve_roots(e), (int(time.time() * 1000) if now_ms is None else int(now_ms))
    now_s, sandboxed = now_ms / 1000.0, ("AESOP_HOME" in e or "AESOP_CLAUDE_HOME" in e)
    proc_map = {} if sandboxed else _live_exe_pids({"agy.exe"})
    workers, open_ask, open_agy = [], {}, set()
    for ev in tail_jsonl(roots["activity"], 65536):
        jid, tp = ev.get("job"), ev.get("type")
        if jid and ev.get("kind") == "peer" and ev.get("to") == "agy": open_agy.add(jid) if tp == "start" else (open_agy.discard(jid) if tp == "end" else None)
        elif jid and ev.get("kind") != "peer" and tp in ("start", "tool_use", "end"): open_ask.pop(jid, None) if tp == "end" else open_ask.__setitem__(jid, "tool_use" if tp == "tool_use" else "streaming")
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
    workers.extend(_codex_workers(roots["codex"]))
    ldir = roots["claude"] / "state/codex-lanes"
    for d in [p for p in (sorted(ldir.iterdir()) if ldir.is_dir() else []) if p.is_dir()][-12:]:
        ex, pt = ((d / "exit-code").read_text(encoding="utf-8").strip() if (d / "exit-code").is_file() else ""), ((d / "pid").read_text(encoding="utf-8").strip() if (d / "pid").is_file() else "")
        ev = {} if (ex or (pt.isdigit() and not _pid_alive(int(pt)))) else (tail_jsonl(d / "events.jsonl", 8192) or [{"type": "turn.started"}])[-1]
        etp, itp = str(ev.get("type") or "turn.completed").lower(), str((ev.get("item") or {}).get("type") or "").lower() if isinstance(ev.get("item"), dict) else ""
        st = "blocked" if "approval" in etp or "block" in etp else ("tool_use" if ("started" in etp and any(k in itp for k in ("tool", "command", "exec"))) or etp == "tool_use" else ("idle" if etp == "turn.completed" else "streaming"))
        workers.append({"worker_id": f"codex-cli:{d.name[-6:]}", "surface": "codex-cli", "status": st})
    peers = read_json(roots["aesop"] / "peers.json") or {}
    pids = ([peers["agy_pid"]] if isinstance(peers.get("agy_pid"), int) else []) + [
        int(t) for gd, pat in ((roots["aesop"] / "state", "agy-*.pid"), (roots["conductor"] / "state/peer-assignments", "agy*.pid"))
        for pf in (sorted(gd.glob(pat)) if gd.is_dir() else []) for t in [pf.read_text(encoding="utf-8", errors="replace").strip()] if t.isdigit()] + proc_map.get("agy.exe", [])
    seen = []
    for p in pids:
        if p not in seen and _pid_alive(p): seen.append(p); workers.append({"worker_id": f"agy:interactive-{len(seen)}", "surface": "agy-interactive", "status": "streaming" if open_agy else "idle", "pid": p})
    bdir = roots["gemini"] / "antigravity-cli/brain"
    if bdir.is_dir():
        brains = []
        for d in bdir.iterdir():
            tf = d / ".system_generated/logs/transcript.jsonl"
            try:
                if tf.is_file() and -5 <= (age := now_s - tf.stat().st_mtime) <= 900: brains.append((max(0.0, age), d.name[:6]))
            except OSError: pass
        for age, bid in sorted(brains)[:14]:
            workers.append({"worker_id": f"agy:brain-{bid}", "surface": "agy-subagent", "status": "streaming" if age <= 60 else "idle"})
    rslots = (read_json(roots["aesop"] / "state/agy-lanes/pool-state.json") or {}).get("slots", [])
    slist = [dict(v, slot=int(str(k).split("-")[-1])) for k, v in rslots.items() if isinstance(v, dict)] if isinstance(rslots, dict) else list(rslots)
    for i, sl in enumerate([s for s in slist if isinstance(s, dict)][:3], 1):
        rem, rst = max(0, int(sl.get("launch_at_ms") or 0) - now_ms), str(sl.get("status") or "idle")
        st = "staggered" if (rem > 0 or rst == "staggered") else ("tool_use" if rst == "tool_use" else ("streaming" if rst in ("running", "streaming", "busy") else "idle"))
        workers.append({"worker_id": f"agy-cli:slot-{int(sl.get('slot') or i)}", "surface": "agy-cli", "status": st, "cooldown_remaining_ms": rem})
    ucache, _sid_of = {}, lambda s, f: str(s.get("sessionId") or s.get("session_id") or s.get("id") or f.stem)
    def _unacked(sid: str) -> int:
        if not sid: return 0
        if sid not in ucache:
            rows = tail_jsonl(roots["claude"] / "state/handbacks" / str(sid) / "index.jsonl", 65536)
            ack = {r.get("id") for r in rows if r.get("acked") or r.get("acked_at") or r.get("status") == "acked"}
            ucache[sid] = sum(1 for r in rows if r.get("type") != "ack" and not r.get("acked") and not r.get("acked_at") and r.get("id") not in ack)
        return ucache[sid]
    sfiles = sorted((roots["claude"] / "sessions").glob("*.json")) if (roots["claude"] / "sessions").is_dir() else []
    active_sids = None
    if sfiles:
        sobjs = [(f, read_json(f) or {}) for f in sfiles]; live_s = [(f, s) for f, s in sobjs if isinstance(s.get("pid"), int) and _pid_alive(s["pid"])]
        chosen = live_s if live_s else [sobjs[-1]]
        active_sids = {_sid_of(s, f) for f, s in chosen}
        cu = read_json(roots["claude"] / "state/context-usage.json") or {}
        for idx, (sf, sess) in enumerate(chosen, 1):
            sid = _sid_of(sess, sf); wid = "claude:orch" if idx == 1 else f"claude:orch-{idx}"
            workers.append({"worker_id": wid, "surface": "claude", "status": "streaming" if (sess.get("busy") or sess.get("status") in ("busy", "streaming", "running")) else "idle", "ctx_pct": cu.get("ctx_pct", cu.get("pct", 0)), "unacked_handbacks": _unacked(sid)})
    lh_dir, proj, seen_aids = roots["claude"] / "state/lane-holdings", roots["claude"] / "projects", set()
    for hf in sorted(lh_dir.glob("*.json")) if lh_dir.is_dir() else []:
        hd = read_json(hf) or {}; hsid = str(hd.get("session") or hd.get("session_id") or hf.stem)
        if active_sids is not None and hsid not in active_sids: continue
        for it in (hd.get("live") or []):
            aid, sid = (str(it.get("agent_id") or it.get("id") or it) if isinstance(it, dict) else str(it)), str((it.get("session_id") if isinstance(it, dict) else None) or hsid)
            if aid[:6] in seen_aids: continue
            seen_aids.add(aid[:6])
            logs = sorted((list(proj.glob(f"*/{sid}/subagents/agent-{aid}*.jsonl")) if sid else []) or list(proj.glob(f"*/*/subagents/agent-{aid}*.jsonl")) or list(proj.glob(f"*/agent-{aid}*.jsonl"))) if proj.is_dir() else []
            age = max(0.0, now_s - logs[-1].stat().st_mtime) if logs else 0.0
            workers.append({"worker_id": f"claude:haiku-{aid[:6]}", "surface": "claude", "status": _agent_log_status(logs[-1] if logs else None, age, True), "unacked_handbacks": _unacked(sid)})
    if proj.is_dir():
        recent_logs = []
        for lf in list(proj.glob("*/*/subagents/agent-*.jsonl")):
            try:
                if -5 <= (age := now_s - lf.stat().st_mtime) <= 900: recent_logs.append((max(0.0, age), lf))
            except OSError: pass
        for age, lf in sorted(recent_logs, key=lambda x: x[0])[:18]:
            aid = lf.stem[6:] if lf.stem.startswith("agent-") else lf.stem
            if aid[:6] in seen_aids: continue
            seen_aids.add(aid[:6]); sid = lf.parent.parent.name
            workers.append({"worker_id": f"claude:haiku-{aid[:6]}", "surface": "claude", "status": _agent_log_status(lf, age, False), "unacked_handbacks": _unacked(sid)})
    for w in workers: w.setdefault("id", w["worker_id"]); w.setdefault("state", w["status"])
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
