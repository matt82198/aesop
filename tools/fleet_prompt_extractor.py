"""Extract NEW fleet spawn prompts (Agent/Task) for review cycle with deduplication.

INDEX: Extract and deduplicate Agent/Task spawn prompts
"""
import argparse
import hashlib
import json
import os
import re
import pathlib
import sys
import tempfile
from datetime import datetime, timedelta

# Ensure this tool's own directory (tools/) is importable so the shared
# harness resolves regardless of cwd or how the file is loaded
# (the import-gate loads tools by path, without tools/ on sys.path).
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from transcript_reader import walk_jsonl, parse_jsonl_file

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT / 'templates/transfer-v1'))
from inbox_wire import transfer_lock


_SCHEMA = pathlib.Path(__file__).resolve().parents[1] / "templates/transfer-v1/review-prompt.schema.json"


def validate_review_prompt(row, schema):
    for field in schema["required"]:
        value = row[field]
        rule = schema["properties"][field]
        if rule["type"] == "string":
            if not isinstance(value, str) or ("pattern" in rule and not re.fullmatch(rule["pattern"], value)):
                raise ValueError(f"invalid review prompt field {field}")
        elif type(value) is not int or value < rule["minimum"]:
            raise ValueError(f"invalid review prompt field {field}")
    raw = row["prompt"].encode("utf-8")
    if len(raw) != row["bytes"] or hashlib.sha256(raw).hexdigest() != row["sha256"]:
        raise ValueError("review prompt does not match its byte count or digest")


def main():
    parser = argparse.ArgumentParser(
        description="Extract new fleet spawn prompts (Agent/Task) for review, with dedup by SHA1."
    )
    parser.add_argument(
        "roots", nargs="+", help="Root directories containing .jsonl transcripts to scan"
    )
    parser.add_argument(
        "-s", "--seen-file", required=True, help="Path to seen-set JSON file for dedup (will be created/updated)"
    )
    parser.add_argument(
        "-m", "--minutes", type=int, default=30, help="Look back this many minutes (default 30)"
    )
    parser.add_argument(
        "-x", "--exclude-session", help="Exclude transcripts from this session ID substring"
    )
    parser.add_argument(
        "--max", type=int, default=20, help="Cap prompts per review cycle (default 20)"
    )

    args = parser.parse_args()

    with transfer_lock(pathlib.Path(args.seen_file)):
        export_prompts(args)


def export_prompts(args):
    # Load seen set
    seen_set = set()
    if os.path.exists(args.seen_file):
        try:
            with open(args.seen_file, "r", encoding="utf-8") as f:
                seen_set = set(json.load(f))
        except Exception:
            pass

    # Gather .jsonl files
    files = []
    for root in args.roots:
        if os.path.exists(root):
            files.extend(walk_jsonl(root))

    # Time filter
    since_ms = (datetime.now() - timedelta(minutes=args.minutes)).timestamp() * 1000

    schema = json.loads(_SCHEMA.read_bytes())
    out = []
    for fp in files:
        # Session exclusion
        if args.exclude_session and args.exclude_session in fp:
            continue

        try:
            st = os.stat(fp)
            if st.st_mtime_ns / 1e6 < since_ms:
                continue
        except Exception:
            continue

        # Parse JSONL file, skipping malformed lines
        objs = parse_jsonl_file(fp, complete_only=True)

        base = os.path.basename(fp)
        for obj in objs:
            # Quick pre-filter: only process if this line contains Agent or Task
            # (avoid processing all lines from every file)
            if not isinstance(obj.get("message"), dict):
                continue

            content = obj.get("message", {}).get("content")
            if not isinstance(content, list):
                continue

            for c in content:
                if not isinstance(c, dict) or c.get("type") != "tool_use" or c.get("name") not in ["Agent", "Task"]:
                    continue

                data = c.get("input")
                if not isinstance(data, dict):
                    continue
                label = data.get("description") or ""
                prompt = data.get("prompt") or label
                if not isinstance(prompt, str) or not isinstance(label, str) or len(prompt.strip()) < 8:
                    continue
                try:
                    raw = prompt.encode("utf-8")
                    label.encode("utf-8")
                except UnicodeEncodeError:
                    continue
                key = hashlib.sha1(prompt.strip().encode()).hexdigest()[:16]
                digest = hashlib.sha256(raw).hexdigest()
                legacy_complete = prompt == prompt.strip() and len(prompt) <= 700 and len(label) <= 80
                if digest in seen_set or (legacy_complete and key in seen_set):
                    continue

                seen_set.add(digest)
                row = {"key": key, "src": base, "label": label, "prompt": prompt,
                       "bytes": len(raw), "sha256": digest}
                validate_review_prompt(row, schema)
                out.append(row)

                if len(out) >= args.max:
                    break

            if len(out) >= args.max:
                break

        if len(out) >= args.max:
            break

    # A broken output pipe must leave these prompts eligible for the next review.
    sys.stdout.write(json.dumps(out))
    sys.stdout.flush()

    # Write updated seen set
    pathlib.Path(args.seen_file).parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(dir=pathlib.Path(args.seen_file).parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(sorted(seen_set), f)
        os.replace(temp, args.seen_file)
    finally:
        pathlib.Path(temp).unlink(missing_ok=True)



if __name__ == "__main__":
    main()
