#!/usr/bin/env python3
"""Uniform 4-stage CAS pointer worker pool router and AgyPoolGovernor (P5)."""

import argparse, ctypes, hashlib, io, json, os, subprocess, sys, tempfile, threading, time, uuid
from collections import namedtuple
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Mapping, Optional

AGY_STREAM_ARGV = ("agy", "--print", "--input-format", "text", "--output-format", "stream-json")
_DEFAULT_SLOT_TTL_MS, _DEFAULT_LOCK_TTL_MS, _LOCK_TIMEOUT_S = 1_800_000, 30_000, 5.0
_PROCESS_START_FALLBACK, _PATH_LOCKS_GUARD, _PATH_LOCKS, _WIN_K32 = uuid.uuid4().hex[:16], threading.Lock(), {}, None

class PoolRefused(ValueError):
    """Fail-closed preflight refusal before any worker process launches."""

MemPointer = namedtuple("MemPointer", ("path", "sha256", "bytes", "lines"))
MemPointer.to_dict = lambda self: dict(self._asdict())  # type: ignore[attr-defined]

def _home(env: Mapping[str, str]) -> Path:
    return Path(env.get("HOME") or env.get("USERPROFILE") or os.path.expanduser("~"))

def _atomic_write(dest: Path, raw: bytes, link_only: bool = False) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(dest.parent), suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(raw); fh.flush(); os.fsync(fh.fileno())
        if link_only:
            try: os.link(tmp, dest); return
            except FileExistsError: return
            except OSError: pass
        os.replace(tmp, dest)
    finally:
        if os.path.exists(tmp): os.unlink(tmp)

def _is_valid_int(v) -> bool: return isinstance(v, int) and not isinstance(v, bool)
def _is_valid_num(v) -> bool: return isinstance(v, (int, float)) and not isinstance(v, bool)

def _win_kernel32():
    global _WIN_K32
    if _WIN_K32 is None:
        from ctypes import wintypes as wt
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        for name, args, res in (("OpenProcess", [wt.DWORD, wt.BOOL, wt.DWORD], wt.HANDLE), ("WaitForSingleObject", [wt.HANDLE, wt.DWORD], wt.DWORD), ("GetExitCodeProcess", [wt.HANDLE, ctypes.POINTER(wt.DWORD)], wt.BOOL), ("GetProcessTimes", [wt.HANDLE] + [ctypes.POINTER(wt.FILETIME)] * 4, wt.BOOL), ("CloseHandle", [wt.HANDLE], wt.BOOL)):
            fn = getattr(k32, name); fn.argtypes, fn.restype = args, res
        _WIN_K32 = k32
    return _WIN_K32

