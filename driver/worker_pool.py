#!/usr/bin/env python3
"""Uniform 4-stage CAS pointer worker pool router and AgyPoolGovernor (P5)."""

import argparse, hashlib, io, json, os, re, subprocess, sys, tempfile, time, uuid
from collections import namedtuple
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Mapping, Optional

if __package__:
    from .native_returns import agy_stream, app_receipt, codex_answer
else:
    from native_returns import agy_stream, app_receipt, codex_answer

AGY_STREAM_ARGV = ("agy", "--print", "--input-format", "text", "--output-format", "stream-json")

class PoolRefused(ValueError):
    """Fail-closed preflight refusal before any worker process launches."""

MemPointer = namedtuple("MemPointer", ("path", "sha256", "bytes", "lines"))
MemPointer.to_dict = lambda self: dict(self._asdict())  # type: ignore[attr-defined]

def _home(env: Mapping[str, str]) -> Path:
    return Path(env.get("HOME") or env.get("USERPROFILE") or os.path.expanduser("~"))

def _atomic_write(dest: Path, raw: bytes) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(dest.parent), suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh: fh.write(raw)
        os.replace(tmp, dest)
    finally:
        if os.path.exists(tmp): os.unlink(tmp)

@contextmanager
def _file_lock(dest: Path):
    dest.parent.mkdir(parents=True, exist_ok=True)
    lock, deadline = dest.with_name(dest.name + ".lock"), time.monotonic() + 5.0
    while True:
        try: lock.touch(exist_ok=False); break
        except (FileExistsError, PermissionError):
            if time.monotonic() >= deadline: raise TimeoutError(f"timed out waiting for {lock}") from None
            time.sleep(0.02)
    try:
        yield
    finally:
        lock.unlink(missing_ok=True)

def _seal_blob(raw: bytes, env: Mapping[str, str]) -> MemPointer:
    sha, lines = hashlib.sha256(raw).hexdigest(), (0 if not raw else raw.count(b"\n") + (0 if raw.endswith(b"\n") else 1))
    dest = Path(env.get("AESOP_CAS_ROOT") or (_home(env) / ".aesop/state/cas")) / "blobs" / sha[:2] / f"{sha}.blob"
    try:
        from driver import cas_store
    except ImportError:
        cas_store = None
    if hasattr(cas_store, "seal_bytes"):
        res = cas_store.seal_bytes(raw, env=env)
        supplied = res if isinstance(res, MemPointer) else MemPointer(**res)
        if (Path(supplied.path).resolve(), supplied.sha256, supplied.bytes, supplied.lines) != (dest.resolve(), sha, len(raw), lines):
            raise PoolRefused("refused: CAS adapter returned inconsistent metadata")
    elif not dest.exists():
        with _file_lock(dest):
            if not dest.exists():
                _atomic_write(dest, raw)
    if dest.is_symlink() or not dest.is_file():
        raise PoolRefused("refused: invalid CAS blob")
    with dest.open("rb") as source:
        if source.read(len(raw) + 1) != raw:
            raise PoolRefused("refused: existing CAS blob differs from its digest")
    return MemPointer(dest.as_posix(), sha, len(raw), lines)

