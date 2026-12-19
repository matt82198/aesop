"""Store: one project's append-only event log under <path>/events/YYYY-MM-DD.jsonl.

Schema 2 (new stores): one hash chain across the whole store. Each line's prev is the
sha256 of the previous line's bytes (no trailing newline), across day-file boundaries,
and seq counts store-wide. The first event has prev "".

Schema 1 (frozen legacy v1 stores): every day file restarts the chain at
prev "". Verified under those rules only.

Append lock (full rules; tools/CLAUDE.md carries the summary):
- Store.append runs read-tail, line append and head update under <store>/.append.lock, an OS
  advisory lock on a never-deleted sidecar (msvcrt.locking on Windows, fcntl.flock elsewhere).
  It retries up to 60s, then raises StoreError having written nothing. There is no pid or age
  rule: a crashed holder frees the lock at exit. Local disks only; network filesystems are not
  supported.
- Store.__init__ reads store.json under the same append lock. One deadline is taken at entry
  for the lock wait and the read together: total at most LOCK_TIMEOUT_SECONDS, then StoreError
  with the total elapsed time. A lock-timeout message says whether the holder is another thread
  of the same process.
- Same-thread re-entry of _append_lock raises at once. The constructor reads under a section its
  own thread already holds.
- The sidecar is read unlocked (short UNLOCKED_READ_SECONDS retry, Store.locked False) only on
  positive evidence that no writer can exist: EROFS, a read-only sidecar (os.access W_OK False:
  mode bits, or the Windows read-only attribute), or on POSIX an unwritable store directory
  (_proves_unwritable).
- Any other PermissionError, including a Windows sharing violation (winerror 32/33), is a busy
  lock file. It is retried until the shared deadline, then StoreError ("a busy lock file is
  retried, not skipped"), never an unlocked store. Other open errors raise.
- A store.json that is not a JSON object raises StoreError.
- _replace_with_retry keeps REPLACE_RETRIES=5 for the head replace. A replace races only locked
  writers and unlocked claims.py/watch.py readers.
- Tests: tests/test_event_store_append_lock.py (StoreInitLockTest, ConstructorDeadlineTest,
  ReentryTest, ReadOnlyFallbackTest, MetaShapeTest).
"""
import contextlib
import errno
import hashlib
import json
import os
import re
import threading
import time
from pathlib import Path

DAY_FILE = re.compile(r"^\d{4}-\d{2}-\d{2}\.jsonl$")
V2_KEYS = ("v", "ts", "seq", "kind", "actor", "session", "text", "refs", "prev")

# Append lock: an OS advisory lock on an open handle of a sidecar file in the store root
# (msvcrt.locking on Windows, fcntl.flock elsewhere). The file is never deleted or replaced
# and its content is never read: the operating system drops the lock when the holder
# exits or crashes, and a live holder is never judged stale. Local disks only; network
# filesystems do not give these locks reliable semantics. The wait limit is 60s: eight
# processes appending 50 events each serialize to about 14s on Windows (15 ms timer
# granularity bounds each handoff), so a shorter limit times out healthy waiters.
LOCK_NAME = ".append.lock"
UNCERTAIN_MARKER = ".append-uncertain"
RECOVERY_MARKER = ".recovery-sync-pending"
INFLIGHT_RE = re.compile(r"^inflight:([0-9]{4}-[0-9]{2}-[0-9]{2}\.jsonl):([1-9][0-9]{0,18})$")
LOCK_TIMEOUT_SECONDS = 60.0
LOCK_POLL_SECONDS = 0.01

# store.json head replace: on Windows os.replace raises PermissionError while another process
# holds store.json open (a reader). The line is already appended when this happens, so the head
# write is retried a few times under the held lock before the error reaches the caller.
REPLACE_RETRIES = 5
REPLACE_RETRY_SECONDS = 0.1
# Budget for the unlocked store.json read used when the store cannot be locked (read-only
# location or sidecar). No writer can exist there, so only the old short retry is kept.
UNLOCKED_READ_SECONDS = REPLACE_RETRIES * REPLACE_RETRY_SECONDS

