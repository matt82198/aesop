#!/usr/bin/env python3
"""Tail-ingest the brain's task-events.jsonl into the state store.

INDEX: Idempotent tail-ingest of the brain's task-events.jsonl into the state store `task` stream (state_store WriteAPI/StateAPI, tracker_events.db); cursor file + event_id dedupe; fail-closed on malformed lines; --check asserts cursor == EOF.

Source: ~/.claude/state/task-events.jsonl, appended by the brain hook
~/.claude/hooks/task-event-projector.mjs (owned by another lane; this tool only
consumes the JSONL). One JSON object per line:
  {"ts", "session_id", "agent_id", "agent_type", "stop_reason", "summary", "context_used_pct"}

Behavior:
  - Each complete line becomes one event on stream "task", type "task_event",
    payload = the record + "event_id" + "kind". event_id = sha256 of
    "<file id>:<byte offset>:" + raw line, omitting the file id prefix when
    unavailable. Identical lines at different offsets or in replacement files
    are distinct events. Offset-only and raw-line hashes still suppress replay
    of older rows until the cursor detects a replacement.
  - kind = "internal" for harness-internal stops (see INTERNAL_SUMMARY_PATTERNS
    below: records with empty agent_type whose summary is user-voice or a
    slash-command echo); kind = "agent" otherwise.
  - Each agent-kind record also appends one lifecycle event to stream
    "agent_lifecycle" (payload agent_id, timestamp = record ts): agent_done, or
    agent_stalled when stop_reason contains "error" or is max_tokens/refusal.
    Deduped on a key derived from the task event_id, so a re-run (even with a
    lost cursor) adds no lifecycle row twice. Internal records get none.
  - Idempotent: a cursor file (byte offset) skips lines already consumed, and
    event_id dedupe against the stream prevents duplicates even if the cursor
    write was lost after the appends.
  - Malformed line, last in the file (nothing after its newline): fail closed.
    It is counted, the cursor is held before it, and the run exits 3. This is
    ambiguous (a slow writer may still be finishing it), so it is not
    quarantined. Once newer bytes follow it, it is quarantined on the next run.
  - Malformed line with bytes after it (a torn record glued to the next one,
    so it can never parse): quarantined. The raw line, byte offset, timestamp
    and parse error go to <source>.quarantine.jsonl, the cursor advances past
    it, and the run still exits 0. Quarantine rows are keyed by offset, so a
    lost cursor cannot quarantine the same line twice. A glued record is
    preserved only as raw text in the quarantine file, not ingested.
  - A trailing partial line (hook mid-write, no newline) is held for next run.
  - A JSONL that shrank below the cursor exits 3 (fail closed, nothing written).
  - Heartbeat: state/.task-ingest-heartbeat (epoch seconds) is written only on
    a clean run (exit 0, quarantined lines allowed), per the completed-cycle
    heartbeat contract. The receipt line on stdout reports quarantined=N.

Exit codes: 0 clean (quarantined lines included); 1 --check failed (pending
lines) or --status STALE; 2 usage/IO error; 3 held malformed last line or
truncated source.

--max-bytes N bounds one run to the complete lines that start within the next N
bytes of the JSONL (0 = unbounded). The cursor advances only over what was read,
so repeated bounded runs catch up without re-ingesting.

--status is read-only. It prints one INGEST line with the cursor, source size,
lag bytes and heartbeat age, and exits 1 with the word STALE when the heartbeat
is older than STALE_HEARTBEAT_SECONDS (900), the lag exceeds STALE_LAG_BYTES
(256 KiB), the heartbeat is missing, or the cursor is past the source end. A
missing source is NO-SOURCE, not stale (no brain hook on this box).

Usage:
  python tools/ingest_task_events.py [--jsonl PATH] [--state-dir DIR] [--max-bytes N]
  python tools/ingest_task_events.py --check [--jsonl PATH] [--state-dir DIR]
  python tools/ingest_task_events.py --status [--jsonl PATH] [--state-dir DIR]
"""
from __future__ import annotations

import argparse
import ctypes, math, signal, socket, subprocess, tempfile, uuid
import hashlib
import json
import os
import re
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from state_store.api import StateAPI  # noqa: E402
from state_store.paths import resolve_db_path  # noqa: E402

STREAM = "task"
EVENT_TYPE = "task_event"
ACTOR = "task_ingest"
# Each lane task_event also appends one lifecycle event to LIFECYCLE_STREAM, folded
# by state_store.projections.project_agent_lifecycle (agent_done / agent_stalled).
LIFECYCLE_STREAM = "agent_lifecycle"
LIFECYCLE_ACTOR = "task_ingest"
# Non-"error" stop reasons that still mean the lane ended abnormally.
ABNORMAL_STOP_REASONS = frozenset({"max_tokens", "refusal"})
CURSOR_FILENAME = "task_events.cursor.json"
GENERATION_FILENAME = "task_events.generation.json"
HEARTBEAT_FILENAME = ".task-ingest-heartbeat"
DEFAULT_JSONL = os.environ.get("AESOP_TASK_EVENTS_JSONL") or os.path.join(
    os.path.expanduser("~"), ".claude", "state", "task-events.jsonl"
)

