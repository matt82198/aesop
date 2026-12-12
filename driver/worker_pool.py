#!/usr/bin/env python3
"""Uniform 4-stage CAS pointer worker pool router and AgyPoolGovernor (P5)."""

import argparse, ctypes, hashlib, io, json, math, os, socket, stat, subprocess, sys, tempfile, time, uuid
from collections import namedtuple
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Mapping, Optional

AGY_STREAM_ARGV = ("agy", "--print", "--input-format", "text", "--output-format", "stream-json")

class PoolRefused(ValueError):
    """Fail-closed preflight refusal before any worker process launches."""

MemPointer = namedtuple("MemPointer", ("path", "sha256", "bytes", "lines"))
MemPointer.to_dict = lambda self: dict(self._asdict())  # type: ignore[attr-defined]

def _home(env: Mapping[str, str]) -> Path:
    return Path(env.get("HOME") or env.get("USERPROFILE") or os.path.expanduser("~"))

def _is_valid_pid(v) -> bool: return isinstance(v, int) and not isinstance(v, bool) and 0 < v < 2**31
def _valid_birth(b) -> bool: return b is None or (isinstance(b, str) and b.isascii() and b.isdigit())
def _pid_state(pid: int) -> tuple:
    if not _is_valid_pid(pid): return False, None
    if sys.platform == "win32":
        from ctypes import wintypes as w
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        for fn, at, rt in ((k.OpenProcess, [w.DWORD, w.BOOL, w.DWORD], w.HANDLE), (k.CloseHandle, [w.HANDLE], w.BOOL), (k.WaitForSingleObject, [w.HANDLE, w.DWORD], w.DWORD), (k.GetExitCodeProcess, [w.HANDLE, ctypes.POINTER(w.DWORD)], w.BOOL), (k.GetProcessTimes, [w.HANDLE] + [ctypes.POINTER(w.FILETIME)] * 4, w.BOOL)): fn.argtypes, fn.restype = at, rt
        h, can_sync = k.OpenProcess(0x00101000, False, pid), True
        if not h and ctypes.get_last_error() == 5: h, can_sync = k.OpenProcess(0x1000, False, pid), False
        if not h: return (False, None) if ctypes.get_last_error() == 87 else (True, None)
        try:
            if can_sync and k.WaitForSingleObject(h, 0) == 0: return False, None
            code, ts = w.DWORD(), [w.FILETIME() for _ in range(4)]
            if not k.GetExitCodeProcess(h, ctypes.byref(code)): return True, None
            if code.value != 259: return False, None
            return (True, str((ts[0].dwHighDateTime << 32) | ts[0].dwLowDateTime)) if k.GetProcessTimes(h, *(ctypes.byref(t) for t in ts)) else (True, None)
        finally: k.CloseHandle(h)
    try: os.kill(pid, 0)
    except ProcessLookupError: return False, None
    except OSError: return True, None
    try:
        txt = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
        rp = txt.rfind(")"); fields = txt[rp + 2:].split() if rp != -1 else []
        return (False, None) if (fields and fields[0] == "Z") else (True, (fields[19] if len(fields) > 19 else None))
    except OSError:
        try:
            env = {**{k: v for k, v in os.environ.items() if not k.startswith("GIT_")}, "LC_ALL": "C", "TZ": "UTC"}
            res = subprocess.run(["ps", "-p", str(pid), "-o", "stat=,lstart="], capture_output=True, encoding="utf-8", errors="replace", timeout=2.0, env=env)
            out = res.stdout.strip() if res.returncode == 0 else ""
            if not out:
                try: os.kill(pid, 0); return True, None
                except ProcessLookupError: return False, None
                except OSError: return True, None
            parts = out.split(None, 1)
            if parts[0].startswith("Z"): return False, None
            return True, (str(int.from_bytes(hashlib.sha256(parts[1].strip().encode("utf-8")).digest()[:8], "big")) if (len(parts) > 1 and parts[1].strip()) else None)
        except (OSError, subprocess.SubprocessError): return True, None

@contextmanager
def _os_file_lock(target: Path, *, timeout_s: float = 5.0):
    lock_file = target.with_name(target.name + ".lock"); lock_file.parent.mkdir(parents=True, exist_ok=True)
    fd, locked = os.open(lock_file, os.O_CREAT | os.O_RDWR, 0o600), False
    try:
        deadline = time.monotonic() + max(0.0, float(timeout_s))
        for attempt in range(250):
            try:
                if os.name == "nt": import msvcrt; os.lseek(fd, 0, os.SEEK_SET); msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else: import fcntl; fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True; break
            except OSError:
                if attempt + 1 >= 250 or time.monotonic() >= deadline: raise TimeoutError(f"timed out waiting for {lock_file}") from None
                time.sleep(0.02)
        yield
    finally:
        try:
            if locked:
                if os.name == "nt": import msvcrt; os.lseek(fd, 0, os.SEEK_SET); msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                else: import fcntl; fcntl.flock(fd, fcntl.LOCK_UN)
        finally: os.close(fd)

