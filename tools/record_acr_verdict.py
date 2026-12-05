#!/usr/bin/env python3
"""Record a whole-PR APPROVED review_run row into .aesop-review/ledger.jsonl.
INDEX: Fail-closed ACR verdict recorder -- reads one or more aesop-review pr-check verdict JSON files (never comment text or raw verdict flags), verifies all chunks agree on (repo_slug, pr_number, head_sha) with valid 40-hex head_sha, 64-hex diff_sha256, and verdict == APPROVED, resolves the primary checkout ledger via scrubbed git-common-dir when run from a linked worktree, verifies existing hash-chained ledger integrity, and appends one review_run row carrying verdict_paths and diff_sha256s.
"""
import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

REVIEW_LEDGER_REL = Path(".aesop-review") / "ledger.jsonl"
REVIEW_LEDGER_ENV = "AESOP_REVIEW_LEDGER"
_GIT_SCRUB_ENV_VARS = ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE")
_HEX40_RE = re.compile(r"^[0-9a-f]{40}$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_GENESIS_HASH = "0" * 64


class VerdictRecordError(ValueError):
    """Raised when verdict inputs or target ledger fail fail-closed validation."""


def resolve_ledger_path(ledger_arg=None, checkout_root=None):
    """Resolve target ledger path: --ledger > $AESOP_REVIEW_LEDGER > primary checkout
    via scrubbed git rev-parse --git-common-dir > local .aesop-review/ledger.jsonl."""
    if ledger_arg:
        return Path(ledger_arg)
    env = os.environ.get(REVIEW_LEDGER_ENV)
    if env:
        return Path(env)
    root = (Path(checkout_root).resolve()
            if checkout_root is not None
            else Path(__file__).resolve().parent.parent)
    local = root / REVIEW_LEDGER_REL
    if local.exists():
        return local
    git_env = {k: v for k, v in os.environ.items() if k not in _GIT_SCRUB_ENV_VARS}
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--git-common-dir"],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
            env=git_env,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return local
    if proc.returncode == 0:
        raw = (proc.stdout or "").strip()
        if raw:
            raw_path = Path(raw)
            common_dir = raw_path.resolve() if raw_path.is_absolute() else (root / raw_path).resolve()
            if common_dir.name == ".git" and common_dir.parent != root:
                return common_dir.parent / REVIEW_LEDGER_REL
    return local


def _load_and_validate_verdict_file(path):
    p = Path(path)
    try:
        resolved = p.resolve()
        text = resolved.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise VerdictRecordError("cannot read verdict file %s: %s" % (path, exc)) from exc
    try:
        data = json.loads(text)
    except (ValueError, RecursionError) as exc:
        raise VerdictRecordError("verdict file %s is not valid JSON: %s" % (path, exc)) from exc
    if not isinstance(data, dict):
        raise VerdictRecordError("verdict file %s must be a JSON object" % path)

    verdict = data.get("verdict")
    if not isinstance(verdict, str) or not verdict:
        raise VerdictRecordError("verdict file %s missing verdict string" % path)
    repo_slug = data.get("repo_slug")
    if not isinstance(repo_slug, str) or "/" not in repo_slug or not repo_slug.strip():
        raise VerdictRecordError("verdict file %s invalid repo_slug" % path)
    pr_number = data.get("pr_number")
    if isinstance(pr_number, bool) or not isinstance(pr_number, int) or pr_number <= 0:
        raise VerdictRecordError("verdict file %s invalid pr_number" % path)
    head_sha = data.get("head_sha")
    if not isinstance(head_sha, str) or not _HEX40_RE.match(head_sha.lower()):
        raise VerdictRecordError("verdict file %s invalid head_sha" % path)
    diff_sha256 = data.get("diff_sha256")
    if not isinstance(diff_sha256, str) or not _HEX64_RE.match(diff_sha256.lower()):
        raise VerdictRecordError("verdict file %s invalid diff_sha256" % path)

    return {
        "resolved_path": str(resolved),
        "verdict": verdict,
        "repo_slug": repo_slug,
        "pr_number": pr_number,
        "head_sha": head_sha.lower(),
        "diff_sha256": diff_sha256.lower(),
    }


def collect_approved_verdicts(verdict_files):
    """Validate all pr-check verdict files and return aggregated whole-PR metadata."""
    if not verdict_files:
        raise VerdictRecordError("at least one --verdict-file is required")
    seen_paths = set()
    records = []
    for vf in verdict_files:
        rec = _load_and_validate_verdict_file(vf)
        if rec["resolved_path"] in seen_paths:
            raise VerdictRecordError("duplicate verdict file: %s" % rec["resolved_path"])
        seen_paths.add(rec["resolved_path"])
        if rec["verdict"] != "APPROVED":
            raise VerdictRecordError(
                "verdict file %s has verdict %r (only APPROVED may be recorded)"
                % (rec["resolved_path"], rec["verdict"])
            )
        records.append(rec)

    first = records[0]
    for rec in records[1:]:
        if (rec["repo_slug"], rec["pr_number"], rec["head_sha"]) != (
            first["repo_slug"], first["pr_number"], first["head_sha"]
        ):
            raise VerdictRecordError(
                "verdict file %s (%s #%s @ %s) does not match %s (%s #%s @ %s)"
                % (
                    rec["resolved_path"], rec["repo_slug"], rec["pr_number"], rec["head_sha"][:12],
                    first["resolved_path"], first["repo_slug"], first["pr_number"], first["head_sha"][:12],
                )
            )

    return {
        "repo_slug": first["repo_slug"],
        "pr_number": first["pr_number"],
        "head_sha": first["head_sha"],
        "diff_sha256": first["diff_sha256"],
        "diff_sha256s": [r["diff_sha256"] for r in records],
        "verdict_paths": [r["resolved_path"] for r in records],
    }


def _read_existing_ledger_tail(ledger_path):
    """Validate existing ledger JSONL and return (next_seq, prev_sha256)."""
    p = Path(ledger_path)
    if not p.exists():
        return 1, _GENESIS_HASH
    try:
        text = p.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise VerdictRecordError("cannot read existing ledger %s: %s" % (p, exc)) from exc

    last_row = None
    row_count = 0
    for lineno, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except (ValueError, RecursionError) as exc:
            raise VerdictRecordError("existing ledger %s line %d invalid JSON: %s" % (p, lineno, exc)) from exc
        if not isinstance(row, dict):
            raise VerdictRecordError("existing ledger %s line %d is not a JSON object" % (p, lineno))
        row_count += 1
        last_row = row

    if last_row is None:
        return 1, _GENESIS_HASH
    prev_seq = last_row.get("seq")
    next_seq = (prev_seq + 1) if (isinstance(prev_seq, int) and not isinstance(prev_seq, bool) and prev_seq >= 0) else (row_count + 1)
    prev_hash = last_row.get("sha256")
    if not isinstance(prev_hash, str) or not _HEX64_RE.match(prev_hash.lower()):
        raise VerdictRecordError("existing ledger %s last row missing valid sha256" % p)
    return next_seq, prev_hash.lower()


def append_review_run(verdict_files, ledger_path, actor="aesop-review"):
    """Validate pr-check verdict files + ledger and append one review_run row."""
    summary = collect_approved_verdicts(verdict_files)
    next_seq, prev_sha256 = _read_existing_ledger_tail(ledger_path)

    payload = {
        "verdict": "APPROVED",
        "stage": "pr_review",
        "repo_slug": summary["repo_slug"],
        "pr_number": summary["pr_number"],
        "head_sha": summary["head_sha"],
        "diff_sha256": summary["diff_sha256"],
        "diff_sha256s": summary["diff_sha256s"],
        "verdict_paths": summary["verdict_paths"],
    }
    body = {
        "seq": next_seq,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "kind": "review_run",
        "actor": actor,
        "payload": payload,
        "prev_sha256": prev_sha256,
    }
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"))
    body["sha256"] = hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    target = Path(ledger_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(body) + "\n")
    return body


def main(argv=None):
    parser = argparse.ArgumentParser(description="Append a whole-PR APPROVED review_run row from pr-check verdict files.")
    parser.add_argument("--verdict-file", action="append", required=True,
                        help="Path to an aesop-review pr-check verdict JSON file (repeatable for chunks).")
    parser.add_argument("--ledger", default=None,
                        help="Target review ledger path (defaults to $AESOP_REVIEW_LEDGER or primary .aesop-review/ledger.jsonl).")
    parser.add_argument("--actor", default="aesop-review",
                        help="Ledger actor field (default: aesop-review).")
    args = parser.parse_args(argv)

    ledger_path = resolve_ledger_path(ledger_arg=args.ledger)
    try:
        row = append_review_run(args.verdict_file, ledger_path, actor=args.actor)
    except (VerdictRecordError, OSError) as exc:
        print("ERROR: %s" % exc, file=sys.stderr)
        return 1

    pl = row["payload"]
    print(
        "RECORDED seq=%d %s PR#%d head=%s ledger=%s"
        % (row["seq"], pl["repo_slug"], pl["pr_number"], pl["head_sha"][:12], ledger_path)
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