def _publish_peer(state, sender, recipient, job_id, body, ptr, now):
    raw = body.encode("utf-8")
    if len(raw) > 16 * 1024 * 1024:
        raise PoolRefused("refused: peer body exceeds transfer limit")
    if not recipient.isprintable() or any(ch.isspace() for ch in recipient):
        raise PoolRefused("refused: peer recipient must be one name")
    preview = next((line.strip() for line in body.splitlines() if line.strip()), "msg")
    preview = "".join(c if c.isprintable() and c != "|" else " " for c in preview)
    preview = preview.encode("utf-8")[:72].decode("utf-8", errors="ignore").strip() or "msg"
    directory = (state / "inbox-msgs").resolve()
    if not str(directory).isprintable():
        raise PoolRefused("refused: invalid peer inbox path")
    directory.mkdir(parents=True, exist_ok=True)
    inbox = state / "ui-inbox.md"
    template = Path(__file__).resolve().parents[1] / "templates/transfer-v1/peer-index.template.json"
    layout = json.loads(template.read_bytes())["line"]
    with _file_lock(inbox), inbox.open("a+b", buffering=0) as index:
        index.seek(0)
        used = {line[3:].partition(b"]")[0] for line in index if line.startswith(b"- [")}
        instant = datetime.fromtimestamp(now / 1000.0, tz=timezone.utc)
        while True:
            iso = instant.isoformat(timespec="microseconds").replace("+00:00", "Z")
            name = f"{instant:%Y%m%dT%H%M%S.%fZ}-{sender}-v1-{ptr.sha256[:8]}.md"
            leaf = directory / name
            if iso.encode() not in used and not leaf.exists():
                break
            instant += timedelta(microseconds=1)
        fields = dict(timestamp=iso, sender=sender, recipient=recipient, subject=f"[tui job={job_id}] {preview}",
                      size=len(raw), lines=len(raw.splitlines()), digest=ptr.sha256)
        row = layout.format(path=leaf, **fields).encode("utf-8")
        if len(row) >= 400:
            row = layout.format(path="inbox-msgs/" + name, **fields).encode("utf-8")
        if len(row) >= 400 or len(row.splitlines()) != 1:
            raise PoolRefused("refused: invalid peer index line")
        leaves = [{"path": "body.md", "bytes": len(raw), "sha256": ptr.sha256},
                  {"path": "index-row.txt", "bytes": len(row), "sha256": hashlib.sha256(row).hexdigest()}]
        manifest = json.dumps(leaves, sort_keys=True, separators=(",", ":")).encode()
        archive = directory / (hashlib.sha256(manifest).hexdigest() + ".manifest.json")
        end = index.seek(0, 2)
        separator = b""
        if end:
            index.seek(-1, 2)
            separator = b"" if index.read(1) == b"\n" else b"\n"
        # The index is the publication point. Both immutable objects must exist first.
        _atomic_write(leaf, raw)
        _atomic_write(archive, manifest)
        entry = separator + row
        try:
            if index.write(entry) != len(entry):
                raise OSError("incomplete peer inbox append")
        except OSError:
            index.truncate(end)
            raise
    return leaf, row.decode("utf-8")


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

def _notice(kind, ptr, path):
    template = Path(__file__).resolve().parents[1] / "templates/transfer-v1/pool-pointer.template.json"
    layout = json.loads(template.read_bytes())
    locator = Path(path).as_posix()
    if kind not in layout["kinds"] or not locator.isprintable():
        raise PoolRefused("refused: invalid pool pointer notice")
    return layout["line"].format(kind=kind, **dict(ptr.to_dict(), path=locator))


def _pool_contract():
    path = Path(__file__).resolve().parents[1] / "templates/transfer-v1/pool-result.template.json"
    return json.loads(path.read_bytes())


def format_return_card(status: str, summary: str, ptr: MemPointer) -> str:
    clean = (summary or "-").replace("\r", " ").replace("\n", " ").strip() or "-"
    layout = _pool_contract()["card"]
    return layout.format(status=status.upper(), summary=clean, **ptr.to_dict())

