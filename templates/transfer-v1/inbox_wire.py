"""Lossless single-line representation for dashboard and remote inbox entries."""
import json
from pathlib import Path

_LAYOUT = json.loads(Path(__file__).with_name("ui-inbox.template.json").read_bytes())
_PREFIX = _LAYOUT["quoted_prefix"]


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