# (resolved lock path, thread ident) for every append-lock section this process holds now.
# Used to refuse same-thread re-entry at once instead of waiting on ourselves.
_HELD_LOCKS = set()


def _replace_with_retry(src, dst):
    """os.replace that retries PermissionError (REPLACE_RETRIES attempts, short sleep between)."""
    for attempt in range(1, REPLACE_RETRIES + 1):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt == REPLACE_RETRIES:
                raise
            time.sleep(REPLACE_RETRY_SECONDS)


def _read_meta_with_retry(meta_path, started=None, limit=None):
    """Read store.json UTF-8 text, retrying transient Windows PermissionError during os.replace.

    The retry stops at started + limit (a monotonic deadline the caller shares with any lock
    wait it already did, so the total is bounded once). Then StoreError names the path and
    the total elapsed time since started. It never returns empty or stale text.
    """
    if started is None:
        started = time.monotonic()
    if limit is None:
        limit = LOCK_TIMEOUT_SECONDS
    while True:
        try:
            return meta_path.read_text(encoding="utf-8")
        except PermissionError as exc:
            elapsed = time.monotonic() - started
            if elapsed >= limit:
                raise StoreError("cannot read %s after %.1fs (PermissionError): %s"
                                 % (meta_path, elapsed, exc)) from exc
            time.sleep(min(REPLACE_RETRY_SECONDS, limit - elapsed))


class StoreError(Exception):
    """Raised for an unusable store or a refused append."""


class HeadWriteError(StoreError, OSError):
    """store.json head update failed after the event line was already appended.

    Also an OSError so callers that handled the raw head failure keep working; the
    message says the event is durable and must not be retried.
    """


class HeadPermissionError(HeadWriteError, PermissionError):
    """HeadWriteError for a PermissionError (the Windows reader-holds-file case)."""


class AppendSyncError(StoreError, OSError):
    """Event bytes were written before flush/fsync failed; commit state is uncertain."""


def _unlink_with_retry(path):
    for attempt in range(1, REPLACE_RETRIES + 1):
        try: path.unlink(); return
        except FileNotFoundError: return
        except PermissionError:
            if attempt == REPLACE_RETRIES: raise
            time.sleep(REPLACE_RETRY_SECONDS)


def line_sha(line_bytes):
    return hashlib.sha256(line_bytes).hexdigest()


def encode_event(event):
    return json.dumps(event, sort_keys=True, ensure_ascii=False,
                      separators=(",", ":")).encode("utf-8")