class AgyPoolGovernor:
    def __init__(self, state_path: Path, *, max_slots: int = 3, stagger_ms: int = 60_000, clock_ms=None):
        self.state_path, self.max_slots, self.stagger_ms, self._clock = Path(state_path), max_slots, stagger_ms, (clock_ms or (lambda: int(time.time() * 1000)))
    def _load(self) -> dict:
        return json.loads(self.state_path.read_text(encoding="utf-8")) if self.state_path.is_file() else {"active_slots": [], "last_launch_ms": None, "queued": []}
    def _save(self, st: dict) -> None:
        _atomic_write(self.state_path, (json.dumps(st) + "\n").encode("utf-8"))
    def acquire(self, job_id: str, now_ms: Optional[int] = None) -> dict:
        now, st = (self._clock() if now_ms is None else int(now_ms)), self._load()
        slots, last = list(st.get("active_slots") or []), st.get("last_launch_ms")
        if len(slots) >= self.max_slots or (last is not None and now - int(last) < self.stagger_ms):
            launch_at = (int(last) if last is not None else now) + self.stagger_ms
            st.setdefault("queued", []).append({"job_id": job_id, "launch_at_ms": launch_at}); self._save(st)
            return {"ready": False, "status": "staggered", "launch_at_ms": launch_at, "cooldown_ms": max(0, launch_at - now)}
        st["active_slots"], st["last_launch_ms"] = slots + [job_id], now; self._save(st)
        return {"ready": True, "status": "ok", "launch_at_ms": now, "cooldown_ms": 0}
    def release(self, job_id: str) -> None:
        st = self._load(); st["active_slots"] = [s for s in (st.get("active_slots") or []) if s != job_id]; self._save(st)

