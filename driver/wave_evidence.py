"""Prepare recoverable build and repair context for the flat wave workflow."""
import argparse
import json
import re
import sys
from pathlib import Path
from typing import NamedTuple, Optional

if __package__:
    from . import context_evidence as evidence
else:
    import context_evidence as evidence


FORMAT = "aesop.wave-evidence.v1"
# A modest input stays inline. The budget includes the worker's recovery command.
INLINE_BYTES = 3072
VIEW_BYTES = 1536
FIELDS = {"initialFailedTestOutput": "log", "lastTestOutput": "log", "ownsFilesDiff": "diff"}
_HEADER = re.compile(rb"(?m)^(?:diff --git |@@ )")
_IDENT = re.compile(rb"[A-Za-z_][A-Za-z_0-9]{3,}")
_STOP = set(b"error failed failure test tests traceback assertionerror return self true false none file line expected actual".split())
_DIAGNOSTIC = re.compile(rb"(?im)^[^\r\n]*(?:AssertionError|Traceback \(|^FAIL(?:ED)?[: ]|^ERROR:|^not ok |##\[error\])[^\r\n]*")


class Hunk(NamedTuple):
    shared: int
    strongest: int
    edits: int
    start: int
    body: int
    end: int
    file_start: Optional[int]
    focus: int