def _probe_process(pid: int) -> tuple:
    if not _is_valid_int(pid) or pid <= 0: return ("unknown", None)
    if os.name == "nt":
        from ctypes import wintypes as wt
        k32, has_sync = _win_kernel32(), True
        h = k32.OpenProcess(0x00101000, False, pid)
        if not h:
            err = ctypes.get_last_error()
            if err == 87: return ("dead", None)
            if err != 5: return ("unknown", None)
            has_sync, h = False, k32.OpenProcess(0x1000, False, pid)
            if not h: return ("dead", None) if ctypes.get_last_error() == 87 else ("unknown", None)
        try:
            if has_sync and k32.WaitForSingleObject(h, 0) == 0: return ("dead", None)
            code = wt.DWORD(0)
            if k32.GetExitCodeProcess(h, ctypes.byref(code)) and code.value != 259: return ("dead", None)
            ct, et, kt, ut = wt.FILETIME(), wt.FILETIME(), wt.FILETIME(), wt.FILETIME()
            if k32.GetProcessTimes(h, ctypes.byref(ct), ctypes.byref(et), ctypes.byref(kt), ctypes.byref(ut)):
                ft = (ct.dwHighDateTime << 32) | ct.dwLowDateTime
                if ft > 0: return ("alive", f"win:{ft}")
            return ("unknown", None)
        finally: k32.CloseHandle(h)
    if sys.platform.startswith("linux"):
        try: raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
        except (FileNotFoundError, ProcessLookupError): return ("dead", None)
        except OSError: return ("unknown", None)
        idx = raw.rfind(")"); fields = raw[idx + 2:].split() if idx >= 0 else []
        if len(fields) <= 19: return ("unknown", None)
        return ("dead", None) if fields[0] in ("Z", "X") else ("alive", f"linux:{fields[19]}")
    try: os.kill(pid, 0)
    except ProcessLookupError: return ("dead", None)
    except OSError: return ("unknown", None)
    try: res = subprocess.run(["ps", "-p", str(pid), "-o", "stat=,lstart="], capture_output=True, encoding="utf-8", errors="replace", timeout=5, check=False, env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LC_ALL": "C", "TZ": "UTC"})
    except (OSError, subprocess.SubprocessError): return ("unknown", None)
    out = (res.stdout or "").strip()
    if not out:
        try: os.kill(pid, 0)
        except ProcessLookupError: return ("dead", None)
        except OSError: pass
        return ("unknown", None)
    parts = out.split(None, 1)
    if parts[0].startswith("Z"): return ("dead", None)
    return ("unknown", None) if len(parts) < 2 else ("alive", "posix:" + hashlib.sha256(parts[1].strip().encode("utf-8")).hexdigest()[:16])

def _self_birth_token(probe=_probe_process) -> str:
    try: state, tok = probe(os.getpid())
    except Exception: state, tok = "unknown", None
    return tok if (state == "alive" and isinstance(tok, str) and tok) else f"self:{os.getpid()}:{_PROCESS_START_FALLBACK}"

def _make_lease(holder_key: str, holder_val: str, *, now_ms: int, ttl_ms: int, pid: Optional[int] = None, birth_token: Optional[str] = None, probe=_probe_process) -> dict:
    now_i, ttl_i = int(now_ms), int(ttl_ms)
    return {holder_key: holder_val, "pid": os.getpid() if pid is None else int(pid), "birth_token": _self_birth_token(probe) if birth_token is None else str(birth_token), "acquired_at_ms": now_i, "ttl_ms": ttl_i, "expires_at_ms": now_i + ttl_i}

def _lease_is_held(rec, *, now_ms: int, probe=_probe_process) -> bool:
    if not isinstance(rec, dict): return True
    pid, birth = rec.get("pid"), rec.get("birth_token")
    if not _is_valid_int(pid) or pid <= 0 or not isinstance(birth, str) or not birth.strip(): return True
    if _is_valid_num(rec.get("expires_at_ms")): exp = rec["expires_at_ms"]
    elif _is_valid_num(rec.get("acquired_at_ms")) and _is_valid_num(rec.get("ttl_ms")) and rec["ttl_ms"] > 0: exp = rec["acquired_at_ms"] + rec["ttl_ms"]
    else: return True
    if now_ms >= exp: return False
    try: state, cur_birth = probe(pid)
    except Exception: return True
    if state == "dead": return False
    return (cur_birth == birth) if (state == "alive" and isinstance(cur_birth, str) and cur_birth) else True

def _read_lease_file(path: Path) -> tuple:
    try: raw = path.read_text(encoding="utf-8")
    except FileNotFoundError: return ("missing", None)
    except OSError: return ("unreadable", None)
    if not raw.strip(): return ("unreadable", None)
    try: doc = json.loads(raw)
    except ValueError: return ("unreadable", None)
    return ("ok", doc) if isinstance(doc, dict) else ("unreadable", None)

def _link_lease_file(lock_path: Path, payload: bytes) -> bool:
    fd, tmp = tempfile.mkstemp(dir=str(lock_path.parent), prefix=f".{lock_path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh: fh.write(payload); fh.flush(); os.fsync(fh.fileno())
        try: os.link(tmp, lock_path); return True
        except FileExistsError: return False
        except OSError:
            try: lfd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except (FileExistsError, PermissionError): return False
            with os.fdopen(lfd, "wb") as lfh: lfh.write(payload); lfh.flush(); os.fsync(lfh.fileno())
            return True
    finally:
        if os.path.exists(tmp): os.unlink(tmp)

def _release_owned_lease_file(path: Path, holder_id: str) -> None:
    status, cur = _read_lease_file(path)
    if status == "ok" and cur.get("holder_id") == holder_id:
        try: path.unlink(missing_ok=True)
        except OSError: pass

def _try_reap_stale_lock(lock_path: Path, stale_id: Optional[str], *, now_ms: int, holder_id: str, payload: bytes, probe) -> bool:
    reap_gate = lock_path.with_name(lock_path.name + ".reap")
    if not _link_lease_file(reap_gate, payload):
        rstatus, rdoc = _read_lease_file(reap_gate)
        if rstatus == "ok" and not _lease_is_held(rdoc, now_ms=now_ms, probe=probe):
            try: reap_gate.unlink(missing_ok=True)
            except OSError: pass
        return False
    try:
        status, cur = _read_lease_file(lock_path)
        if status == "missing": return _link_lease_file(lock_path, payload)
        if status == "ok" and not _lease_is_held(cur, now_ms=now_ms, probe=probe) and (stale_id is None or cur.get("holder_id") == stale_id):
            try: lock_path.unlink(missing_ok=True)
            except OSError: return False
            return _link_lease_file(lock_path, payload)
        return False
    finally: _release_owned_lease_file(reap_gate, holder_id)

@contextmanager
def _file_lease(lock_path: Path, *, timeout_s: float = _LOCK_TIMEOUT_S, ttl_ms: int = _DEFAULT_LOCK_TTL_MS, clock_ms=None, probe=_probe_process):
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with _PATH_LOCKS_GUARD: tlock = _PATH_LOCKS.setdefault(str(lock_path.resolve()).lower(), threading.Lock())
    clk, holder_id, acquired = (clock_ms or (lambda: int(time.time() * 1000))), uuid.uuid4().hex, False
    if not tlock.acquire(timeout=max(0.0, float(timeout_s))): raise TimeoutError(f"timed out waiting for {lock_path}")
    try:
        deadline = time.monotonic() + float(timeout_s)
        while True:
            now = int(clk())
            payload = (json.dumps(_make_lease("holder_id", holder_id, now_ms=now, ttl_ms=ttl_ms, probe=probe)) + "\n").encode("utf-8")
            if _link_lease_file(lock_path, payload): acquired = True; break
            status, existing = _read_lease_file(lock_path)
            if status == "ok" and not _lease_is_held(existing, now_ms=now, probe=probe):
                if _try_reap_stale_lock(lock_path, existing.get("holder_id"), now_ms=now, holder_id=holder_id, payload=payload, probe=probe): acquired = True; break
            if time.monotonic() >= deadline: raise TimeoutError(f"timed out waiting for {lock_path}") from None
            if status != "missing": time.sleep(0.02)
        yield
    finally:
        if acquired: _release_owned_lease_file(lock_path, holder_id)
        tlock.release()

def _locked_append(dest: Path, raw: bytes, *, timeout_s: float = _LOCK_TIMEOUT_S, ttl_ms: int = _DEFAULT_LOCK_TTL_MS, clock_ms=None, probe=_probe_process) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    lock = dest.with_name(dest.name + ".lock")
    with _file_lease(lock, timeout_s=timeout_s, ttl_ms=ttl_ms, clock_ms=clock_ms, probe=probe):
        with dest.open("a+b", buffering=0) as fh:
            end = fh.seek(0, 2)
            if end:
                fh.seek(-1, 2)
                if fh.read(1) != b"\n": raw = b"\n" + raw
            fh.write(raw)

def _seal_blob(raw: bytes, env: Mapping[str, str]) -> MemPointer:
    try:
        from driver import cas_store  # type: ignore
        res = cas_store.seal_bytes(raw, env=env)
        return res if isinstance(res, MemPointer) else MemPointer(**res)
    except (ImportError, AttributeError): pass
    sha, lines = hashlib.sha256(raw).hexdigest(), (0 if not raw else raw.count(b"\n") + (0 if raw.endswith(b"\n") else 1))
    dest = Path(env.get("AESOP_CAS_ROOT") or (_home(env) / ".aesop/state/cas")) / "blobs" / sha[:2] / f"{sha}.blob"
    if not dest.exists(): _atomic_write(dest, raw, link_only=True)
    return MemPointer(dest.as_posix(), sha, len(raw), lines)

def _classify(target: str) -> tuple:
    t = (target or "").strip()
    if t == "claude:orch": return "claude:orch", ""
    if "anthropic" in t.lower() or t.lower().startswith("claude"): raise PoolRefused(f"refused: boundary gate blocks {t!r}")
    head, _, sub = t.partition(":")
    if head in ("agy-cli", "agy-stream"): return "agy-cli", sub
    if head in ("qwen", "codex-app", "codex-cli", "agy"): return head, sub
    raise PoolRefused(f"refused: unknown worker target {t!r}")

def seal_input_ptr(body: str, *, target: str, worktree: Optional[str] = None, branch: Optional[str] = None, owned_files: Iterable[str] = (), env: Optional[Mapping[str, str]] = None, now_ms: Optional[int] = None) -> MemPointer:
    env = os.environ if env is None else env
    if not isinstance(body, str) or not body.strip(): raise PoolRefused("refused: empty dispatch body")
    surface, _ = _classify(target)
    now_s, wt_path = ((now_ms / 1000.0) if now_ms is not None else time.time()), (Path(worktree).resolve() if worktree else None)
    if surface in ("codex-cli", "agy-cli"):
        low = str(worktree or "").replace("\\", "/").lower()
        if not worktree or "ilure" in low or "task-f" in low or not wt_path or not wt_path.is_dir():
            raise PoolRefused(f"refused: invalid or missing sibling worktree {worktree!r}")
        git_entry = wt_path / ".git"
        if git_entry.is_dir() or (not git_entry.is_file() and not wt_path.is_relative_to(Path(tempfile.gettempdir()).resolve())):
            raise PoolRefused(f"refused: primary checkout or non-worktree {worktree!r}")
    holdings_dir = Path(env.get("CLAUDE_HOME") or (_home(env) / ".claude")) / "state/lane-holdings"
    req_wt, req_files = (wt_path.as_posix().lower() if wt_path else None), {f.replace("\\", "/").lstrip("./") for f in owned_files if f}
    if holdings_dir.is_dir() and (req_wt or branch or req_files):
        for hf in sorted(holdings_dir.glob("*.json")):
            try:
                if now_s - hf.stat().st_mtime >= 14400: continue
                held = json.loads(hf.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc: raise PoolRefused(f"refused: unreadable lane-holding {hf.name}: {exc}") from exc
            raw_hwt = str(held.get("worktree") or "").split(" (repo ", 1)[0].strip()
            h_wt = Path(raw_hwt).resolve().as_posix().lower() if raw_hwt else None
            h_files = {str(x).replace("\\", "/").lstrip("./") for x in (held.get("owned_files") or held.get("files") or ())}
            if (req_wt and req_wt == h_wt) or (branch and branch == held.get("branch")) or (req_files & h_files):
                raise PoolRefused(f"refused: lane-holdings collision with {hf.name}")
    return _seal_blob(body.encode("utf-8"), env)

def seal_output_ptr(data, *, env: Optional[Mapping[str, str]] = None) -> MemPointer:
    return _seal_blob(data if isinstance(data, bytes) else str(data).encode("utf-8"), os.environ if env is None else env)

def format_return_card(status: str, summary: str, ptr: MemPointer) -> str:
    clean = (summary or "-").replace("\r", " ").replace("\n", " ").strip() or "-"
    return f"{status.upper()}\n{clean}\n{ptr.path} ({ptr.bytes} B, {ptr.lines} lines, {ptr.sha256})"

class AgyPoolGovernor:
    def __init__(self, state_path: Path, *, max_slots: int = 3, stagger_ms: int = 60_000, ttl_ms: int = _DEFAULT_SLOT_TTL_MS, clock_ms=None, pid_probe=None, lock_timeout_s: float = _LOCK_TIMEOUT_S, lock_ttl_ms: int = _DEFAULT_LOCK_TTL_MS):
        if max_slots < 1 or ttl_ms <= 0: raise ValueError("max_slots must be >= 1 and ttl_ms > 0")
        self.state_path = Path(state_path)
        self.lock_path = self.state_path.with_name(self.state_path.name + ".lock")
        self.max_slots, self.stagger_ms, self.ttl_ms = int(max_slots), int(stagger_ms), int(ttl_ms)
        self._clock, self._probe = (clock_ms or (lambda: int(time.time() * 1000))), (pid_probe or _probe_process)
        self._lock_timeout_s, self._lock_ttl_ms = float(lock_timeout_s), int(lock_ttl_ms)
    def _load(self) -> Optional[dict]:
        if not self.state_path.exists(): return {"active_slots": [], "last_launch_ms": None, "queued": []}
        try:
            raw = self.state_path.read_text(encoding="utf-8")
            st = json.loads(raw) if raw.strip() else None
        except (OSError, ValueError): return None
        if not isinstance(st, dict): return None
        slots, queued, last = st.get("active_slots", []), st.get("queued", []), st.get("last_launch_ms")
        if not isinstance(slots, list) or not isinstance(queued, list) or (last is not None and not _is_valid_num(last)): return None
        return {"active_slots": list(slots), "last_launch_ms": last, "queued": list(queued)}
    def _save(self, st: dict) -> None:
        _atomic_write(self.state_path, (json.dumps(st) + "\n").encode("utf-8"))
    @staticmethod
    def _upsert_queued(queued: list, job_id: str, launch_at: int) -> list:
        out, seen = [], False
        for entry in queued:
            if isinstance(entry, dict) and entry.get("job_id") == job_id:
                if not seen: out.append({"job_id": job_id, "launch_at_ms": launch_at}); seen = True
                continue
            out.append(entry)
        if not seen: out.append({"job_id": job_id, "launch_at_ms": launch_at})
        return out
    def acquire(self, job_id: str, now_ms: Optional[int] = None, *, pid: Optional[int] = None, birth_token: Optional[str] = None, ttl_ms: Optional[int] = None) -> dict:
        now, lease_ttl = (self._clock() if now_ms is None else int(now_ms)), (self.ttl_ms if ttl_ms is None else int(ttl_ms))
        if lease_ttl <= 0: raise ValueError("ttl_ms must be > 0")
        try:
            with _file_lease(self.lock_path, timeout_s=self._lock_timeout_s, ttl_ms=self._lock_ttl_ms, clock_ms=self._clock, probe=self._probe):
                st = self._load()
                if st is None: return {"ready": False, "status": "held", "launch_at_ms": now + self.stagger_ms, "cooldown_ms": self.stagger_ms, "reason": "unreadable_lease_state"}
                slots, last = [s for s in st["active_slots"] if _lease_is_held(s, now_ms=now, probe=self._probe)], st.get("last_launch_ms")
                if len(slots) >= self.max_slots or (last is not None and now - int(last) < self.stagger_ms):
                    launch_at = (int(last) if last is not None else now) + self.stagger_ms
                    st["active_slots"], st["queued"] = slots, self._upsert_queued(st["queued"], job_id, launch_at); self._save(st)
                    return {"ready": False, "status": "staggered", "launch_at_ms": launch_at, "cooldown_ms": max(0, launch_at - now)}
                lease = _make_lease("job_id", job_id, now_ms=now, ttl_ms=lease_ttl, pid=pid, birth_token=birth_token, probe=self._probe)
                st["active_slots"], st["last_launch_ms"] = slots + [lease], now
                st["queued"] = [q for q in st["queued"] if not (isinstance(q, dict) and q.get("job_id") == job_id)]
                self._save(st)
                return {"ready": True, "status": "ok", "launch_at_ms": now, "cooldown_ms": 0}
        except TimeoutError:
            return {"ready": False, "status": "held", "launch_at_ms": now + self.stagger_ms, "cooldown_ms": self.stagger_ms, "reason": "lease_lock_held"}
    def release(self, job_id: str) -> None:
        try:
            with _file_lease(self.lock_path, timeout_s=self._lock_timeout_s, ttl_ms=self._lock_ttl_ms, clock_ms=self._clock, probe=self._probe):
                st = self._load()
                if st is None: return
                st["active_slots"] = [s for s in st["active_slots"] if not (s == job_id or (isinstance(s, dict) and s.get("job_id") == job_id))]
                self._save(st)
        except TimeoutError: return

def _run_hidden(argv: list, *, env: Mapping[str, str], cwd: Optional[str] = None, stdin_text: Optional[str] = None):
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    return subprocess.run(argv, cwd=cwd, env=dict(env), input=stdin_text, capture_output=True, encoding="utf-8", errors="replace", timeout=600, check=False, creationflags=flags)

def dispatch(target: str, body: str, *, worktree: Optional[str] = None, branch: Optional[str] = None, owned_files: Iterable[str] = (), ping_console: bool = False, env: Optional[Mapping[str, str]] = None, now_ms: Optional[int] = None, qwen_runner=None) -> dict:
    env, now = (os.environ if env is None else env), (int(time.time() * 1000) if now_ms is None else int(now_ms))
    surface, sub = _classify(target)
    in_ptr = seal_input_ptr(body, target=target, worktree=worktree, branch=branch, owned_files=owned_files, env=env, now_ms=now)
    wt, job_id, py = (Path(worktree).resolve() if worktree else None), f"{surface}-{uuid.uuid4().hex[:8]}", (env.get("AESOP_PEER_PYTHON") or sys.executable)
    peers_p = Path(env.get("AESOP_PEERS") or (_home(env) / ".aesop/peers.json"))
    peers = json.loads(peers_p.read_text(encoding="utf-8")) if peers_p.is_file() else {}
    status, cooldown_ms, launch_at_ms, out_text = "ok", 0, now, ""
    if surface == "qwen":
        if qwen_runner is not None: out_text = str(qwen_runner(body, sub))
        else:
            from driver import turn
            buf, err = io.StringIO(), io.StringIO()
            rc = turn.main(["--json", *(["--model", sub] if sub else []), body], stdin=io.StringIO(""), stdout=buf, stderr=err)
            status, out_text = ("ok" if rc == 0 else "failed"), (buf.getvalue() or err.getvalue())
    elif surface == "codex-app":
        thread = sub or peers.get("codex_app_thread") or ""
        if not thread: raise PoolRefused("refused: codex-app requires thread id")
        msg = f"AESOP-PTR v1 kind=dispatch_brief ptr={in_ptr.sha256} path={in_ptr.path} bytes={in_ptr.bytes} lines={in_ptr.lines}"
        proc = _run_hidden([py, env.get("AESOP_PEER_CODEX_SEND") or str(_home(env) / "scripts/codex_send.py"), "--thread", thread, "--message", msg], env=env)
        status, out_text = ("ok" if proc.returncode == 0 else "failed"), (proc.stdout or proc.stderr)
    elif surface == "codex-cli":
        lane = env.get("AESOP_CODEX_LANE_SCRIPT")
        if lane:
            proc = _run_hidden([py, lane, "start", "--brief", in_ptr.path, "--sha256", in_ptr.sha256, "--worktree", str(wt)], env=env, cwd=str(wt), stdin_text=body)
            out_text = proc.stdout or proc.stderr
        else:
            out_f = _home(env) / f".aesop/state/worker-outputs/{job_id}.txt"; out_f.parent.mkdir(parents=True, exist_ok=True)
            proc = _run_hidden(["codex", "exec", "--approve-for-me", "-s", "workspace-write", "-C", str(wt), "--json", "-o", str(out_f), "-"], env=env, cwd=str(wt), stdin_text=body)
            out_text = out_f.read_text(encoding="utf-8") if out_f.is_file() else (proc.stdout or proc.stderr)
        status = "ok" if proc.returncode == 0 else "failed"
    elif surface == "agy-cli":
        gov = AgyPoolGovernor(_home(env) / ".aesop/state/agy-lanes/pool-state.json")
        slot = gov.acquire(job_id, now)
        if not slot["ready"]: status, cooldown_ms, launch_at_ms, out_text = "staggered", slot["cooldown_ms"], slot["launch_at_ms"], json.dumps(slot)
        else:
            try:
                proc = _run_hidden([env.get("AESOP_AGY_BIN", AGY_STREAM_ARGV[0]), *AGY_STREAM_ARGV[1:]], env=env, cwd=str(wt), stdin_text=body)
                status, out_text = ("ok" if proc.returncode == 0 else "failed"), (proc.stdout or proc.stderr)
            finally: gov.release(job_id)
    else:
        cond = Path(env.get("CONDUCTOR_ROOT") or env.get("AESOP_CONDUCTOR_HOME") or (_home(env) / "conductor3")) / "state"  # default sibling root
        ip_script = _home(env) / "scripts/inbox_post.py"
        sender = "agy" if (ip_script.is_file() and '"tui"' not in ip_script.read_text(encoding="utf-8", errors="ignore")) else "tui"
        rcp = "orchestrator" if target == "claude:orch" else target
        dt, sha8 = datetime.fromtimestamp(now / 1000.0, tz=timezone.utc), in_ptr.sha256[:8]
        iso = dt.isoformat(timespec="microseconds").replace("+00:00", "Z")
        leaf = (cond / "inbox-msgs" / f"{dt:%Y%m%dT%H%M%S.%fZ}-{sender}-{sha8}.md").resolve()
        _atomic_write(leaf, body.encode("utf-8"))
        subj = next((ln.strip() for ln in body.splitlines() if ln.strip()), "msg").replace("|", "/").encode("utf-8")[:72].decode("utf-8", errors="ignore")
        row = f"- [{iso}] {sender}: to={rcp} [tui job={job_id}] {subj} | body={leaf} | {in_ptr.bytes} B | {in_ptr.lines} lines | {sha8}\n"
        _locked_append(cond / "ui-inbox.md", row.encode("utf-8"))
        if ping_console and surface == "agy":
            with tempfile.TemporaryDirectory(prefix="aesop-ping-") as td:
                pf = Path(td) / "ptr.txt"
                pf.write_text(f"AESOP-PTR v1 kind=inbox_msg ptr={in_ptr.sha256} path={leaf.as_posix()} bytes={in_ptr.bytes} lines={in_ptr.lines}", encoding="utf-8")
                _run_hidden([py, env.get("AESOP_PEER_CONSOLE_SEND") or str(_home(env) / "scripts/console_send.py"), "send", str(env.get("AESOP_AGY_PID") or peers.get("agy_pid") or 77648), str(pf)], env=env)
        elif surface == "claude:orch" and (ping_console or (not env.get("AESOP_CONDUCTOR_HOME") and not env.get("AESOP_CAS_ROOT") and env.get("AESOP_NO_CONSOLE_PING") != "1")):
            cs_script = Path(env.get("AESOP_PEER_CONSOLE_SEND") or (_home(env) / "scripts/console_send.py"))
            sdir = Path(env.get("CLAUDE_HOME") or env.get("AESOP_CLAUDE_HOME") or (_home(env) / ".claude")) / "sessions"
            cpid = next((s.get("pid") for sf in (sorted(sdir.glob("*.json")) if sdir.is_dir() else []) for s in [json.loads(sf.read_text(encoding="utf-8", errors="ignore") or "{}")] if isinstance(s.get("pid"), int) and s.get("pid") > 0), None)
            if cpid and cs_script.is_file():
                cli_js = (Path(__file__).resolve().parent.parent / "bin/cli.js").as_posix()
                with tempfile.TemporaryDirectory(prefix="aesop-cping-") as td:
                    pf = Path(td) / "ptr.txt"
                    pf.write_text(f"[TUI -> Claude] User sent message at {leaf.as_posix()} -- read it and reply to TUI via: node {cli_js} post --from claude \"<reply>\"", encoding="ascii", errors="ignore")
                    _run_hidden([py, str(cs_script), "send", str(cpid), str(pf)], env=env)
        out_text = row.strip()
    out_ptr = seal_output_ptr(out_text, env=env)
    return {"ok": status in ("ok", "staggered"), "job_id": job_id, "target": target, "status": status, "cooldown_ms": cooldown_ms, "launch_at_ms": launch_at_ms, "input_ptr": in_ptr.to_dict(), "output_ptr": out_ptr.to_dict(), "card": format_return_card(status, f"{target} job={job_id}", out_ptr)}

def main(argv=None, *, env=None, stdin=None, stdout=None) -> int:
    env, stdin, stdout = (os.environ if env is None else env), (sys.stdin if stdin is None else stdin), (sys.stdout if stdout is None else stdout)
    p = argparse.ArgumentParser(prog="python -m driver.worker_pool")
    d = p.add_subparsers(dest="cmd", required=True).add_parser("dispatch")
    for flag, kw in (("--target", {"required": True}), ("--worktree", {}), ("--branch", {}), ("--files", {"default": ""}), ("--ping-console", {"action": "store_true"})): d.add_argument(flag, **kw)
    g = d.add_mutually_exclusive_group(required=True); g.add_argument("--body-stdin", action="store_true"); g.add_argument("--message", default=None)
    args = p.parse_args(argv)
    try: res = dispatch(args.target, stdin.read() if args.body_stdin else (args.message or ""), worktree=args.worktree, branch=args.branch, owned_files=[x for x in args.files.split(",") if x], ping_console=args.ping_console, env=env)
    except PoolRefused as exc: stdout.write(json.dumps({"ok": False, "job_id": None, "target": args.target, "status": "refused", "cooldown_ms": 0, "input_ptr": None, "output_ptr": None, "error": str(exc)}) + "\n"); return 6
    stdout.write(json.dumps(res) + "\n"); return 0 if res["ok"] else 1

if __name__ == "__main__":
    if hasattr(sys.stdin, "reconfigure"): sys.stdin.reconfigure(encoding="utf-8", errors="replace"); sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    raise SystemExit(main())