EXIT_OK = 0
EXIT_CHECK_PENDING = 1
EXIT_USAGE = 2
EXIT_FAIL_CLOSED = 3

# Freshness thresholds for status(). The heartbeat is written on every clean run,
# and the watchdog runs the ingest every 150s (loop) or every few minutes (--once).
STALE_HEARTBEAT_SECONDS = 15 * 60
STALE_LAG_BYTES = 256 * 1024

# Harness-internal helper stops (prompt-suggestion echoes) carry agent_type ""
# AND a summary in user voice or a slash-command echo. Verified 2026-10-15 on
# the live JSONL: these 9 records are the only empty-type summaries matching.
# agent_type "" alone is NOT a sufficient signal (1273 of 1375 records have it,
# including real lane work), so the classifier requires both conditions.
INTERNAL_SUMMARY_PATTERNS = (
    re.compile(r"^/[A-Za-z0-9_:-]*$"),                      # "/mcp"
    re.compile(r"^The user\b", re.IGNORECASE),              # "The user has been frustrated..."
    re.compile(r"^chrome is connected now\b", re.IGNORECASE),
    re.compile(r"^ok retry\b", re.IGNORECASE),
)

REQUIRED_FIELDS = ("ts", "agent_id")


def classify_kind(record: dict) -> str:
    """Return "internal" or "agent" for a parsed task-events record."""
    agent_type = record.get("agent_type")
    if agent_type not in (None, ""):
        return "agent"
    summary = (record.get("summary") or "").strip()
    for pattern in INTERNAL_SUMMARY_PATTERNS:
        if pattern.search(summary):
            return "internal"
    return "agent"


def lifecycle_event_type(record: dict) -> str:
    """Return "agent_stalled" when the stop_reason signals an error, else "agent_done"."""
    stop_reason = record.get("stop_reason")
    if isinstance(stop_reason, str):
        lowered = stop_reason.strip().lower()
        if "error" in lowered or lowered in ABNORMAL_STOP_REASONS:
            return "agent_stalled"
    return "agent_done"


QUARANTINE_SUFFIX = ".quarantine.jsonl"


def _event_id(raw_line: bytes, offset: int, file_id: str | None = None) -> str:
    prefix = f"{file_id}:{offset}:" if file_id else f"{offset}:"
    return hashlib.sha256(prefix.encode("ascii") + raw_line).hexdigest()


def _legacy_event_id(raw_line: bytes) -> str:
    return hashlib.sha256(raw_line).hexdigest()


def _lifecycle_event_id(task_event_id: str) -> str:
    """Dedupe key for the lifecycle row of one task event (derived, so replay-safe)."""
    return hashlib.sha256(f"{LIFECYCLE_STREAM}:{task_event_id}".encode("ascii")).hexdigest()


def _append_lifecycle(api, record: dict, task_event_id: str, seen_lifecycle: set, result: dict) -> None:
    """Append the agent lifecycle row for one agent-kind task event, at most once."""
    event_id = _lifecycle_event_id(task_event_id)
    if event_id in seen_lifecycle:
        return
    payload = {
        "agent_id": record["agent_id"],
        "timestamp": record["ts"],
        "stop_reason": record.get("stop_reason"),
        "task_event_id": task_event_id,
        "event_id": event_id,
    }
    api.append(LIFECYCLE_STREAM, lifecycle_event_type(record), payload, LIFECYCLE_ACTOR)
    seen_lifecycle.add(event_id)
    result["lifecycle"] += 1


def _quarantine_path(jsonl_path: Path) -> Path:
    return jsonl_path.with_name(jsonl_path.name + QUARANTINE_SUFFIX)


def _quarantined_offsets(path: Path) -> set:
    if not path.exists():
        return set()
    offsets = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            offsets.add(json.loads(line)["offset"])
    return offsets


def _quarantined_keys(path: Path) -> set:
    if not path.exists(): return set()
    return {(r["file_id"], r["offset"]) if r.get("file_id") is not None else (None, r["offset"], r.get("raw")) for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip() for r in (json.loads(ln),)}


def _quarantine_count(path: Path) -> int:
    """Total quarantined records on disk (read-only; 0 when no quarantine file)."""
    if not path.exists():
        return 0
    return sum(1 for line in path.read_text(encoding="utf-8").splitlines() if line.strip())


def _append_quarantine(path: Path, rows: list) -> None:
    with open(path, "a", encoding="utf-8", newline="\n") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=True) + "\n")
        fh.flush()
        os.fsync(fh.fileno())
def _quarantine_locked(qp: Path, fid, prev_fid, source: str, cands: list, legacy_end: int = 0, *, generation_only: bool = False) -> int:
    if not cands and not qp.exists(): return 0
    with _os_lock(qp, wait_s=10.0, max_attempts=500, suffix=".append.lock"):
        qk, rows = _quarantined_keys(qp), []
        for s, rt, err in cands:
            check_legacy = (not generation_only) and (prev_fid is None or s < legacy_end)
            if (fid, s) not in qk and not (check_legacy and (None, s, rt) in qk):
                qk.add((fid, s)); rows.append({"offset": s, "file_id": fid, "ts": datetime.now(timezone.utc).isoformat(), "error": err, "raw": rt, "source": source})
        if rows: _append_quarantine(qp, rows)
        return len(rows)


