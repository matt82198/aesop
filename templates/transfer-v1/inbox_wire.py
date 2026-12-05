"""Lossless single-line representation for dashboard and remote inbox entries."""
import json
import os
import time
from contextlib import contextmanager
from pathlib import Path

_LAYOUT = json.loads(Path(__file__).with_name("ui-inbox.template.json").read_bytes())
_PREFIX = _LAYOUT["quoted_prefix"]


@contextmanager
def transfer_lock(path):
    """Serialize cooperating writers. OS release on process exit permits replay after a crash."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_name(path.name + ".transfer-lock").open("a+b") as guard:
        if os.name == "nt":
            import msvcrt
            guard.seek(0)
            msvcrt.locking(guard.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            deadline = time.monotonic() + 10
            while True:
                try:
                    fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"timed out locking {path}")
                    time.sleep(0.02)
        yield  # Closing the handle releases its lock, including on exceptions.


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
    return _LAYOUT["line"].format(timestamp=stamp, body=wire_body(text))


def parse_row(line):
    if not line.startswith("- ["):
        return None
    stamp, sep, body = line[3:].partition("] ")
    if not sep or not valid_stamp(stamp) or not body.strip():
        return None
    if body.startswith(_PREFIX):
        try:
            text = json.loads(body[len(_PREFIX):])
            if wire_body(text) == body:
                return stamp, text
        except (ValueError, RecursionError):
            pass
        # Historical untagged text may begin with the new marker.
    return stamp, body


_TRACKER = json.loads(Path(__file__).with_name("tracker-item.template.json").read_bytes())


def validate_tracker(data, *, patch=False):
    if not isinstance(data, dict):
        raise ValueError("expected a tracker object")
    if not patch and any(not isinstance(data.get(k), str) or not data[k].strip() for k in _TRACKER["required"]):
        raise ValueError("expected a nonempty tracker title")
    for k in _TRACKER["strings"] + _TRACKER["nullable_strings"]:
        if k not in data or (data[k] is None and k in _TRACKER["nullable_strings"]):
            continue
        if not isinstance(data[k], str):
            raise ValueError(f"invalid tracker {k}")
    for k in _TRACKER["string_lists"]:
        if k in data and (not isinstance(data[k], list) or not all(isinstance(s, str) for s in data[k])):
            raise ValueError(f"invalid tracker {k}")
    criteria = data.get("acceptanceCriteria")
    if criteria is not None and (not isinstance(criteria, list) or any(not isinstance(c, dict)
            or not all(isinstance(c.get(k), str) for k in _TRACKER["criteria"]) for c in criteria)):
        raise ValueError("invalid tracker acceptance criteria")
    json.dumps(data, ensure_ascii=False, allow_nan=False).encode("utf-8")