def _atomic_write(dest: Path, raw: bytes, link_only: bool = False) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    prev_mode = stat.S_IMODE(dest.lstat().st_mode) if (not link_only and dest.exists() and not dest.is_symlink() and dest.is_file()) else None
    fd, tmp = tempfile.mkstemp(dir=str(dest.parent), prefix=f".{dest.name}._wptmp_.{os.getpid()}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh: fh.write(raw); fh.flush(); os.fsync(fh.fileno())
        if prev_mode is not None:
            try: os.chmod(tmp, prev_mode)
            except OSError: pass
        if link_only:
            try: os.link(tmp, dest); return
            except FileExistsError: return
            except OSError: pass
        for attempt in range(5):
            try: os.replace(tmp, dest); break
            except PermissionError:
                if attempt == 4: raise
                time.sleep(0.02 * (attempt + 1))
        if os.name != "nt":
            dfd = os.open(dest.parent, os.O_RDONLY)
            try: os.fsync(dfd)
            finally: os.close(dfd)
        for cand in dest.parent.glob(f".{dest.name}._wptmp_*.tmp"):
            seg = cand.name.split("._wptmp_.", 1)[1].split(".", 1)[0]
            if seg.isascii() and seg.isdigit() and int(seg) != os.getpid() and (not _is_valid_pid(int(seg)) or not _pid_state(int(seg))[0]):
                try: cand.unlink(missing_ok=True)
                except OSError: pass
    finally:
        if os.path.exists(tmp): os.unlink(tmp)

def _locked_append(dest: Path, raw: bytes) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    with _os_file_lock(dest, timeout_s=5.0):
        with dest.open("a+b", buffering=0) as fh:
            end = fh.seek(0, 2)
            if end:
                fh.seek(-1, 2)
                if fh.read(1) != b"\n": raw = b"\n" + raw
            fh.write(raw); os.fsync(fh.fileno())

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
    def __init__(self, state_path: Path, *, max_slots: int = 3, stagger_ms: int = 60_000, slot_ttl_ms: int = 660_000, clock_ms=None):
        if isinstance(slot_ttl_ms, bool) or not isinstance(slot_ttl_ms, (int, float)) or not math.isfinite(slot_ttl_ms) or slot_ttl_ms <= 0:
            raise ValueError("slot_ttl_ms must be finite and positive")
        self.state_path, self.max_slots, self.stagger_ms, self.slot_ttl_ms = Path(state_path), max_slots, stagger_ms, int(slot_ttl_ms)
        self._clock = clock_ms or (lambda: int(time.time() * 1000))
    def _load(self) -> dict:
        if not self.state_path.exists() and not self.state_path.is_symlink():
            return {"active_slots": [], "slot_leases": {}, "reclaimed_slots": [], "last_launch_ms": None, "queued": []}
        if self.state_path.is_symlink() or not self.state_path.is_file():
            raise PoolRefused(f"refused: non-regular pool state {self.state_path}")
        try: doc = json.loads(self.state_path.read_bytes().decode("utf-8-sig"))
        except (OSError, UnicodeDecodeError, ValueError, RecursionError) as exc:
            raise PoolRefused(f"refused: corrupt pool state {self.state_path}: {exc}") from exc
        if (not isinstance(doc, dict) or not isinstance(doc.get("active_slots", []), list)
                or not isinstance(doc.get("slot_leases", {}), dict) or not isinstance(doc.get("reclaimed_slots", []), list)
                or not isinstance(doc.get("queued", []), list)
                or (doc.get("last_launch_ms") is not None and (isinstance(doc.get("last_launch_ms"), bool)
                    or not isinstance(doc.get("last_launch_ms"), (int, float)) or not math.isfinite(doc.get("last_launch_ms"))))):
            raise PoolRefused(f"refused: invalid pool state schema in {self.state_path}")
        doc.setdefault("slot_leases", {}); doc.setdefault("reclaimed_slots", []); doc.setdefault("queued", [])
        return doc
    def _save(self, st: dict) -> None:
        _atomic_write(self.state_path, (json.dumps(st, sort_keys=True, allow_nan=False) + "\n").encode("utf-8"))
    def _reap_dead_or_expired(self, st: dict, now: int, local_host: str) -> None:
        leases = st.get("slot_leases") if isinstance(st.get("slot_leases"), dict) else {}
        kept, reclaimed = [], list(st.get("reclaimed_slots") or [])
        for jid in list(st.get("active_slots") or []):
            meta = leases.get(jid)
            if not isinstance(meta, dict):
                kept.append(jid); continue
            exp, acq = meta.get("expires_ms"), meta.get("acquired_ms")
            pid, birth, host = meta.get("pid"), meta.get("birth"), meta.get("host")
            valid_meta = (isinstance(exp, (int, float)) and not isinstance(exp, bool) and math.isfinite(exp)
                          and isinstance(acq, (int, float)) and not isinstance(acq, bool) and math.isfinite(acq) and exp > acq
                          and _is_valid_pid(pid) and "birth" in meta and _valid_birth(birth) and isinstance(host, str) and host.strip())
            if not valid_meta:
                raise PoolRefused(f"refused: corrupt slot lease for {jid}")
            if now >= int(exp):
                reclaimed.append(jid); leases.pop(jid, None); continue
            if host == local_host:
                alive, cur_birth = _pid_state(pid)
                if not alive or (birth is not None and cur_birth is not None and cur_birth != birth):
                    reclaimed.append(jid); leases.pop(jid, None); continue
            kept.append(jid)
        st["active_slots"], st["slot_leases"], st["reclaimed_slots"] = kept, leases, reclaimed[-32:]
    def acquire(self, job_id: str, now_ms: Optional[int] = None, *, pid: Optional[int] = None) -> dict:
        holder_pid = os.getpid() if pid is None else pid
        if not _is_valid_pid(holder_pid): raise ValueError("pid must be a valid positive integer")
        host = socket.gethostname()
        with _os_file_lock(self.state_path, timeout_s=5.0):
            now, st = (self._clock() if now_ms is None else int(now_ms)), self._load()
            self._reap_dead_or_expired(st, now, host)
            slots, last = list(st["active_slots"]), st.get("last_launch_ms")
            if len(slots) >= self.max_slots or (last is not None and now - int(last) < self.stagger_ms):
                launch_at = (int(last) if last is not None else now) + self.stagger_ms
                st.setdefault("queued", []).append({"job_id": job_id, "launch_at_ms": launch_at}); self._save(st)
                return {"ready": False, "status": "staggered", "launch_at_ms": launch_at, "cooldown_ms": max(0, launch_at - now)}
            _, birth = _pid_state(holder_pid)
            holder_id = f"agy-slot:{host}:{holder_pid}:{birth or 'nobirth'}:{uuid.uuid4().hex[:8]}"
            st["slot_leases"][job_id] = {"holder_id": holder_id, "host": host, "pid": holder_pid, "birth": birth,
                                         "acquired_ms": now, "expires_ms": now + self.slot_ttl_ms}
            st["active_slots"], st["last_launch_ms"] = slots + [job_id], now; self._save(st)
            return {"ready": True, "status": "ok", "launch_at_ms": now, "cooldown_ms": 0, "holder_id": holder_id}
    def release(self, job_id: str, *, holder_id: Optional[str] = None) -> None:
        with _os_file_lock(self.state_path, timeout_s=5.0):
            st = self._load()
            leases = st.get("slot_leases") if isinstance(st.get("slot_leases"), dict) else {}
            if holder_id is not None and (not isinstance(leases.get(job_id), dict) or leases[job_id].get("holder_id") != holder_id):
                return
            st["active_slots"] = [s for s in (st.get("active_slots") or []) if s != job_id]
            leases.pop(job_id, None)
            self._save(st)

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
            run_art = _home(env) / f".aesop/state/agy-lanes/runs/{job_id}.json"
            base_art = {"job_id": job_id, "target": target, "worktree": str(wt), "input_sha256": in_ptr.sha256, "pid": os.getpid()}
            status, wrote_pre = "failed", False
            try:
                _atomic_write(run_art, (json.dumps({**base_art, "status": "in_flight", "started_ms": now}, sort_keys=True, allow_nan=False) + "\n").encode("utf-8"))
                wrote_pre = True
                proc = _run_hidden([env.get("AESOP_AGY_BIN", AGY_STREAM_ARGV[0]), *AGY_STREAM_ARGV[1:]], env=env, cwd=str(wt), stdin_text=body)
                status, out_text = ("ok" if proc.returncode == 0 else "failed"), (proc.stdout or proc.stderr)
            finally:
                if wrote_pre:
                    try: _atomic_write(run_art, (json.dumps({**base_art, "status": status, "finished_ms": int(time.time() * 1000)}, sort_keys=True, allow_nan=False) + "\n").encode("utf-8"))
                    except OSError: pass
                gov.release(job_id, holder_id=slot.get("holder_id"))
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