def _read_cursor(cursor_path: Path) -> int:
    if not cursor_path.exists():
        return 0
    data = json.loads(cursor_path.read_text(encoding="utf-8"))
    return int(data.get("offset", 0))


def _write_cursor(cursor_path: Path, offset: int, source: str, file_id=None, updated_at=None,
                  *, legacy_end: int = 0, generation_only: bool = False) -> None:
    tmp = cursor_path.with_suffix(".json.tmp")
    body = {
        "offset": offset,
        "source": source,
        "updated": datetime.now(timezone.utc).isoformat(),
        "updated_at": time.time() if updated_at is None else float(updated_at),
    }
    if file_id: body["file_id"] = file_id
    if generation_only:
        body["generation_only"] = True
    if file_id and offset < legacy_end:
        body["legacy_end"] = legacy_end
    tmp.write_text(json.dumps(body, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, cursor_path)


def _scan(jsonl_path: Path, offset: int, max_bytes: int = 0):
    """Split the unconsumed tail into complete lines.

    Returns (complete, size) where complete is a list of
    (start_offset, end_offset, raw_bytes_without_newline, parse_error_or_None,
    record_or_None). A trailing partial line (no newline yet) is excluded.
    size is the true source size. max_bytes > 0 reads at most that many bytes
    past offset, so only lines that end inside the window are returned.
    """
    with open(jsonl_path, "rb") as fh:
        return _scan_fh(fh, offset, max_bytes)


def _scan_fh(fh, offset: int, max_bytes: int = 0, size: int | None = None):
    if size is None: size = os.fstat(fh.fileno()).st_size
    fh.seek(offset); blob = fh.read(max_bytes) if max_bytes > 0 else fh.read()
    complete, start = [], 0
    while (nl := blob.find(b"\n", start)) != -1:
        raw = blob[start:nl].rstrip(b"\r"); record, error = _parse_line(raw)
        complete.append((offset + start, offset + nl + 1, raw, error, record)); start = nl + 1
    return complete, size


def _parse_line(raw: bytes):
    try:
        record = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return None, f"unparseable JSON: {exc}"
    if not isinstance(record, dict):
        return None, "record is not a JSON object"
    for field in REQUIRED_FIELDS:
        if not isinstance(record.get(field), str) or not record.get(field):
            return None, f"missing required field {field!r}"
    return record, None


def _open_and_scan(jsonl_path: Path, cursor_path: Path, max_bytes: int = 0):
    try: fh = open(jsonl_path, "rb")
    except FileNotFoundError: return None
    with fh:
        st = os.fstat(fh.fileno()); fid, size = _stat_file_id(st), st.st_size
        cur = _read_json_dict(cursor_path); off = _effective_offset_for_fid(cur, fid, size=size)
        if off > size:
            return (cur, fid, off, size, None)
        complete = _scan_fh(fh, off, max_bytes, size=size)[0]
        prev_fid = cur.get("file_id")
        legacy_end = cur.get("offset", 0) if prev_fid is None else (cur.get("legacy_end", 0) if prev_fid == fid else 0)
        if max_bytes > 0 and not complete and isinstance(legacy_end, int) and not isinstance(legacy_end, bool) and off < legacy_end <= size:
            fh.seek(off)
            rem = fh.read(legacy_end - off)
            nl = rem.find(b"\n")
            if nl != -1:
                raw = rem[:nl].rstrip(b"\r")
                record, error = _parse_line(raw)
                complete = [(off, off + nl + 1, raw, error, record)]
        return (cur, fid, off, size, complete)


def check(jsonl_path, state_dir) -> int:
    """Return 0 iff every complete line in the JSONL is consumed (cursor at EOF) and none are malformed."""
    jsonl_path = Path(jsonl_path)
    state_dir = Path(state_dir)
    snap = _open_and_scan(jsonl_path, state_dir / CURSOR_FILENAME)
    if snap is None:
        print(f"task-events check: source missing: {jsonl_path}", file=sys.stderr)
        return EXIT_CHECK_PENDING
    _, _, offset, size, complete = snap
    if offset > size:
        print(f"task-events check: FAILED source shrank below cursor ({size} < {offset})", file=sys.stderr)
        return EXIT_CHECK_PENDING
    pending = len(complete)
    malformed = sum(1 for _, _, _, err, _ in complete if err)
    if pending == 0:
        print(f"task-events check: OK cursor={offset} source_bytes={size}")
        return EXIT_OK
    print(f"task-events check: PENDING lines={pending} malformed={malformed} cursor={offset} source_bytes={size}", file=sys.stderr)
    return EXIT_CHECK_PENDING


def status(jsonl_path, state_dir, now=None, stale_after_s=STALE_HEARTBEAT_SECONDS,
           lag_cap_bytes=STALE_LAG_BYTES) -> dict:
    """Read-only freshness report for the ingest. Writes nothing.

    STALE when any of: heartbeat missing or unreadable; heartbeat age > stale_after_s
    (age exactly equal to the threshold is fresh); lag (source bytes minus cursor)
    > lag_cap_bytes; cursor past the source end. A missing source is NO-SOURCE and
    not stale. Raises on an unreadable cursor file (callers fail closed).
    """
    jsonl_path = Path(jsonl_path)
    state_dir = Path(state_dir)
    now = time.time() if now is None else now
    if not jsonl_path.exists():
        return {
            "state": "NO-SOURCE", "stale": False, "source": str(jsonl_path), "source_bytes": None,
            "cursor": None, "lag_bytes": None, "heartbeat_age_s": None, "reasons": [],
            "line": f"INGEST: NO-SOURCE (no task-events source at {jsonl_path})",
        }
    st = jsonl_path.stat(); size = st.st_size
    cursor = _effective_offset_for_fid(_read_json_dict(state_dir / CURSOR_FILENAME), _stat_file_id(st), size=size)
    lag = size - cursor
    reasons = []
    if cursor > size:
        reasons.append(f"cursor {cursor} is past source end {size}")
    if lag > lag_cap_bytes:
        reasons.append(f"lag {lag} bytes exceeds cap {lag_cap_bytes}")
    heartbeat_age = None
    hb_path = state_dir / HEARTBEAT_FILENAME
    if hb_path.exists():
        try:
            heartbeat_age = int(now) - int(hb_path.read_text(encoding="utf-8").strip())
        except ValueError:
            heartbeat_age = None
    if heartbeat_age is None:
        reasons.append("heartbeat missing or unreadable")
    elif heartbeat_age > stale_after_s:
        reasons.append(f"heartbeat {heartbeat_age}s old exceeds {stale_after_s}s")
    stale = bool(reasons)
    age_text = "none" if heartbeat_age is None else str(heartbeat_age)
    # Quarantined records are dropped from the task stream, so the count is
    # surfaced here: a schema change must not read as silently clean.
    quarantined = _quarantine_count(_quarantine_path(jsonl_path))
    line = (
        f"INGEST: {'STALE' if stale else 'fresh'} cursor={cursor} source_bytes={size} "
        f"lag_bytes={lag} heartbeat_age_s={age_text} quarantined={quarantined}"
    )
    if stale:
        line += " reasons=[" + "; ".join(reasons) + "]"
    return {
        "state": "STALE" if stale else "fresh", "stale": stale, "source": str(jsonl_path),
        "source_bytes": size, "cursor": cursor, "lag_bytes": lag,
        "heartbeat_age_s": heartbeat_age, "quarantined": quarantined,
        "reasons": reasons, "line": line,
    }


def ingest(jsonl_path, state_dir, max_bytes: int = 0, max_events: int = 0) -> dict:
    """Ingest unconsumed complete lines from ``jsonl_path`` into the task stream.

    max_bytes > 0 bounds this run to the lines that end within that many bytes
    of the cursor; a later run picks up the rest. Returns a result dict with
    keys: ingested, duplicates, malformed, cursor, exit_code, and optionally error.
    """
    sdir = Path(state_dir)
    sdir.mkdir(parents=True, exist_ok=True)
    with _os_lock(sdir / "task-events-ingest.ingest", wait_s=10.0, max_attempts=500):
        return _ingest_locked(jsonl_path, sdir, max_bytes, max_events)


def _ingest_locked(jsonl_path, state_dir: Path, max_bytes: int = 0, max_events: int = 0) -> dict:
    jsonl_path = Path(jsonl_path)
    cursor_path = state_dir / CURSOR_FILENAME
    result = {"ingested": 0, "duplicates": 0, "malformed": 0, "quarantined": 0, "lifecycle": 0, "cursor": 0, "exit_code": EXIT_OK}

    snap = _open_and_scan(jsonl_path, cursor_path, max_bytes)
    if snap is None:
        return result
    cur_doc, fid, offset, size, complete = snap
    gen_path = state_dir / GENERATION_FILENAME
    gen_doc = _read_json_dict(gen_path)
    last_fid = gen_doc.get("last_file_id")
    if last_fid is not None and not isinstance(last_fid, str):
        raise ValueError("invalid generation last_file_id")
    if "generation_only_fids" in gen_doc:
        raw_gen_fids = gen_doc["generation_only_fids"]
        if not isinstance(raw_gen_fids, list) or not all(isinstance(x, str) for x in raw_gen_fids):
            raise ValueError("invalid generation_only_fids")
        gen_fids = list(raw_gen_fids)
    else:
        gen_fids = []
    prev_fid = cur_doc.get("file_id")
    known_prev_fid = prev_fid or last_fid
    # After rotation, even later batches or a lost cursor for this file must ignore
    # pre-rotation hashes. Persist the generation boundary independently of the cursor.
    generation_only = bool(
        fid and (cur_doc.get("generation_only") or fid in gen_fids or (known_prev_fid and fid != known_prev_fid))
    )
    # A bounded replay can acquire a file ID before reaching the old cursor.
    # Keep its original boundary across batches, but never across rotation.
    legacy_end = 0
    if prev_fid is None:
        legacy_end = cur_doc.get("offset", 0)
    elif prev_fid == fid:
        legacy_end = cur_doc.get("legacy_end", 0)
    if offset > size:
        result.update(
            exit_code=EXIT_FAIL_CLOSED,
            error=f"source shrank below cursor ({size} < {offset}); refusing to ingest",
            cursor=offset,
        )
        return result

    quarantine_path = _quarantine_path(jsonl_path)
    if quarantine_path.exists():
        _quarantine_locked(quarantine_path, fid, prev_fid, str(jsonl_path), [], generation_only=generation_only)
    if fid and (last_fid != fid or (generation_only and fid not in gen_fids)):
        updated_fids = list(gen_fids)
        if generation_only and fid not in updated_fids:
            updated_fids.append(fid)
        _atomic_json(gen_path, {"last_file_id": fid, "generation_only_fids": updated_fids})
    cand_quarantine = []
    api = StateAPI(resolve_db_path(state_dir, "tracker"))
    try:
        seen = {e["payload"].get("event_id") for e in api.get(STREAM)}
        seen_lifecycle = {e["payload"].get("event_id") for e in api.get(LIFECYCLE_STREAM)}
        cursor = offset
        contiguous = True
        for start, end, raw, error, record in complete:
            if max_events > 0 and result["ingested"] >= max_events:
                break
            if error:
                if end == size:
                    # Last bytes in the file and newline-terminated with no newer
                    # data: ambiguous (a slow writer may still be finishing it).
                    # Hold the cursor; do not punish the writer by quarantining.
                    result["malformed"] += 1
                    contiguous = False
                    continue
                # Bytes follow the malformed line, so it can never become valid
                # (a torn record glued to the next one). Quarantine it and move on.
                cand_quarantine.append((start, raw.decode("utf-8", errors="replace"), error))
            else:
                event_id = _event_id(raw, start, fid)
                duplicate = event_id in seen
                if not duplicate and not generation_only:
                    offset_id = _event_id(raw, start)
                    if offset_id in seen or _legacy_event_id(raw) in seen:
                        # The previous ingester used the offset key for lifecycle
                        # rows even when the task matched a raw-line hash.
                        event_id = offset_id
                        duplicate = True
                if duplicate:
                    result["duplicates"] += 1
                else:
                    payload = dict(record)
                    payload["event_id"] = event_id
                    payload["kind"] = classify_kind(record)
                    payload.setdefault("agent_type", "")
                    api.append(STREAM, EVENT_TYPE, payload, ACTOR)
                    seen.add(event_id)
                    result["ingested"] += 1
                if classify_kind(record) == "agent":
                    # Checked on duplicates too: a crash between the task append and
                    # the lifecycle append must not leave the lane without its row.
                    _append_lifecycle(api, record, event_id, seen_lifecycle, result)
            if contiguous:
                cursor = end
        if cand_quarantine:
            result["quarantined"] = _quarantine_locked(
                quarantine_path, fid, prev_fid, str(jsonl_path), cand_quarantine,
                legacy_end=legacy_end, generation_only=generation_only,
            )
        result["cursor"] = cursor
        if (cursor != cur_doc.get("offset")) or (fid != prev_fid) or ("offset" not in cur_doc):
            _write_cursor(cursor_path, cursor, str(jsonl_path), fid, legacy_end=legacy_end,
                          generation_only=generation_only)
    finally:
        api.close()

    if result["malformed"]:
        result.update(
            exit_code=EXIT_FAIL_CLOSED,
            error=f"{result['malformed']} malformed line(s) in {jsonl_path}; cursor held at {result['cursor']}",
        )
        return result

    # A clean one-shot leaves its identity only if no other consumer owns the lease.
    pid = os.getpid()
    birth = process_birth(pid)
    if not birth:
        raise OSError("cannot determine task ingest process birth")
    write_lease(state_dir, jsonl_path, pid, birth, preserve_live_holder=True)
    _write_heartbeat(state_dir)
    return result


def _write_heartbeat(state_dir: Path) -> None:
    (state_dir / HEARTBEAT_FILENAME).write_text(str(int(time.time())) + "\n", encoding="utf-8")


LEASE_FILENAME, _PROC_ROOT = "task-events-ingest.lease.json", Path("/proc")
def _norm_qpath(p) -> str:
    try: return str(Path(p).resolve())
    except OSError: return os.path.abspath(str(p))
def _stat_file_id(st):
    return f"{st.st_dev}:{st.st_ino}" if (st.st_dev or st.st_ino) else None
def _file_id(p: Path):
    try: return _stat_file_id(Path(p).stat())
    except OSError: return None
def _effective_offset_for_fid(cur: dict, cur_fid, size: int | None = None) -> int:
    if "offset" not in cur: return 0
    raw_off, fid = cur["offset"], cur.get("file_id")
    if not isinstance(raw_off, int) or isinstance(raw_off, bool) or raw_off < 0: raise ValueError("invalid cursor offset")
    if fid is not None and not isinstance(fid, str): raise ValueError("invalid cursor file_id")
    return 0 if ((fid and cur_fid and fid != cur_fid) or (not fid and cur_fid and (size is None or raw_off <= size))) else raw_off
def _effective_offset(cur: dict, qp: Path) -> int:
    return _effective_offset_for_fid(cur, _file_id(qp))
def _atomic_json(path: Path, doc: dict) -> None:
    path = Path(path); path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(doc, fh, sort_keys=True); fh.write("\n"); fh.flush(); os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        try: os.unlink(tmp)
        except OSError: pass
def _read_json_dict(path: Path) -> dict:
    try: raw = Path(path).read_bytes()
    except FileNotFoundError: return {}
    try: d = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError) as exc: raise OSError(f"corrupt state {path}: {exc}") from exc
    if not isinstance(d, dict): raise OSError(f"non-object state {path}")
    return d
