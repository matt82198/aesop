"""Select bounded context-pack excerpts and recover verified original bytes."""
import argparse
import hashlib
import heapq
import json
import os
from pathlib import Path
import re
import subprocess
import sys

if __package__:
    from .worker_pool import blob_path, seal_output_ptr
else:
    from worker_pool import blob_path, seal_output_ptr


def recover(digest):
    """Resolve only content-addressed objects and verify before returning any bytes."""
    data = blob_path(digest, os.environ).read_bytes()
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError("context evidence integrity check failed")
    return data


def seal(data):
    ref = seal_output_ptr(data).to_dict()
    if recover(ref["sha256"]) != data:
        raise ValueError("context evidence integrity check failed")
    return ref


_COUNTS = re.compile(rb"(?im)^(?:(?:#|\xe2\x84\xb9) (?:pass|fail) \d+\b|final result:)[^\r\n]*")
_DIAGNOSTIC = re.compile(rb"\b(?:errors?|fail(?:ed|ure)?|exception|traceback)\b", re.I)
_ASSERTION = re.compile(rb"\b(?:assert(?:ionerror)?|expected|actual)\b", re.I)
_FAILED_ROW = re.compile(rb"(?im)^ *(?:\xe2\x9c\x96 |not ok\b|FAIL:|ERROR:|##\[error\])")
_TRACE = re.compile(rb"(?im)^ *(?:AssertionError\b|Traceback \(most recent call last\)|E +AssertionError\b)")
_SEP = "\n...\n"


def _slice(data, start, end, budget, tail=False):
    # Align valid UTF-8 at the artificial cut. Malformed input is displayed with
    # replacement characters, which can cost more bytes than the original.
    while start < end and start and data[start] & 0xc0 == 0x80:
        start += 1
    while start < end < len(data) and data[end] & 0xc0 == 0x80:
        end -= 1
    text = data[start:end].decode("utf-8", errors="replace")
    if len(text.encode()) > budget:
        if tail:
            start = max(start, end - budget // 3)
        else:
            end = min(end, start + budget // 3)
        return _slice(data, start, end, budget, tail)
    return text, [start, end]


def select_index(choices, mode, operation="context-excerpt"):
    """Select one local menu entry and return a validated index and provenance."""
    if mode == "source" or len(choices) < 2:
        return None, "source", "deterministic"
    script = Path(__file__).resolve().parents[1] / "chat" / "context_excerpt.mjs"
    try:
        proc = subprocess.run(["node", str(script), operation, mode], input=json.dumps(choices),
                              capture_output=True, text=True, encoding="utf-8", errors="replace",
                              timeout=130, check=True)
        choice = json.loads(proc.stdout)
        index = choice["index"]
        if (type(index) is int and 0 <= index < len(choices) and choice["status"] == "selected"
                and choice["backend"] in (("qwen", "haiku") if mode == "qwen-haiku" else ("qwen",))):
            return index, choice["backend"], "selected"
        if choice.get("status") == "abstained":
            return None, "source", "abstained"
    except (OSError, subprocess.SubprocessError, KeyError, TypeError, ValueError):
        pass
    return None, "source", "unavailable"


def excerpt(data, budget, mode):
    """Return source slices and byte ranges. Only structural counts leave Python."""
    if mode not in ("source", "qwen", "qwen-haiku"):
        raise ValueError("excerpt mode must be source, qwen or qwen-haiku")
    budget = max(0, budget)
    anchor = len(data)
    for match in _COUNTS.finditer(data):
        anchor = match.end()
    tail_budget = budget if budget < 48 else budget // 2
    tail, tail_range = _slice(data, max(0, anchor - tail_budget), anchor, tail_budget, tail=True)
    width = budget - tail_budget - len(_SEP)
    if width >= 16:
        width -= width % 8
    meta = {"backend": "source", "status": "deterministic", "ranges": [tail_range]}
    if width <= 0 or tail_range == [0, len(data)]:
        return tail, meta

    # Retain eight candidates at most, independent of log length. Prefer chunks
    # containing diagnostics; offsets break ties in source order.
    def windows():
        for lo, hi in ((0, tail_range[0]), (tail_range[1], len(data))):
            for start in range(lo, hi, width):
                end = min(start + width, hi)
                errors = sum(1 for _ in _DIAGNOSTIC.finditer(data, start, end))
                assertions = sum(1 for _ in _ASSERTION.finditer(data, start, end))
                failures = sum(1 for _ in _FAILED_ROW.finditer(data, start, end))
                traces = sum(1 for _ in _TRACE.finditer(data, start, end))
                yield (start, end, failures, traces, errors, assertions)
    ranked = heapq.nsmallest(8, windows(), key=lambda w: (-w[3], -w[2], -(w[4] + w[5]), w[0]))
    candidates = sorted(ranked)
    choices = [f"bytes {a}-{b}: failure rows {f}, traceback rows {t}, error words {e}, assertion words {s}"
               for a, b, f, t, e, s in candidates]
    index, backend, status = select_index(choices, mode)
    start, end, *_ = ranked[0] if index is None else candidates[index]
    body, body_range = _slice(data, start, end, width)
    parts = sorted(((body_range, body), (tail_range, tail)))
    return _SEP.join(text for _, text in parts), {"backend": backend, "status": status, "ranges": [r for r, _ in parts]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    pack = commands.add_parser("pack", help="read one raw log from stdin and print its context-pack evidence")
    pack.add_argument("--cap", type=int, default=4096)
    pack.add_argument("--haiku-fallback", action="store_true")
    read = commands.add_parser("recover", help="verify and recover the complete original")
    read.add_argument("digest")
    read.add_argument("--output", type=Path, help="create a new binary file (default: stdout)")
    args = parser.parse_args()
    if args.command == "recover":
        try:
            raw = recover(args.digest)
        except (FileNotFoundError, ValueError) as exc:
            parser.exit(2, f"{exc}\n")
        if args.output:
            with args.output.open("xb") as stream:
                stream.write(raw)
        else:
            sys.stdout.buffer.write(raw)
        return
    raw = sys.stdin.buffer.read()
    cap = max(0, args.cap)
    mode = "qwen-haiku" if args.haiku_fallback else (os.environ.get("AESOP_CONTEXT_EXCERPT", "").strip() or "qwen")
    ref = seal(raw)
    entry = {"source": "evidence:log", "original": ref, "truncated": len(raw) > cap}
    if len(raw) <= cap:
        view = raw.decode("utf-8", errors="replace")
        if len(view.encode("utf-8")) > cap:
            view, meta = excerpt(raw, cap, mode)
            entry["truncated"] = True
            entry["excerpt"] = meta
    else:
        view, meta = excerpt(raw, cap, mode)
        entry["excerpt"] = meta
    entry["bytes"] = len(view.encode("utf-8"))
    print(json.dumps({"evidence": {"log": view}, "evidence_manifest": [entry]}))


if __name__ == "__main__":
    main()