def diff_view(raw, hint, budget, mode):
    """Rank unified diff hunks using local overlap with the failed test."""
    diagnostic_lines = _DIAGNOSTIC.findall(hint)
    terms = set(_IDENT.findall((b"\n".join(diagnostic_lines) if diagnostic_lines else hint).lower())) - _STOP
    hunks = []
    file_start = None
    # Lookahead boundaries keep added lines resembling diff headers inside their hunk.
    markers = list(_HEADER.finditer(raw))
    for pos, marker in enumerate(markers):
        start = marker.start()
        if marker.group().startswith(b"diff"):
            file_start = start
            continue
        end = markers[pos + 1].start() if pos + 1 < len(markers) else len(raw)
        newline = raw.find(b"\n", start, end)
        body = end if newline < 0 else newline + 1
        matched = set()
        strength = edits = 0
        focus = body
        offset = body
        for line in raw[body:end].splitlines(keepends=True):
            if line.startswith((b"+", b"-")):
                edits += 1
                overlap = terms.intersection(_IDENT.findall(line.lower()))
                matched.update(overlap)
                if len(overlap) > strength:
                    strength, focus = len(overlap), offset
            offset += len(line)
        hunks.append(Hunk(len(matched), strength, edits, start, body, end, file_start, focus))
    if not hunks:
        text, span = evidence._slice(raw, 0, min(len(raw), budget), budget)
        return text, {"backend": "source", "status": "no-hunks", "ranges": [span]}

    ranked = sorted(hunks, key=lambda h: (-h.shared, -h.strongest, -h.edits, h.start))[:8]
    menu = sorted((h for h in ranked if h.shared), key=lambda h: h.start)
    choices = [f"hunk at byte {h.start}, shared identifiers {h.shared}, strongest line overlap {h.strongest}, edited lines {h.edits}"
               for h in menu]
    # An unconditioned menu contains no evidence about which hunk caused the failure.
    index, backend, status = evidence.select_index(choices, mode, "repair-diff")
    _, _, _, start, body, end, file_start, focus = ranked[0] if index is None else menu[index]
    parts, ranges = [], []
    for a, b in ((file_start, start), (start, body)):
        if a is not None and a < b:
            limit = min(180, b - a)
            newline = raw.find(b"\n", a, a + limit)
            text, span = evidence._slice(raw, a, newline + 1 if newline >= 0 else a + limit, limit)
            parts.append(text)
            ranges.append(span)
    remaining = budget - sum(len(text.encode()) for text in parts) - 2 * len(parts)
    a = max(body, min(focus - remaining // 4, end - remaining))
    text, span = evidence._slice(raw, a, min(end, a + remaining), remaining)
    return "\n".join([*parts, text]), {"backend": backend, "status": status, "ranges": [*ranges, span]}


def focus(raw, kind, hint, mode):
    ref = evidence.seal(raw)
    source = {"sha256": ref["sha256"], "bytes": len(raw)}
    if len(raw) <= INLINE_BYTES:
        return {"text": raw.decode("utf-8", errors="replace"), "source": source,
                "backend": "source", "status": "inline", "ranges": [[0, len(raw)]]}
    footer = "\nFull source: aesop wave evidence recover " + source["sha256"]
    budget = VIEW_BYTES - len(footer)
    if kind == "diff":
        text, selection = diff_view(raw, hint, budget, mode)
    else:
        text, selection = evidence.excerpt(raw, budget, mode)
    return {"text": text + footer, "source": source, **selection}


def prepare(raw, mode):
    manifest = json.loads(raw)
    if not isinstance(manifest, dict) or not isinstance(manifest.get("items"), list):
        raise ValueError("expected a wave manifest with an items array")
    original = evidence.seal(raw)
    selections, cache = [], {}
    for number, item in enumerate(manifest["items"]):
        if not isinstance(item, dict):
            raise ValueError("expected an object for each wave item")
        hint = item.get("lastTestOutput") or item.get("initialFailedTestOutput") or ""
        for field, kind in FIELDS.items():
            value = item.get(field)
            if value is None:
                continue
            if not isinstance(value, str):
                raise ValueError(f"expected text for {field}")
            data = value.encode()
            if len(data) <= INLINE_BYTES:
                continue
            diagnostic = hint.encode() if kind == "diff" and isinstance(hint, str) else b""
            key = (kind, data, diagnostic)
            if key not in cache:
                cache[key] = focus(data, kind, diagnostic, mode)
            result = cache[key]
            item[field] = result["text"]
            selections.append({"item": number, "field": field, **{k: v for k, v in result.items() if k != "text"}})
    return {"format": FORMAT, "manifest": manifest, "source": {"sha256": original["sha256"], "bytes": len(raw)},
            "selections": selections}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    cmds = parser.add_subparsers(dest="command", required=True)
    for name in ("prepare", "log", "diff"):
        cmd = cmds.add_parser(name)
        cmd.add_argument("file", help="input file or - for binary stdin")
        selection = cmd.add_mutually_exclusive_group()
        selection.add_argument("--haiku-fallback", dest="mode", action="store_const", const="qwen-haiku",
                               help="allow tool-free Haiku on Qwen failure")
        selection.add_argument("--source-only", dest="mode", action="store_const", const="source",
                               help="use deterministic ranking without a model call")
        cmd.set_defaults(mode="qwen")
        if name == "diff":
            cmd.add_argument("--failure-log", type=Path, help="local test output used to score changed hunks")
    cmd = cmds.add_parser("recover")
    cmd.add_argument("sha256")
    cmd.add_argument("--output", type=Path, help="create a new binary file (default: stdout)")
    args = parser.parse_args()
    try:
        if args.command == "recover":
            evidence.write_recovered(args.sha256, args.output)
            return
        data = sys.stdin.buffer.read() if args.file == "-" else Path(args.file).read_bytes()
        if args.command == "prepare":
            result = prepare(data, args.mode)
        else:
            hint_file = getattr(args, "failure_log", None)
            hint = hint_file.read_bytes() if hint_file else b""
            hint_ref = evidence.seal(hint) if hint_file else None
            result = focus(data, args.command, hint, args.mode)
            if hint_ref:
                result["failure_source"] = {"sha256": hint_ref["sha256"], "bytes": hint_ref["bytes"]}
        print(json.dumps(result, separators=(",", ":")))
    except (OSError, ValueError) as exc:
        parser.exit(2, f"wave evidence: {exc}\n")


if __name__ == "__main__":
    main()