def _ps_lstart(pid: int, *, exited=None):
    try:
        r = subprocess.run(
            ["ps", "-p", str(pid), "-o", "stat=", "-o", "lstart="],
            capture_output=True, encoding="utf-8", errors="replace", timeout=5,
            env={**os.environ, "LC_ALL": "C"},
        )
        lines = (r.stdout or "").strip().splitlines()
        if r.returncode != 0 or len(lines) != 1:
            return None
        state, start = lines[0].split(None, 1)
        if state.startswith("Z"):
            return exited
        datetime.strptime(start, "%a %b %d %H:%M:%S %Y")
        return start
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
def _unix_process_birth(pid: int, *, exited=None):
    try:
        txt = (_PROC_ROOT / str(pid) / "stat").read_text(encoding="utf-8", errors="replace")
        if ")" not in txt: return None
        f = txt.rsplit(")", 1)[1].split()
        if f and f[0] in ("Z", "X", "x"): return exited
        return f[19] if len(f) > 19 else None
    except OSError: return _ps_lstart(pid, exited=exited)
_WIN_K32 = None
def _win_k32():
    global _WIN_K32
    if _WIN_K32 is None:
        from ctypes import wintypes
        k32, pft = ctypes.WinDLL("kernel32", use_last_error=True), ctypes.POINTER(wintypes.FILETIME)
        k32.OpenProcess.argtypes, k32.OpenProcess.restype = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD], wintypes.HANDLE; k32.GetExitCodeProcess.argtypes, k32.GetExitCodeProcess.restype = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)], wintypes.BOOL
        k32.GetProcessTimes.argtypes, k32.GetProcessTimes.restype = [wintypes.HANDLE, pft, pft, pft, pft], wintypes.BOOL; k32.TerminateProcess.argtypes, k32.TerminateProcess.restype = [wintypes.HANDLE, wintypes.UINT], wintypes.BOOL; k32.CloseHandle.argtypes, k32.CloseHandle.restype = [wintypes.HANDLE], wintypes.BOOL
        _WIN_K32 = k32
    return _WIN_K32
