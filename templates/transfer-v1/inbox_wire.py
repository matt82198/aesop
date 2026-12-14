"""Lossless single-line representation and locked append for UI inbox entries."""
import errno, json, os, time
from contextlib import contextmanager
from pathlib import Path

_LAYOUT = json.loads(Path(__file__).with_name("ui-inbox.template.json").read_bytes())
_PREFIX, _TAG = _LAYOUT["quoted_prefix"], _LAYOUT["quoted_prefix"].strip()


class InboxSymlinkError(ValueError):
    """Raised when an inbox target is a symlink or reparse point."""

class InboxTailError(ValueError):
    """Raised when an inbox file ends with an unterminated tail row."""

def valid_stamp(stamp):
    return isinstance(stamp, str) and bool(stamp.strip()) and stamp.isprintable() and "[" not in stamp and "]" not in stamp
def wire_body(text):
    if not isinstance(text, str) or not text.strip(): raise ValueError("expected nonempty inbox text")
    text.encode("utf-8")
    return _PREFIX + json.dumps(text, ensure_ascii=True) if (text.startswith(_PREFIX) or not text.isprintable()) else text
def render_row(stamp, text):
    if not valid_stamp(stamp): raise ValueError("invalid inbox timestamp")
    body = wire_body(text)
    return _LAYOUT["encoded_line" if body != text else "line"].format(timestamp=stamp, body=body)
def _is_id_ch(ch): return bool(ch) and (ch.isalnum() or ch in "_-")
def _strip_ws_ctrl(s):
    i = 0
    while i < len(s) and (s[i].isspace() or not s[i].isprintable()): i += 1
    return s[i:]
def _is_wire_body(body): return _strip_ws_ctrl(body).startswith(_TAG)
def _looks_iso_prefix(s): return len(s) >= 10 and s[:4].isdigit() and s[4] == "-" and s[5:7].isdigit() and s[7] == "-" and s[8:10].isdigit()
def _has_wire_tag(s):
    i = s.find(_TAG)
    while i != -1:
        if not _is_id_ch(s[max(0, i - 1):i]): return True
        i = s.find(_TAG, i + 1)
    return False
def parse_row(line):
    if line.startswith("-"):
        head = _strip_ws_ctrl(line[1:])
        if head.startswith("["):
            if not line.startswith("- ["): raise ValueError("malformed legacy inbox row")
            stamp, sep, rest = head[1:].partition("]")
            if not sep or (rest and not rest.startswith(" ")) or not valid_stamp(stamp) or not rest[1:].strip(): raise ValueError("malformed legacy inbox row")
            return stamp, rest[1:]
        before, sep, _ = head.partition("]")
        if sep and _looks_iso_prefix(before) and not any(c.isspace() for c in before): raise ValueError("malformed legacy inbox row")
    if line.startswith("+"):
        head = _strip_ws_ctrl(line[1:])
        if head.startswith("["):
            stamp, sep, rest = head[1:].partition("]")
            if _has_wire_tag(stamp) or (not sep and _looks_iso_prefix(stamp)): raise ValueError("unclosed encoded inbox timestamp")
            if sep and not _is_wire_body(rest) and (_is_wire_body(rest.lstrip("]")) or _looks_iso_prefix(stamp.strip())): raise ValueError("corrupt encoded inbox row")
            if not sep or not _is_wire_body(rest): return None
            if not line.startswith("+ [") or not valid_stamp(stamp): raise ValueError("invalid inbox timestamp")
            if not rest.startswith(" " + _PREFIX): raise ValueError(f"encoded inbox row missing {' ' + _PREFIX!r} separator")
            if not rest.startswith('"', 1 + len(_PREFIX)): raise ValueError("non-canonical encoded inbox row")
            text = json.loads(rest[1 + len(_PREFIX):])
            if not isinstance(text, str) or not text.strip() or json.dumps(text, ensure_ascii=True) != rest[1 + len(_PREFIX):] or (text.isascii() and text.isprintable() and not text.startswith(_PREFIX)): raise ValueError("non-canonical encoded inbox row")
            text.encode("utf-8")  # json.loads accepts escaped unpaired surrogates.
            return stamp, text
        before, bsep, after = head.partition("]"); tok, _, tail = head.partition(" ")
        if _is_wire_body(head) or (bsep and (_is_wire_body(after.lstrip("]")) or (_looks_iso_prefix(before) and not any(c.isspace() for c in before)))) or (_looks_iso_prefix(tok) and (_is_wire_body(tail) or (len(tok) > 10 and tok[10] in "Tt" and '"' in tail))): raise ValueError("invalid inbox timestamp")
    return None