def _try_lock(fd):
    """Take the OS lock on the open handle without blocking. True when held."""
    if os.name == "nt":
        import msvcrt
        os.lseek(fd, 0, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError:
            return False
        return True
    import fcntl
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


def _unlock(fd):
    """Drop the OS lock; closing the handle drops it anyway."""
    if os.name == "nt":
        import msvcrt
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        import fcntl
        fcntl.flock(fd, fcntl.LOCK_UN)


def _open_lock_fd(lock):
    """Open the sidecar read-write, creating it. A seam: tests simulate read-only locations."""
    return os.open(str(lock), os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o666)


def _proves_unwritable(lock, exc):
    """True only on positive evidence that no writer can open this sidecar through this path.

    Evidence, checked only after the open failed: EROFS (read-only filesystem); or the sidecar
    exists and is marked read-only (os.access W_OK is False: mode bits on POSIX, the read-only
    file attribute on Windows); or, on POSIX only, the store directory is not writable. Windows
    directory permissions are not reflected in os.access, so the directory test is not used
    there. Any other PermissionError, including a sharing violation (winerror 32 or 33), is
    NOT evidence: it is a busy lock file and the caller retries it.
    """
    if getattr(exc, "errno", None) == errno.EROFS:
        return True
    if not isinstance(exc, PermissionError):
        return False
    try:
        if lock.exists() and not os.access(str(lock), os.W_OK):
            return True
        if os.name != "nt" and not os.access(str(lock.parent), os.W_OK | os.X_OK):
            return True
    except OSError:
        return False
    return False


def _holder_note(key):
    """Who holds the lock, as far as this process can tell (for timeout messages)."""
    path, me = key
    others = sorted(t for p, t in list(_HELD_LOCKS) if p == path and t != me)
    if others:
        return ("held by another thread of this process (thread id %s)"
                % ", ".join(str(t) for t in others))
    return "no thread of this process holds it; another process does"


def _lock_key(store_root):
    return (str((Path(store_root) / LOCK_NAME).resolve()), threading.get_ident())


@contextlib.contextmanager
def _append_lock(store_root, started=None, limit=None, allow_unlocked=False):
    """Exclusive lock over the store's read-tail / append / head-update section.

    Waits until started + limit (default: LOCK_TIMEOUT_SECONDS from now), then raises
    StoreError having written nothing: an append never proceeds unlocked. Released on any
    exit, including an exception or KeyboardInterrupt; a crashed holder releases at exit.

    Same-thread re-entry: if this thread already holds this store's section, a plain caller
    is refused at once (it would only wait on itself). With allow_unlocked=True (the
    constructor's read), the read happens under the section already held and yields True.

    With allow_unlocked=True, the sidecar may be opened unlocked (yields False) only when
    _proves_unwritable finds positive evidence that no writer can use it (EROFS, a read-only
    sidecar, or on POSIX an unwritable directory). Any other PermissionError, including a
    sharing violation on Windows, is a busy lock file: it is retried until the shared deadline,
    then StoreError is raised. A busy lock never yields False. Other open errors are raised.
    """
    lock = Path(store_root) / LOCK_NAME
    key = _lock_key(store_root)
    if key in _HELD_LOCKS:
        if allow_unlocked:
            yield True
            return
        raise StoreError("append lock %s is already held by this thread; refusing to wait on "
                         "itself" % lock)
    if started is None:
        started = time.monotonic()
    if limit is None:
        limit = LOCK_TIMEOUT_SECONDS
    deadline = started + limit
    fd = None
    while fd is None:
        try:
            fd = _open_lock_fd(lock)
        except OSError as exc:
            if allow_unlocked and _proves_unwritable(lock, exc):
                yield False
                return
            if not isinstance(exc, PermissionError):
                raise
            if time.monotonic() >= deadline:
                raise StoreError("cannot open append lock %s after %.1fs: %s (a busy lock file "
                                 "is retried, not skipped)"
                                 % (lock, time.monotonic() - started, exc))
            time.sleep(LOCK_POLL_SECONDS)  # sleep-ok: busy lock file, bounded by the deadline
    try:
        while not _try_lock(fd):
            if time.monotonic() >= deadline:
                raise StoreError("timed out after %.1fs waiting for append lock %s: %s"
                                 % (time.monotonic() - started, lock, _holder_note(key)))
            time.sleep(LOCK_POLL_SECONDS)  # sleep-ok: lock poll, bounded by the deadline
        _HELD_LOCKS.add(key)
        try:
            yield True
        finally:
            _HELD_LOCKS.discard(key)
            with contextlib.suppress(OSError):
                _unlock(fd)
    finally:
        os.close(fd)


class Store:
    def __init__(self, path):
        self.path = Path(path)
        self.events_dir = self.path / "events"
        self.read_only = False
        # True when store.json was read under the append lock; False when the store could not
        # be locked (read-only location or sidecar) or is a v1 layout with no store.json.
        self.locked = False
        self._meta = {}
        meta_path = self.path / "store.json"
        if not meta_path.exists() and self._is_v1_layout():
            # Legacy v1 log: day files with no store.json. Schema 1 is implied by the
            # layout and the project is the directory name. Opened read-only.
            self.project = self.path.name
            self.schema = 1
            self.read_only = True
            return
        # store.json is replaced under the append lock, so the read takes the same lock and
        # cannot observe a replace in flight (the old lock-free read failed in the 8-process
        # race, CI run 45652771221). One deadline, taken here at entry, bounds the lock wait
        # AND the read together: the constructor returns or raises within LOCK_TIMEOUT_SECONDS
        # in total. A store whose sidecar sits on a read-only location or is read-only has no
        # possible writer; it is read unlocked with the short retry and self.locked is False.
        started = time.monotonic()
        try:
            with _append_lock(self.path, started=started, allow_unlocked=True) as held:
                self.locked = held
                if held:
                    text = _read_meta_with_retry(meta_path, started, LOCK_TIMEOUT_SECONDS)
                else:
                    text = _read_meta_with_retry(meta_path, started, UNLOCKED_READ_SECONDS)
            meta = json.loads(text)
        except (OSError, ValueError) as exc:
            raise StoreError("cannot read %s: %s" % (meta_path, exc))
        if not isinstance(meta, dict):
            raise StoreError("%s must hold a JSON object, found a JSON %s"
                             % (meta_path, type(meta).__name__))
        self._meta = meta
        self.project = meta.get("project")
        self.schema = meta.get("schema")
        if not self.project or self.schema not in (1, 2):
            raise StoreError("%s needs project and schema 1|2" % meta_path)

    def _is_v1_layout(self):
        """True when the first event of the first non-empty day file has no 'v' key."""
        for f in self.day_files():
            for raw in self._lines(f):
                try:
                    ev = json.loads(raw.decode("utf-8"))
                except ValueError:
                    return False
                return isinstance(ev, dict) and "v" not in ev
        return False

    def day_files(self):
        if not self.events_dir.is_dir():
            return []
        return sorted(p for p in self.events_dir.iterdir() if DAY_FILE.match(p.name))

    @staticmethod
    def _lines(path):
        return [x for x in path.read_bytes().split(b"\n") if x]

    @staticmethod
    def _framed_lines(path):
        data = path.read_bytes()
        if not data: return [], False
        parts = data.split(b"\n")
        return (parts[:-1], False) if data.endswith(b"\n") else (parts, True)

    @staticmethod
    def _parse_record(raw, fname, lno, suffix=""):
        if not raw.strip() or b"\r" in raw: raise StoreError("invalid record framing in %s:%d%s" % (fname, lno, suffix))
        try: obj = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc: raise StoreError("torn or unparseable line in %s:%d (%s)%s" % (fname, lno, exc, suffix))
        if not isinstance(obj, dict): raise StoreError("non-object JSON record in %s:%d%s" % (fname, lno, suffix))
        return obj

    def _scan_v2_chain(self, files, suffix=""):
        prev_raw = last_raw = last_ev = tail_file = None; expected_seq = tail_lno = 0; tail_unterminated = False
        for idx, f in enumerate(files):
            lines, unterminated = self._framed_lines(f)
            for lno, raw in enumerate(lines, 1):
                obj = self._parse_record(raw, f.name, lno, suffix); expected_seq += 1
                v, seq, want = obj.get("v"), obj.get("seq"), ("" if last_raw is None else line_sha(last_raw))
                if type(v) is not int or v != 2 or type(seq) is not int or seq != expected_seq or obj.get("prev") != want:
                    raise StoreError("broken chain at %s:%d%s" % (f.name, lno, suffix))
                prev_raw, last_raw, last_ev = last_raw, raw, obj
            if unterminated and idx != len(files) - 1: raise StoreError("missing trailing newline in %s%s" % (f.name, suffix))
            if lines: tail_file, tail_lno, tail_unterminated = f, len(lines), unterminated
        return prev_raw, last_raw, last_ev, tail_file, tail_lno, expected_seq, tail_unterminated

    def _uncertain_marker(self, state=None, pending_text=None):
        """Check for active uncertain marker; serialize inflight reads with _append_lock."""
        uc = lambda: UNCERTAIN_MARKER if (self.path / UNCERTAIN_MARKER).exists() else ""
        if uc(): return UNCERTAIN_MARKER
        if pending_text is None:
            try: pending_text = (self.path / RECOVERY_MARKER).read_text(encoding="utf-8", errors="replace")
            except FileNotFoundError: return uc()
            except PermissionError: pending_text = "inflight:"  # transient sharing violation: retry under the lock
            except OSError: return RECOVERY_MARKER
        if not pending_text.startswith("inflight:"): return uc()
        if state is None:
            try:
                with _append_lock(self.path, allow_unlocked=True):
                    if uc(): return UNCERTAIN_MARKER
                    try: pending_text = (self.path / RECOVERY_MARKER).read_text(encoding="utf-8", errors="replace")
                    except FileNotFoundError: return uc()
                    if not pending_text.startswith("inflight:"): return uc()
                    meta = json.loads(_read_meta_with_retry(self.path / "store.json", limit=UNLOCKED_READ_SECONDS))
                    if not isinstance(meta, dict): return RECOVERY_MARKER
                    _, last_raw, _, tail_file, _, expected_seq, tail_unterminated = self._scan_v2_chain(self.day_files())
            except (OSError, ValueError, StoreError): return RECOVERY_MARKER
            head = meta.get("head")
            head_ok = (head is None) if last_raw is None else (_is_sha256(head) and head == line_sha(last_raw))
            state = (expected_seq, tail_unterminated, head_ok, tail_file.name if tail_file else None)
        m = INFLIGHT_RE.match(pending_text.strip())
        if not m or self.schema != 2: return RECOVERY_MARKER
        day_name, attempt_seq = m.group(1), int(m.group(2))
        expected_seq, tail_unterminated, head_ok, tail_name = state
        if not tail_unterminated and head_ok and (
                (attempt_seq == expected_seq + 1 and (tail_name is None or day_name >= tail_name))
                or (attempt_seq == expected_seq and expected_seq > 0 and tail_name == day_name)): return uc()
        return RECOVERY_MARKER

    def load(self):
        """All events in file order, parsed. Refuses framing errors."""
        if (uncertain := self._uncertain_marker()): raise StoreError("uncertain append in %s (%s present)" % (self.path, uncertain))
        out = []
        for f in self.day_files():
            lines, unterminated = self._framed_lines(f)
            if unterminated: raise StoreError("missing trailing newline in %s" % f.name)
            for n, raw in enumerate(lines, 1): out.append(self._parse_record(raw, f.name, n))
        if (uncertain := self._uncertain_marker()): raise StoreError("uncertain append in %s (%s present)" % (self.path, uncertain))
        return out

    def _prepare_tail_under_lock(self, files):
        """Validate full v2 chain under _append_lock, recover head-proven LF, sync durability."""
        self.__dict__.pop("_locked_meta", None)
        ref = "; append refused, nothing written"; u_err = "previous append left uncertain durability (%s)" + ref
        pending_marker = self.path / RECOVERY_MARKER
        if (self.path / UNCERTAIN_MARKER).exists(): raise StoreError(u_err % UNCERTAIN_MARKER)
        try: pending_text = pending_marker.read_text(encoding="utf-8", errors="replace")
        except FileNotFoundError: pending_text = None
        except OSError as exc: raise StoreError(u_err % RECOVERY_MARKER) from exc
        is_inflight = pending_text is not None and pending_text.startswith("inflight:")
        meta_path = self.path / "store.json"
        try: meta = json.loads(_read_meta_with_retry(meta_path))
        except (OSError, ValueError) as exc: raise StoreError("cannot read %s: %s" % (meta_path, exc))
        if not isinstance(meta, dict): raise StoreError("%s must hold a JSON object" % meta_path)
        head = meta.get("head")
        try: prev_raw, last_raw, last_ev, tail_file, tail_lno, expected_seq, tail_unterminated = self._scan_v2_chain(files, ref)
        except StoreError as exc:
            if is_inflight: raise StoreError(u_err % ("%s: %s" % (RECOVERY_MARKER, exc))) from exc
            raise
        tail_sha = line_sha(last_raw) if last_raw is not None else None
        head_exact = (head is None) if last_raw is None else (_is_sha256(head) and head == tail_sha)
        if is_inflight:
            if (uncertain := self._uncertain_marker((expected_seq, tail_unterminated, head_exact, tail_file.name if tail_file else None), pending_text)):
                raise StoreError(u_err % uncertain)
            _unlink_with_retry(pending_marker); pending_text = None
        if last_raw is None:
            if head is not None: raise StoreError("store.json head does not match empty store" + ref)
            if pending_text is not None: _unlink_with_retry(pending_marker)
            return None, 0, dict(meta)
        try: canon_last = encode_event(last_ev)
        except (UnicodeEncodeError, TypeError, ValueError) as exc:
            raise StoreError("cannot canonicalize tail %s:%d (%s)%s" % (tail_file.name, tail_lno, exc, ref)) from exc
        tail_ok = (canon_last == last_raw and tuple(last_ev) == tuple(sorted(V2_KEYS)) and type(last_ev["v"]) is int and last_ev["v"] == 2
                   and type(last_ev["seq"]) is int and isinstance(last_ev["refs"], dict)
                   and all(isinstance(last_ev[k], str) for k in ("ts", "kind", "actor", "session", "text", "prev")) and last_ev["ts"][:10] == tail_file.stem)
        crash_behind = False
        if tail_unterminated:
            if not (tail_file == files[-1] and head_exact and tail_ok): raise StoreError("unterminated ambiguous tail in %s%s" % (tail_file.name, ref))
        else:
            crash_behind = tail_ok and ((prev_raw is None and head is None and expected_seq == 1)
                                        or (prev_raw is not None and _is_sha256(head) and head == line_sha(prev_raw)))
            if not (head_exact or crash_behind): raise StoreError("store.json head does not match tail in %s%s" % (tail_file.name, ref))
        tail_synced = False
        if tail_unterminated:
            pending_marker.write_text(tail_file.name, encoding="utf-8")
            with open(tail_file, "ab") as rfh: rfh.write(b"\n"); rfh.flush(); os.fsync(rfh.fileno())
            _unlink_with_retry(pending_marker); tail_synced = True
        elif pending_text is not None:
            p_name = pending_text.strip(); p_file = (self.events_dir / p_name) if (p_name and DAY_FILE.match(p_name)) else tail_file
            if p_file is not None and p_file.exists():
                with open(p_file, "ab") as pfh: os.fsync(pfh.fileno())
            _unlink_with_retry(pending_marker); tail_synced = (p_file == tail_file)
        if tail_file is not None and crash_behind and not tail_synced:
            with open(tail_file, "ab") as pfh: os.fsync(pfh.fileno())
        if crash_behind:
            self._locked_meta = dict(meta)
            try: self._write_head(tail_sha)
            except (OSError, StoreError) as exc:
                self.__dict__.pop("_locked_meta", None)
                raise StoreError("cannot repair stale store.json head before append; nothing written: %s" % exc) from exc
            meta = dict(self._meta)
        return last_raw, expected_seq, dict(meta)

    def _tail(self):
        """(last line bytes, last seq) across the store, or (None, 0)."""
        for f in reversed(self.day_files()):
            lines = self._lines(f)
            if lines:
                try:
                    seq = json.loads(lines[-1].decode("utf-8"))["seq"]
                except (UnicodeDecodeError, ValueError) as exc:
                    raise StoreError("torn or unparseable last line in %s (%s); append "
                                     "refused, nothing written" % (f.name, exc))
                return lines[-1], seq
        return None, 0

    def append(self, kind, actor, text, session="", refs=None, ts=None):
        if self.read_only:
            raise StoreError("store %s at %s has no store.json (v1 log, read-only); "
                             "appends refused" % (self.project, self.path))
        if self.schema != 2:
            raise StoreError("store %s is schema %s; only schema 2 accepts appends"
                             % (self.project, self.schema))
        ts = ts or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        day = ts[:10]
        self.events_dir.mkdir(parents=True, exist_ok=True)
        # The lock covers read-tail, line append and head update together, so two
        # processes can never read the same tail and write the same seq and prev.
        with _append_lock(self.path):
            files = self.day_files()
            if files and day < files[-1].stem:
                raise StoreError("ts %s is older than latest day file %s"
                                 % (ts, files[-1].name))
            target = self.events_dir / (day + ".jsonl")
            last, seq, meta = self._prepare_tail_under_lock(files)
            event = {"v": 2, "ts": ts, "seq": seq + 1, "kind": kind, "actor": actor,
                     "session": session or "", "text": text, "refs": dict(refs or {}),
                     "prev": line_sha(last) if last is not None else ""}
            encoded = encode_event(event)
            # A crash after this line and before _write_head leaves store.json head stale:
            # verify reports it, and the next locked append rewrites head, so it self-repairs.
            pending_marker, wrote = self.path / RECOVERY_MARKER, False
            try:
                pending_marker.write_text("inflight:%s:%d\n" % (target.name, event["seq"]), encoding="utf-8")
                with open(target, "ab") as fh:
                    wrote = True; fh.write(encoded + b"\n"); fh.flush(); os.fsync(fh.fileno())
            except OSError as exc:
                if not wrote:
                    with contextlib.suppress(OSError): _unlink_with_retry(pending_marker)
                    raise
                with contextlib.suppress(OSError): _replace_with_retry(pending_marker, self.path / UNCERTAIN_MARKER)
                raise AppendSyncError("event write/fsync failed after writing seq %d to %s "
                                      "(commit uncertain; do not retry): %s" % (event["seq"], target.name, exc)) from exc
            try: _unlink_with_retry(pending_marker)
            except OSError:
                with contextlib.suppress(OSError): pending_marker.write_text(target.name + "\n", encoding="utf-8")
            self._locked_meta = meta
            try:
                self._write_head(line_sha(encoded))
            except (OSError, StoreError) as exc:
                # The line above is already durable; a retry would append a duplicate.
                # StoreError covers the bounded store.json read in _write_head giving up.
                cls = HeadPermissionError if isinstance(exc, PermissionError) else HeadWriteError
                raise cls("store.json head update failed after the line was appended "
                          "(event durable at seq %d; do not retry): %s"
                          % (event["seq"], exc)) from exc
            finally:
                self.__dict__.pop("_locked_meta", None)
        return event

    def _write_head(self, head):
        """Record the sha of the store's last line as store.json "head" (atomic replace).

        Head is required once a schema-2 store holds events: verify reports a non-empty
        schema-2 store whose head is missing or malformed. A zero-event store has no head
        to check. Only the one key changes; other keys are kept.
        """
        meta_path = self.path / "store.json"
        meta = self.__dict__.pop("_locked_meta", None)
        if meta is None: meta = json.loads(_read_meta_with_retry(meta_path))
        meta["head"] = head
        tmp = self.path / "store.json.tmp"
        try:
            tmp.write_text(json.dumps(meta, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            _replace_with_retry(tmp, meta_path)
        except BaseException:
            with contextlib.suppress(OSError):
                tmp.unlink()
            raise
        self._meta = meta

    def verify(self):
        """Return a list of problem strings; empty means the chain is intact."""
        problems = []
        if (uncertain := self._uncertain_marker()): problems.append("store: uncertain append pending verification (%s present)" % uncertain)
        v2 = self.schema == 2
        prev_line = None
        last_seq = 0
        prev_file_ts = None  # v1: last ts of the previous day file
        for f in self.day_files():
            if not v2:
                prev_line = None  # v1: chain restarts each day file
                file_seq = 0  # v1: seq restarts at 1 in each day file
                file_ts = None  # v1: last ts seen in this day file
                first_ts = None  # v1: first ts in this day file
            lines, unterminated = self._framed_lines(f)
            for n, raw in enumerate(lines, 1):
                where = "%s:%d" % (f.name, n)
                if not raw: problems.append("%s: empty line (unparseable line)" % where); prev_line = raw; continue
                if b"\r" in raw: problems.append("%s: CRLF line ending (expected LF only)" % where)
                try:
                    ev = json.loads(raw.decode("utf-8"))
                    if not isinstance(ev, dict): raise ValueError
                except (UnicodeDecodeError, ValueError):
                    problems.append("%s: unparseable line" % where)
                    prev_line = raw
                    continue
                if not v2 and "v" in ev:
                    # A genuine v1 line has no "v" key at all, so any "v" under store.json
                    # schema 1 is a downgrade (finding 1): the v1 checks alone would pass a
                    # deleted tail. Int 2 keeps the downgrade wording; other values get a
                    # generic message.
                    value = ev["v"]
                    if isinstance(value, int) and not isinstance(value, bool) and value == 2:
                        problems.append("%s: v is 2 but store.json schema is 1 "
                                        "(schema downgrade)" % where)
                    else:
                        problems.append("%s: line has a v key but store.json schema is 1"
                                        % where)
                want = line_sha(prev_line) if prev_line is not None else ""
                if ev.get("prev") != want:
                    problems.append("%s: prev mismatch (chain broken or earlier line removed)"
                                    % where)
                seq = ev.get("seq")
                if v2:
                    if not isinstance(ev.get("v"), int) or isinstance(ev.get("v"), bool) or ev.get("v") != 2:
                        problems.append("%s: v is not 2" % where)
                    if not isinstance(seq, int) or isinstance(seq, bool) or seq != last_seq + 1:
                        problems.append("%s: seq %r, expected %d" % (where, seq, last_seq + 1))
                elif not isinstance(seq, int) or isinstance(seq, bool) or seq != file_seq + 1 and not (
                        n == 1 and seq == last_seq + 1):
                    # v1 seq is the 1-based line number within its day file: no gap, no
                    # duplicate, no reorder. A file's first line may also continue a
                    # store-wide count (older v1 fixtures), so only the within-file run is
                    # held to 1..n.
                    problems.append("%s: seq %r, expected %d" % (where, seq, file_seq + 1))
                if isinstance(seq, int) and not isinstance(seq, bool):
                    last_seq = seq
                    file_seq = seq
                if not v2:
                    # v1 prev and seq restart per file, so these checks bind the file to
                    # its own date and to its neighbours. A whole missing day file is still
                    # not detectable from v1 data (see the known-limit test).
                    ts = ev.get("ts")
                    if not isinstance(ts, str) or ts[:10] != f.stem:
                        problems.append("%s: ts %r is not on the file's date %s"
                                        % (where, ts, f.stem))
                    else:
                        if file_ts is not None and ts < file_ts:
                            problems.append("%s: ts %r earlier than the line before it"
                                            % (where, ts))
                        if first_ts is None:
                            first_ts = ts
                            if prev_file_ts is not None and ts < prev_file_ts:
                                problems.append("%s: ts %r earlier than the previous day "
                                                "file's last ts" % (where, ts))
                        file_ts = ts
                prev_line = raw
            if unterminated: problems.append("%s:%d: missing trailing newline" % (f.name, len(lines)))
            if not v2 and file_ts is not None:
                prev_file_ts = file_ts
        head = self._meta.get("head") if v2 else None
        want_head = line_sha(prev_line) if prev_line is not None else ""
        if v2 and prev_line is not None and not _is_sha256(head):
            # A non-empty v2 store must carry a head. Without it, deleting the last line
            # would verify clean (finding A1), so a missing or malformed head is a problem.
            problems.append("store.json: head missing or malformed on a non-empty store "
                            "(the head anchor is required once the store holds events)")
        elif head is not None and head != want_head:
            # The chain proves each line against its predecessor, not the final line's own
            # bytes. The recorded head covers the tail, so an edit to the last line is caught.
            problems.append("store.json: head does not match the last line (last line "
                            "edited, or lines removed or appended outside the store)")
        return problems


def _is_sha256(value):
    """True when value is a lowercase 64-hex sha256 string."""
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None