def _win_handle_birth(k32, h):
    from ctypes import wintypes
    code, ts = wintypes.DWORD(), [wintypes.FILETIME() for _ in range(4)]
    if not k32.GetExitCodeProcess(h, ctypes.byref(code)): return None
    if code.value != 259: return ""
    return str((ts[0].dwHighDateTime << 32) | ts[0].dwLowDateTime) if k32.GetProcessTimes(h, *(ctypes.byref(t) for t in ts)) else None
def process_birth(pid: int):
    """Return a birth token, '' for confirmed exit, or None for an unknown birth."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0: return None
    if os.name == "nt":
        k32 = _win_k32(); h = k32.OpenProcess(0x1000, False, pid)
        if not h: return "" if ctypes.get_last_error() == 87 else None  # ERROR_INVALID_PARAMETER: no such PID
        try: return _win_handle_birth(k32, h)
        finally: k32.CloseHandle(h)
    cur = _unix_process_birth(pid, exited="")
    if cur is None:
        # Missing ps output alone cannot prove absence. Signal 0 only probes on POSIX.
        try: os.kill(pid, 0)
        except ProcessLookupError: return ""
        except (OSError, OverflowError): pass
    return cur
def process_alive(pid, birth, *, unknown: bool | None = False) -> bool | None:
    """Pass unknown=None to distinguish an indeterminate lookup from a dead holder."""
    if not birth or str(birth).startswith("posix:"): return False
    try: cur = process_birth(pid)
    except ProcessLookupError: return False
    except (OSError, subprocess.SubprocessError):
        if unknown is False: raise
        return unknown
    return unknown if cur is None else str(cur) == str(birth)
def terminate_verified(pid, birth) -> bool:
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0 or pid == os.getpid() or not birth or str(birth).startswith("posix:"): return False
    if os.name == "nt":
        k32 = _win_k32(); h = k32.OpenProcess(0x1001, False, pid)
        if not h: return False
        try: return bool(_win_handle_birth(k32, h) == str(birth) and k32.TerminateProcess(h, 1))
        finally: k32.CloseHandle(h)
    sig = getattr(signal, "SIGKILL", 9)
    if not (callable(getattr(os, "pidfd_open", None)) and callable(getattr(signal, "pidfd_send_signal", None))): return False
    try: pfd = os.pidfd_open(pid, 0)
    except OSError: return False
    try:
        if _unix_process_birth(pid) != str(birth): return False
        signal.pidfd_send_signal(pfd, sig); return True
    except OSError: return False
    finally: os.close(pfd)
@contextmanager
def _os_lock(path: Path, wait_s: float = 5.0, max_attempts: int = 250, *, suffix: str = ".lock"):
    lf = Path(path).with_name(Path(path).name + suffix)
    lf.parent.mkdir(parents=True, exist_ok=True)
    fd, locked = os.open(str(lf), os.O_CREAT | os.O_RDWR, 0o600), False
    try:
        deadline, limit = time.monotonic() + max(0.0, float(wait_s)), max(1, int(max_attempts))
        for attempt in range(limit):
            try:
                if os.name == "nt": import msvcrt; os.lseek(fd, 0, os.SEEK_SET); msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else: import fcntl; fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True; break
            except OSError:
                if attempt + 1 >= limit or time.monotonic() >= deadline: raise OSError(f"lock busy: {lf}") from None
                time.sleep(0.02)
        yield
    finally:
        try:
            if locked:
                if os.name == "nt": import msvcrt; os.lseek(fd, 0, os.SEEK_SET); msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                else: import fcntl; fcntl.flock(fd, fcntl.LOCK_UN)
        finally: os.close(fd)
def read_lease(state_dir) -> dict: return _read_json_dict(Path(state_dir) / LEASE_FILENAME)
def write_lease(state_dir, jsonl_path, pid: int, birth, armed_at=None, reclaimed_from=None,
                *, preserve_live_holder=False) -> dict:
    t, sdir = (time.time() if armed_at is None else float(armed_at)), Path(state_dir)
    with _os_lock(sdir / LEASE_FILENAME, wait_s=5.0, max_attempts=250):
        prev = read_lease(sdir)
        if (preserve_live_holder and prev.get("pid") != pid
                and _lease_failure(prev, jsonl_path, time.time(), preserve_unknown=True) is None):
            return prev
        gen = int(prev.get("generation", 0) or 0) + (0 if prev.get("pid") == pid and str(prev.get("birth")) == str(birth) and not prev.get("released") else 1)
        doc = {"holder_id": f"{socket.gethostname()}:{pid}:{birth}:{uuid.uuid4().hex[:8]}", "pid": int(pid), "birth": str(birth), "queue_path": _norm_qpath(jsonl_path),
               "acquired_at": t, "armed_at": t, "expires_at": t + 14400.0, "generation": gen, "reclaimed_from": reclaimed_from or prev.get("reclaimed_from"), "released": False}
        _atomic_json(sdir / LEASE_FILENAME, doc); return doc
def _queue_snap(jsonl_path: Path):
    try:
        with Path(jsonl_path).open("rb") as fh:
            st = os.fstat(fh.fileno()); size = pos = fh.seek(0, os.SEEK_END); fid = _stat_file_id(st)
            while pos > 0:
                step = min(65536, pos); pos -= step; fh.seek(pos); idx = fh.read(step).rfind(b"\n")
                if idx >= 0: return pos + idx + 1, size, fid, st.st_mtime, True
            return 0, size, fid, st.st_mtime, True
    except FileNotFoundError: return 0, 0, None, None, False
def _queue_bounds(jsonl_path: Path) -> tuple[int, int]: return _queue_snap(jsonl_path)[:2]
def _complete_bytes(jsonl_path: Path) -> int: return _queue_snap(jsonl_path)[0]
def _live(alive: bool, status: str, pid, lag, reason: str, hid=None) -> dict:
    return {"alive": alive, "status": status, "pid": pid, "lag_bytes": lag, "reason": reason, "holder_id": hid}
MAX_CLOCK_SKEW_S = 5.0
def _ts_num(v, max_ts=None) -> float:
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v < 0: raise ValueError("invalid timestamp")
    f = float(v)
    if max_ts is not None and f > max_ts: raise ValueError("future timestamp")
    return f
def _lease_failure(lease, qp, now, lag=None, *, preserve_unknown=False) -> dict | None:
    """Check ownership independently of queue progress and backlog tracking."""
    hid = lease.get("holder_id")
    if not lease.get("pid") or not lease.get("birth"): return _live(False, "DEAD", None, lag, "no_lease")
    if lease.get("released"): return _live(False, "DEAD", lease["pid"], lag, "lease_released", hid)
    try: exp = _ts_num(lease["expires_at"])
    except (KeyError, ValueError, TypeError): return _live(False, "ERROR", lease["pid"], lag, "invalid_lease:expires_at", hid)
    if exp <= now: return _live(False, "DEAD", lease["pid"], lag, "lease_expired", hid)
    alive = process_alive(lease["pid"], lease["birth"], unknown=True if preserve_unknown else None)
    if alive is None:
        return _live(False, "ERROR", lease["pid"], lag, "process_birth_indeterminate", hid)
    if not alive: return _live(False, "DEAD", lease["pid"], lag, "process_dead", hid)
    lqp = lease.get("queue_path")
    if not isinstance(lqp, str) or not lqp.strip() or "\x00" in lqp: return _live(False, "ERROR", lease["pid"], lag, "invalid_lease:queue_path", hid)
    try: same_q = _norm_qpath(lqp) == _norm_qpath(qp)
    except (OSError, ValueError): return _live(False, "ERROR", lease["pid"], lag, "invalid_lease:queue_path", hid)
    if not same_q: return _live(False, "DEAD", lease["pid"], lag, "queue_mismatch", hid)
    return None

def consumer_liveness(jsonl_path, state_dir, sla_s: float = 30.0) -> dict:
    sdir, qp, now = Path(state_dir), Path(jsonl_path), time.time(); cur_p = sdir / CURSOR_FILENAME
    try:
        cur, lease = _read_json_dict(cur_p), read_lease(sdir)
        tot, fsz, cur_fid, q_mtime, q_exists = _queue_snap(qp); off = _effective_offset_for_fid(cur, cur_fid, size=tot)
        lag, torn = (None if off > tot else tot - off), max(0, fsz - tot)
    except (OSError, ValueError, TypeError) as exc: return _live(False, "ERROR", None, None, f"unhealthy_state:{type(exc).__name__}")
    failure = _lease_failure(lease, qp, now, lag)
    if failure is not None:
        return failure
    hid = lease.get("holder_id")
    if off > tot: return _live(False, "ERROR", lease["pid"], None, "cursor_past_eof", hid)
    if not q_exists: return _live(False, "ERROR", lease["pid"], None, "queue_missing", hid)
    bp, max_ts = sdir / "task-events-ingest.backlog.json", now + MAX_CLOCK_SKEW_S
    try:
        cur_ts = _ts_num(cur["updated_at"], max_ts) if "updated_at" in cur else 0.0
        if "armed_at" in lease:
            _ts_num(lease["armed_at"], max_ts)
    except (ValueError, TypeError) as exc: return _live(False, "ERROR", lease["pid"], lag or torn, f"invalid_state:{type(exc).__name__}", hid)
    if lag == 0 and torn == 0:
        try: bp.unlink(missing_ok=True)
        except OSError as exc: return _live(False, "ERROR", lease["pid"], 0, f"backlog_unlink:{type(exc).__name__}", hid)
        return _live(True, "ALIVE", lease["pid"], 0, "armed_zero_lag", hid)
    key = f"lag:{_norm_qpath(qp)}:{cur_fid}:{off}" if lag > 0 else f"torn:{_norm_qpath(qp)}:{cur_fid}:{tot}:{fsz}"
    try:
        b = _read_json_dict(bp)
        if "key" in b and not isinstance(b["key"], str): raise ValueError("invalid backlog key")
        bps = _ts_num(b["pending_since"], max_ts) if "pending_since" in b else None
        ps = bps if (b.get("key") == key and bps is not None) else (min(now, q_mtime) if q_mtime is not None else now)
        if b.get("key") != key or bps is None: _atomic_json(bp, {"key": key, "pending_since": ps})
    except (OSError, ValueError, TypeError) as exc: return _live(False, "ERROR", lease["pid"], lag or torn, f"backlog_state:{type(exc).__name__}", hid)
    # A clean ingest can renew the lease without advancing the cursor.
    ok = now - max(ps, cur_ts) <= sla_s
    if lag == 0: return _live(ok, "ALIVE" if ok else "ERROR", lease["pid"], 0 if ok else torn, "partial_tail_within_sla" if ok else "torn_tail_stalled", hid)
    return _live(ok, "ALIVE" if ok else "STALE", lease["pid"], lag, "draining_within_sla" if ok else "lag_sla_exceeded", hid)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Ingest task-events.jsonl into the state store task stream.", allow_abbrev=False)
    parser.add_argument("--jsonl", default=DEFAULT_JSONL, help="path to task-events.jsonl")
    parser.add_argument("--state-dir", default=None, help="state directory (default: AESOP_STATE_ROOT or ./state)")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="assert cursor == EOF; no writes")
    mode.add_argument("--status", action="store_true", help="print the INGEST freshness line; exit 1 when STALE; no writes")
    mode.add_argument("--liveness", action="store_true", help="print timerless consumer liveness JSON and exit")
    parser.add_argument("--max-bytes", type=int, default=0, help="bound this run to N bytes of JSONL (0 = unbounded)")
    args = parser.parse_args(argv)
    if args.max_bytes < 0:
        print("task-events ingest: --max-bytes must be >= 0", file=sys.stderr)
        return EXIT_USAGE

    state_dir = args.state_dir or os.environ.get("AESOP_STATE_ROOT") or str(REPO_ROOT / "state")
    if args.liveness:
        info = consumer_liveness(args.jsonl, state_dir)
        print(json.dumps(info, sort_keys=True), flush=True)
        return EXIT_FAIL_CLOSED if info.get("status") == "ERROR" else (EXIT_OK if info["alive"] else EXIT_CHECK_PENDING)
    if args.check:
        try:
            return check(args.jsonl, state_dir)
        except Exception as exc:
            print(f"task-events check: FAILED: internal error: {exc}", file=sys.stderr)
            return EXIT_CHECK_PENDING

    if args.status:
        try:
            st = status(args.jsonl, state_dir)
        except Exception as exc:
            print(f"INGEST: STALE (status unreadable: {exc})")
            return EXIT_CHECK_PENDING
        print(st["line"])
        return EXIT_CHECK_PENDING if st["stale"] else EXIT_OK

    try:
        result = ingest(args.jsonl, state_dir, args.max_bytes)
    except Exception as exc:  # fail closed: any internal error is a reported failure
        print(f"task-events ingest: FAILED: internal error: {exc}", file=sys.stderr)
        return EXIT_FAIL_CLOSED
    print(
        f"task-events ingest: ingested={result['ingested']} duplicates={result['duplicates']} "
        f"malformed={result['malformed']} quarantined={result['quarantined']} cursor={result['cursor']}"
    )
    if result.get("error"):
        print(f"task-events ingest: FAILED: {result['error']}", file=sys.stderr)
    return result["exit_code"]


if __name__ == "__main__":
    sys.exit(main())