@contextmanager
def inbox_lock(path, timeout=10.0, *, is_link=None):
    """Serialize inbox appends via a never-deleted .append.lock sidecar."""
    target = Path(path); target.parent.mkdir(parents=True, exist_ok=True)
    lock_path = target.with_name(target.name + ".append.lock")
    _check_not_link(lock_path, is_link)
    fd = _open_nofollow(lock_path, os.O_CREAT | os.O_RDWR)
    deadline = time.monotonic() + timeout
    if os.name == "nt":
        import msvcrt
        def _lock(): os.lseek(fd, 0, os.SEEK_SET); msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        def _unlock(): os.lseek(fd, 0, os.SEEK_SET); msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        import fcntl
        def _lock(): fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        def _unlock(): fcntl.flock(fd, fcntl.LOCK_UN)
    try:
        while True:
            try: _lock(); break
            except OSError as exc:
                if exc.errno not in {errno.EACCES, errno.EDEADLK, errno.EAGAIN, errno.EWOULDBLOCK, errno.EINTR}: raise
                if time.monotonic() >= deadline: raise TimeoutError(f"timed out locking {lock_path}")
                time.sleep(0.01)  # sleep-ok: bounded lock poll
        try: yield
        finally:
            try: _unlock()
            except OSError: pass
    finally: os.close(fd)
def _write_all(fd, data):
    view, total = memoryview(data), 0
    while total < len(view):
        written = os.write(fd, view[total:])
        if written <= 0: raise OSError("short write to inbox")
        total += written
    os.fsync(fd)
def _default_is_link(p):
    p = Path(p)
    if p.is_symlink() or (hasattr(os.path, "isjunction") and os.path.isjunction(p)): return True
    try: return bool(getattr(p.lstat(), "st_file_attributes", 0) & 0x400)
    except OSError: return False
def _check_not_link(target, is_link=None):
    if (is_link or _default_is_link)(target): raise InboxSymlinkError("Inbox file is a symlink (rejected for security)")
def _open_nofollow(target, flags):
    try: return os.open(str(target), flags | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0), 0o666)
    except OSError as exc:
        if exc.errno == errno.ELOOP: raise InboxSymlinkError("Inbox file is a symlink (rejected for security)") from exc
        raise
def append_inbox_row(path, row, *, header="", is_link=None):
    """Append an LF-terminated row under .append.lock, refusing symlinks or torn tails."""
    target = Path(path)
    if not isinstance(row, str) or not row.endswith("\n"): raise ValueError("inbox row must be LF-terminated")
    _check_not_link(target, is_link)
    with inbox_lock(target, is_link=is_link):
        _check_not_link(target, is_link)
        try: fd = _open_nofollow(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            _check_not_link(target, is_link)
            fd = _open_nofollow(target, os.O_RDWR | os.O_APPEND)
            try:
                size = os.fstat(fd).st_size
                if size > 0:
                    os.lseek(fd, size - 1, os.SEEK_SET)
                    if os.read(fd, 1) not in (b"\r", b"\n"): raise InboxTailError("Inbox has an unterminated tail row; append refused")
                _write_all(fd, row.encode("utf-8"))
            finally: os.close(fd)
            return
        try: _write_all(fd, (header + row).encode("utf-8"))
        finally: os.close(fd)