def _run_hidden(argv: list, *, env: Mapping[str, str], cwd: Optional[str] = None, stdin_text: Optional[str] = None, binary=False):
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    if binary:
        return subprocess.run(argv, cwd=cwd, env=dict(env), input=stdin_text.encode("utf-8"), capture_output=True,
                              timeout=600, check=False, creationflags=flags)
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
        msg = _notice("dispatch_brief", in_ptr, in_ptr.path)
        proc = _run_hidden([py, env.get("AESOP_PEER_CODEX_SEND") or str(_home(env) / "scripts/codex_send.py"), "--thread", thread, "--message", msg], env=env)
        if proc.returncode:
            status, out_text = "failed", proc.stderr or proc.stdout
        else:
            try:
                out_text = app_receipt(proc.stdout or "", proc.stderr or "", thread)
            except ValueError as exc:
                status, out_text = "failed", str(exc)
    elif surface == "codex-cli":
        lane = env.get("AESOP_CODEX_LANE_SCRIPT")
        if lane:
            proc = _run_hidden([py, lane, "start", "--brief", in_ptr.path, "--sha256", in_ptr.sha256, "--worktree", str(wt)], env=env, cwd=str(wt), stdin_text=body)
            out_text = proc.stdout or proc.stderr
        else:
            parent = _home(env) / ".aesop/state/worker-outputs"
            parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=parent, prefix=f"{job_id}-") as attempt:
                output = Path(attempt) / "final.txt"
                proc = _run_hidden(["codex", "exec", "--approve-for-me", "-s", "workspace-write", "-C", str(wt),
                                    "--json", "-o", str(output), "-"], env=env, cwd=str(wt), stdin_text=body)
                if proc.returncode:
                    out_text = proc.stderr or proc.stdout
                else:
                    try:
                        out_text = codex_answer(output)
                        _atomic_write(parent / f"{job_id}.txt", out_text.encode("utf-8"))
                    except (OSError, ValueError) as exc:
                        out_text = f"Missing or invalid Codex final answer: {exc}"
                        status = "failed"
        if proc.returncode:
            status = "failed"
    elif surface == "agy-cli":
        gov = AgyPoolGovernor(_home(env) / ".aesop/state/agy-lanes/pool-state.json")
        slot = gov.acquire(job_id, now)
        if not slot["ready"]: status, cooldown_ms, launch_at_ms, out_text = "staggered", slot["cooldown_ms"], slot["launch_at_ms"], json.dumps(slot)
        else:
            try:
                proc = _run_hidden([env.get("AESOP_AGY_BIN", AGY_STREAM_ARGV[0]), *AGY_STREAM_ARGV[1:]], env=env, cwd=str(wt), stdin_text=body, binary=True)
                if proc.returncode:
                    status, out_text = "failed", proc.stderr or proc.stdout
                else:
                    try:
                        raw = proc.stdout or b""
                        out_text = agy_stream(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
                    except ValueError as exc:
                        status, out_text = "failed", f"Invalid agy stream: {exc}"
            finally: gov.release(job_id)
    else:
        cond = Path(env.get("CONDUCTOR_ROOT") or env.get("AESOP_CONDUCTOR_HOME") or (_home(env) / "conductor3")) / "state"  # default sibling root
        ip_script = _home(env) / "scripts/inbox_post.py"
        sender = "agy" if (ip_script.is_file() and '"tui"' not in ip_script.read_text(encoding="utf-8", errors="ignore")) else "tui"
        rcp = "orchestrator" if target == "claude:orch" else target
        leaf, row = _publish_peer(cond, sender, rcp, job_id, body, in_ptr, now)
        if ping_console and surface == "agy":
            with tempfile.TemporaryDirectory(prefix="aesop-ping-") as td:
                pf = Path(td) / "ptr.txt"
                pf.write_text(_notice("inbox_msg", in_ptr, leaf), encoding="utf-8")
                _run_hidden([py, env.get("AESOP_PEER_CONSOLE_SEND") or str(_home(env) / "scripts/console_send.py"), "send", str(env.get("AESOP_AGY_PID") or peers.get("agy_pid") or 77648), str(pf)], env=env)
        elif surface == "claude:orch" and (ping_console or (not env.get("AESOP_CONDUCTOR_HOME") and not env.get("AESOP_CAS_ROOT") and env.get("AESOP_NO_CONSOLE_PING") != "1")):
            cs_script = Path(env.get("AESOP_PEER_CONSOLE_SEND") or (_home(env) / "scripts/console_send.py"))
            sdir = Path(env.get("CLAUDE_HOME") or env.get("AESOP_CLAUDE_HOME") or (_home(env) / ".claude")) / "sessions"
            cpid = next((s.get("pid") for sf in (sorted(sdir.glob("*.json")) if sdir.is_dir() else []) for s in [json.loads(sf.read_text(encoding="utf-8", errors="ignore") or "{}")] if isinstance(s.get("pid"), int) and s.get("pid") > 0), None)
            if cpid and cs_script.is_file():
                cli_js = (Path(__file__).resolve().parent.parent / "bin/cli.js").as_posix()
                with tempfile.TemporaryDirectory(prefix="aesop-cping-") as td:
                    pf = Path(td) / "ptr.txt"
                    pf.write_text(f"[TUI -> Claude] User sent message at {leaf.as_posix()} -- read it and reply to TUI via: node {cli_js} post --from claude \"<reply>\"", encoding="utf-8")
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
    d.add_argument("--request-id", help="opaque correlation ID from the calling chat")
    args = p.parse_args(argv)
    if args.request_id is not None and not re.fullmatch(r"[0-9a-f]{32}", args.request_id):
        p.error("invalid request ID")
    try:
        body = args.message
        if args.body_stdin:
            try:
                body = stdin.buffer.read().decode("utf-8") if hasattr(stdin, "buffer") else stdin.read()
            except UnicodeDecodeError as exc:
                raise PoolRefused("refused: dispatch body must be UTF-8") from exc
        res = dispatch(args.target, body,
                       worktree=args.worktree, branch=args.branch,
                       owned_files=[x for x in args.files.split(",") if x],
                       ping_console=args.ping_console, env=env)
    except PoolRefused as exc:
        res = {"ok": False, "job_id": None, "target": args.target, "status": "refused",
               "cooldown_ms": 0, "input_ptr": None, "output_ptr": None, "error": str(exc)}
    if args.request_id is not None:
        res["request_id"] = args.request_id
    stdout.write(json.dumps(res) + "\n")
    return _pool_contract()["states"][res["status"]]["exit"]

if __name__ == "__main__":
    # Chat invokes this file by absolute path, including from unrelated working directories.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    if hasattr(sys.stdin, "reconfigure"): sys.stdin.reconfigure(encoding="utf-8", errors="replace"); sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    raise SystemExit(main())
