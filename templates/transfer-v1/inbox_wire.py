"""Lossless single-line representation and locked append for UI inbox entries."""
import errno
import json
import os
import time
from contextlib import contextmanager
from pathlib import Path

_LAYOUT = json.loads(Path(__file__).with_name("ui-inbox.template.json").read_bytes())
_PREFIX = _LAYOUT["quoted_prefix"]


class InboxSymlinkError(ValueError):
    """Raised when an inbox target is a symlink or reparse point."""


class InboxTailError(ValueError):
    """Raised when an inbox file ends with an unterminated tail row."""


def valid_stamp(stamp):
    return isinstance(stamp, str) and bool(stamp.strip()) and stamp.isprintable() and "]" not in stamp


def wire_body(text):
    if not isinstance(text, str) or not text.strip():
        raise ValueError("expected nonempty inbox text")
    text.encode("utf-8")
    if text.startswith(_PREFIX) or not text.isprintable():
        return _PREFIX + json.dumps(text, ensure_ascii=True)
    return text


def render_row(stamp, text):
    if not valid_stamp(stamp):
        raise ValueError("invalid inbox timestamp")
    body = wire_body(text)
    key = "encoded_line" if body != text else "line"
    return _LAYOUT[key].format(timestamp=stamp, body=body)


def parse_row(line):
    if line.startswith("- ["):
        stamp, sep, body = line[3:].partition("] ")
        if not sep or not valid_stamp(stamp) or not body.strip():
            return None
        return stamp, body
    if line.startswith("+ ["):
        stamp, sep, body = line[3:].partition("] ")
        if not sep or not valid_stamp(stamp):
            return None
        if not body.startswith(_PREFIX):
            raise ValueError(f"encoded inbox row missing {_PREFIX!r} prefix")
        text = json.loads(body[len(_PREFIX):])
        if not isinstance(text, str) or wire_body(text) != body:
            raise ValueError("non-canonical encoded inbox row")
        return stamp, text
    return None


@contextmanager
def inbox_lock(path, timeout=10.0):
    """Serialize inbox appends via a never-deleted .append.lock sidecar."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    lock_path = target.with_name(target.name + ".append.lock")
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR | getattr(os, "O_BINARY", 0), 0o666)
    deadline = time.monotonic() + timeout
    try:
        if os.name == "nt":
            import msvcrt
            while True:
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"timed out locking {lock_path}")
                    time.sleep(0.01)  # sleep-ok: bounded lock poll
            try:
                yield
            finally:
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
        else:
            import fcntl
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"timed out locking {lock_path}")
                    time.sleep(0.01)  # sleep-ok: bounded lock poll
            try:
                yield
            finally:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass
    finally:
        os.close(fd)


def _write_all(fd, data):
    view = memoryview(data)
    total = 0
    while total < len(view):
        written = os.write(fd, view[total:])
        if written <= 0:
            raise OSError("short write to inbox")
        total += written
    os.fsync(fd)


def append_inbox_row(path, row, *, header="", is_link=None):
    """Append an LF-terminated row under .append.lock, refusing symlinks or torn tails."""
    target = Path(path)
    if not isinstance(row, str) or not row.endswith("\n"):
        raise ValueError("inbox row must be LF-terminated")
    if is_link is not None and is_link(target):
        raise InboxSymlinkError("Inbox file is a symlink (rejected for security)")
    o_bin = getattr(os, "O_BINARY", 0)
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    with inbox_lock(target):
        if is_link is not None and is_link(target):
            raise InboxSymlinkError("Inbox file is a symlink (rejected for security)")
        fd = None
        try:
            fd = os.open(str(target), os.O_CREAT | os.O_EXCL | os.O_WRONLY | o_bin | o_nofollow, 0o666)
        except FileExistsError:
            fd = None
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise InboxSymlinkError("Inbox file is a symlink (rejected for security)") from exc
            raise
        if fd is not None:
            try:
                _write_all(fd, (header + row).encode("utf-8"))
            finally:
                os.close(fd)
            return
        if is_link is not None and is_link(target):
            raise InboxSymlinkError("Inbox file is a symlink (rejected for security)")
        try:
            fd = os.open(str(target), os.O_RDWR | o_bin | o_nofollow, 0o666)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise InboxSymlinkError("Inbox file is a symlink (rejected for security)") from exc
            raise
        try:
            size = os.fstat(fd).st_size
            if size > 0:
                os.lseek(fd, size - 1, os.SEEK_SET)
                if os.read(fd, 1) != b"\n":
                    raise InboxTailError("Inbox has an unterminated tail row; append refused")
            os.lseek(fd, 0, os.SEEK_END)
            _write_all(fd, row.encode("utf-8"))
        finally:
            os.close(fd)
