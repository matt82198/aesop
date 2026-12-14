#!/usr/bin/env python3
"""Record a whole-PR APPROVED review_run row into .aesop-review/ledger.jsonl.
INDEX: Fail-closed ACR verdict recorder -- reads one or more aesop-review pr-check verdict JSON files (never comment text or raw verdict flags), verifies all chunks agree on (repo_slug, pr_number, head_sha) with valid 40-hex head_sha, 64-hex diff_sha256, and verdict == APPROVED, resolves the primary checkout ledger via scrubbed git-common-dir when run from a linked worktree, verifies existing hash-chained ledger integrity, and appends one review_run row carrying verdict_paths and diff_sha256s.
"""
import argparse
from collections import Counter
import hashlib
import hmac
import json
import os
import re
import stat
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

_TOOLS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(_TOOLS_DIR))

from event_store.store import StoreError, _append_lock  # noqa: E402

REVIEW_LEDGER_REL = Path(".aesop-review") / "ledger.jsonl"
ACR_VERDICT_SCHEMA_VERSION = 1
REVIEW_LEDGER_ENV = "AESOP_REVIEW_LEDGER"
REVIEW_STATE_DIR_ENV = "AESOP_REVIEW_STATE_DIR"
REVIEW_REPO_ROOT_ENV = "AESOP_REVIEW_REPO_ROOT"
_GIT_SCRUB_ENV_VARS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_COMMON_DIR",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_PREFIX",
)
_HEX32_RE = re.compile(r"^[0-9a-f]{32}$")
_HEX40_RE = re.compile(r"^[0-9a-f]{40}$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_CHUNK_INTENT_RE = re.compile(r"\bchunk\s+(\d+)\s+of\s+(\d+)\b", re.IGNORECASE)
_HUNK_HEADER_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(?: .*)?$")
_MAX_CHUNK_DIFF_BYTES = 16 * 1024 * 1024
_GENESIS_HASH = "0" * 64
_REQUIRED_LEDGER_KEYS = frozenset(
    ("seq", "timestamp", "kind", "actor", "payload", "prev_sha256", "sha256")
)
_SEAT_CHUNK_FIELDS = (
    "index", "files", "diff_sha256", "status", "raw_output_path", "output_bytes", "output_sha256"
)
_JS_TRIM = " \t\n\r\v\f\xa0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"


class VerdictRecordError(ValueError):
    """Raised when verdict inputs or target ledger fail fail-closed validation."""


def _json_safe_int(val):
    if isinstance(val, bool) or not isinstance(val, (int, float)) or not (abs(val) <= 9007199254740991):
        return None
    return val if isinstance(val, int) else (int(val) if val.is_integer() else None)


def evaluate_review_run_verdict(row, *, allow_sha_prefix=False):
    """Versioned, head-bound ACR review_run trust and verdict evaluator (schema v1)."""
    payload = row.get("payload") if isinstance(row, dict) and row.get("kind") == "review_run" else None
    if not isinstance(payload, dict):
        return None, None
    repo_slug, pr_norm, head_sha = payload.get("repo_slug"), _json_safe_int(payload.get("pr_number")), payload.get("head_sha")
    if not isinstance(repo_slug, str) or "/" not in repo_slug or not repo_slug.strip(_JS_TRIM) or pr_norm is None or pr_norm <= 0 or not isinstance(head_sha, str):
        return None, None
    head_norm = head_sha.strip(_JS_TRIM).lower()
    if not (re.compile(r"^[0-9a-f]{7,40}$") if allow_sha_prefix else _HEX40_RE).fullmatch(head_norm):
        return None, None
    key, prov = (repo_slug.strip(_JS_TRIM).lower(), pr_norm, head_norm), payload.get("provenance")
    vals = tuple("" if v is None else (v.strip(_JS_TRIM).lower() if isinstance(v, str) else None) for v in (row.get("actor"), payload.get("trust_level"), payload.get("grade_source"), payload.get("defect_id")))
    if None in vals:
        return key, "UNTRUSTED"
    is_ext = vals[0] == "reconcile-pr" or vals[2] == "external_s5" or vals[3].startswith("s5:")
    if ("schema_version" in payload and _json_safe_int(payload["schema_version"]) != ACR_VERDICT_SCHEMA_VERSION) or payload.get("trusted") is not True or vals[1] == "untrusted" or ("provenance" in payload and (not isinstance(prov, dict) or ("trusted" in prov and prov["trusted"] is not True))) or (is_ext and (not isinstance(prov, dict) or prov.get("trusted") is not True)):
        return key, "UNTRUSTED"
    raw_v = payload.get("verdict")
    verdict = raw_v.strip(_JS_TRIM) if isinstance(raw_v, str) and raw_v.strip(_JS_TRIM) else "NO_VERDICT"
    if verdict.upper() == "APPROVED" and (("layer1_passed" in payload and payload["layer1_passed"] is not True) or any(k in payload and _json_safe_int(payload[k]) != 0 for k in ("p0_count", "p1_count"))):
        return key, "UNTRUSTED"
    return key, verdict


def resolve_ledger_path(ledger_arg=None, checkout_root=None):
    """Resolve target ledger path: --ledger > $AESOP_REVIEW_LEDGER > primary checkout
    via scrubbed git rev-parse --git-common-dir (fail-closed on git failure)."""
    if ledger_arg:
        return Path(ledger_arg)
    env = os.environ.get(REVIEW_LEDGER_ENV)
    if env:
        return Path(env)
    root = (Path(checkout_root).resolve()
            if checkout_root is not None
            else Path(__file__).resolve().parent.parent)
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
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise VerdictRecordError(
            "cannot locate authoritative review ledger via git in %s: %s" % (root, exc)
        ) from exc
    raw = (proc.stdout or "").strip()
    if proc.returncode != 0 or not raw:
        detail = " ".join((proc.stderr or "").split()) or "empty git-common-dir"
        raise VerdictRecordError(
            "cannot locate authoritative review ledger via git in %s (exit %d): %s"
            % (root, proc.returncode, detail)
        )
    raw_path = Path(raw)
    common_dir = raw_path.resolve() if raw_path.is_absolute() else (root / raw_path).resolve()
    if common_dir.name == ".git":
        return common_dir.parent / REVIEW_LEDGER_REL
    raise VerdictRecordError(
        "cannot locate primary checkout from git common dir %s" % common_dir
    )


def _resolve_review_state_dir(state_dir=None):
    if state_dir is not None:
        return Path(state_dir)
    env = os.environ.get(REVIEW_STATE_DIR_ENV, "").strip()
    if env:
        return Path(env)
    return Path.home() / ".aesop-review"


def _resolve_repo_root(repo_root=None):
    if repo_root is not None:
        return Path(repo_root).resolve()
    env = os.environ.get(REVIEW_REPO_ROOT_ENV, "").strip()
    if env:
        return Path(env).resolve()
    return Path(__file__).resolve().parent.parent


def _scrubbed_git_env():
    return {k: v for k, v in os.environ.items() if k not in _GIT_SCRUB_ENV_VARS}


def _normalize_patch_text(text):
    return re.sub(r"(?<!\r)\r\n", "\n", text)


def _verify_capture_file(raw_path, size, digest, context, *, require_nonempty=False):
    min_size = 1 if require_nonempty else 0
    if (
        not isinstance(raw_path, str)
        or not raw_path
        or isinstance(size, bool)
        or not isinstance(size, int)
        or size < min_size
        or not isinstance(digest, str)
        or not _HEX64_RE.fullmatch(digest)
    ):
        raise VerdictRecordError("%s has malformed or empty capture metadata" % context)
    try:
        raw = Path(raw_path).read_bytes()
    except OSError as exc:
        raise VerdictRecordError("%s missing raw capture %s: %s" % (context, raw_path, exc)) from exc
    if (require_nonempty and not raw) or len(raw) != size or hashlib.sha256(raw).hexdigest() != digest:
        raise VerdictRecordError("%s capture does not match recorded size/sha256" % context)


def _verify_seat_evidence(seats, path_label):
    if not isinstance(seats, list) or not seats:
        raise VerdictRecordError("verdict file %s missing non-empty review_evidence" % path_label)
    completed_model_count = 0
    completed_seat_ids = []
    for seat in seats:
        req = ("seat_id", "kind", "status", "raw_output_path", "output_bytes", "output_sha256")
        if not isinstance(seat, dict) or any(k not in seat for k in req):
            raise VerdictRecordError("verdict file %s has malformed review_evidence entry" % path_label)
        seat_id = seat["seat_id"]
        kind = seat["kind"]
        status = seat["status"]
        if (
            not isinstance(seat_id, str)
            or not seat_id.strip()
            or not isinstance(kind, str)
            or not kind.strip()
            or status not in ("completed", "failed", "capture-error", "not-consulted", "unavailable")
        ):
            raise VerdictRecordError("verdict file %s has invalid seat metadata in review_evidence" % path_label)
        if status in ("failed", "capture-error"):
            raise VerdictRecordError("verdict file %s seat %s ended in %s" % (path_label, seat_id, status))
        is_heuristic = kind.strip().lower() == "heuristic" or seat_id.strip().lower().startswith("heuristic")
        if status == "completed":
            clean_sid = seat_id.strip()
            if clean_sid not in completed_seat_ids:
                completed_seat_ids.append(clean_sid)
            if not is_heuristic:
                completed_model_count += 1

        raw_path = seat["raw_output_path"]
        size = seat["output_bytes"]
        digest = seat["output_sha256"]
        if seat.get("chunks") is not None:
            if raw_path is not None or size is not None or digest is not None:
                raise VerdictRecordError("verdict file %s chunked seat %s carries top-level capture" % (path_label, seat_id))
            chunks = seat["chunks"]
            if not isinstance(chunks, list) or not chunks or status != "completed":
                raise VerdictRecordError("verdict file %s seat %s has malformed chunk evidence" % (path_label, seat_id))
            for chunk in chunks:
                if not isinstance(chunk, dict) or any(f not in chunk for f in _SEAT_CHUNK_FIELDS):
                    raise VerdictRecordError("verdict file %s seat %s has incomplete chunk capture" % (path_label, seat_id))
                if chunk["status"] != "completed":
                    raise VerdictRecordError("verdict file %s seat %s chunk %r not completed" % (path_label, seat_id, chunk.get("index")))
                _verify_capture_file(
                    chunk["raw_output_path"],
                    chunk["output_bytes"],
                    chunk["output_sha256"],
                    "verdict file %s seat %s chunk %s" % (path_label, seat_id, chunk["index"]),
                    require_nonempty=True,
                )
            continue

        if raw_path is None:
            if status == "completed" or size is not None or digest is not None:
                raise VerdictRecordError("verdict file %s completed seat %s lacks raw capture" % (path_label, seat_id))
            continue
        _verify_capture_file(
            raw_path,
            size,
            digest,
            "verdict file %s seat %s" % (path_label, seat_id),
            require_nonempty=(status == "completed"),
        )

    if completed_model_count == 0:
        raise VerdictRecordError("verdict file %s has no completed non-heuristic review seat" % path_label)
    return completed_seat_ids


def _verify_always_review_and_extract_chunks(data, path_label):
    record = data.get("always_review")
    if not isinstance(record, dict):
        raise VerdictRecordError("verdict file %s missing always_review record" % path_label)
    if record.get("seat_error") is not None:
        raise VerdictRecordError("verdict file %s recorded seat_error: %s" % (path_label, record.get("seat_error")))
    skipped = record.get("skipped_for_size")
    if not isinstance(skipped, list) or skipped:
        raise VerdictRecordError("verdict file %s has unreviewed skipped_for_size files" % path_label)
    diff_files = record.get("diff_files")
    if not isinstance(diff_files, list) or not diff_files or not all(isinstance(f, str) and f for f in diff_files):
        raise VerdictRecordError("verdict file %s missing valid always_review.diff_files" % path_label)
    chunks = record.get("chunks")
    chunk_count = record.get("chunk_count")
    if (
        isinstance(chunk_count, bool)
        or not isinstance(chunk_count, int)
        or chunk_count < 1
        or not isinstance(chunks, list)
        or len(chunks) != chunk_count
    ):
        raise VerdictRecordError("verdict file %s has invalid always_review chunk_count" % path_label)
    seen_inner = set()
    accounted = []
    for expected_idx, chunk in enumerate(chunks):
        if not isinstance(chunk, dict):
            raise VerdictRecordError("verdict file %s has non-object always_review chunk" % path_label)
        idx = chunk.get("index")
        cfiles = chunk.get("files")
        cdiff = chunk.get("diff_sha256")
        if (
            isinstance(idx, bool)
            or not isinstance(idx, int)
            or idx != expected_idx
            or idx in seen_inner
            or not isinstance(cfiles, list)
            or not cfiles
            or not all(isinstance(f, str) and f for f in cfiles)
            or not isinstance(cdiff, str)
            or not _HEX64_RE.fullmatch(cdiff.lower())
        ):
            raise VerdictRecordError("verdict file %s has malformed always_review.chunks[%d]" % (path_label, expected_idx))
        seen_inner.add(idx)
        accounted.extend(cfiles)
    if Counter(accounted) != Counter(diff_files):
        raise VerdictRecordError("verdict file %s always_review chunks do not match diff_files" % path_label)

    for seat in data["review_evidence"]:
        entries = seat.get("chunks")
        if entries is None:
            if seat.get("status") == "completed" and chunk_count > 1:
                raise VerdictRecordError("verdict file %s seat %s missing multi-chunk captures" % (path_label, seat["seat_id"]))
            continue
        if chunk_count == 1 or len(entries) != chunk_count:
            raise VerdictRecordError("verdict file %s seat %s chunk count mismatch" % (path_label, seat["seat_id"]))
        for entry, chunk in zip(entries, chunks):
            if (
                entry.get("index") != chunk["index"]
                or entry.get("files") != chunk["files"]
                or entry.get("diff_sha256") != chunk["diff_sha256"]
            ):
                raise VerdictRecordError("verdict file %s seat %s chunk metadata mismatch" % (path_label, seat["seat_id"]))

    intent_brief = data.get("intent_brief")
    declared = intent_brief.get("declared_intent", "") if isinstance(intent_brief, dict) else ""
    if not isinstance(declared, str):
        raise VerdictRecordError("verdict file %s invalid intent_brief.declared_intent" % path_label)
    m = _CHUNK_INTENT_RE.search(declared)
    if m:
        idx_1 = int(m.group(1))
        total = int(m.group(2))
        if total < 1 or idx_1 < 1 or idx_1 > total:
            raise VerdictRecordError(
                "verdict file %s invalid chunk index %d of %d" % (path_label, idx_1, total)
            )
        series_index = idx_1 - 1
        series_count = total
    elif "chunk_index" in data or "chunk_count" in data:
        raw_idx = data.get("chunk_index")
        raw_cnt = data.get("chunk_count")
        if (
            isinstance(raw_idx, bool)
            or not isinstance(raw_idx, int)
            or isinstance(raw_cnt, bool)
            or not isinstance(raw_cnt, int)
            or raw_cnt < 1
            or raw_idx < 0
            or raw_idx >= raw_cnt
        ):
            raise VerdictRecordError("verdict file %s invalid chunk_index/chunk_count" % path_label)
        series_index = raw_idx
        series_count = raw_cnt
    else:
        series_index = 0
        series_count = 1

    return list(diff_files), series_index, series_count


def _verify_pr_check_attestation(data, path_label, state_dir=None):
    run_id = data.get("review_run_id")
    if not isinstance(run_id, str) or not _HEX32_RE.fullmatch(run_id):
        raise VerdictRecordError("verdict file %s missing valid pr-check review_run_id" % path_label)
    verdict_path = data.get("verdict_path")
    if not isinstance(verdict_path, str) or not verdict_path.strip():
        raise VerdictRecordError("verdict file %s missing pr-check verdict_path" % path_label)
    decided_by = data.get("decided_by")
    if not isinstance(decided_by, str) or not decided_by.strip():
        raise VerdictRecordError("verdict file %s missing pr-check decided_by" % path_label)
    if "review_seat" in data:
        review_seat = data.get("review_seat")
        if not isinstance(review_seat, str) or not review_seat.strip() or review_seat.strip().lower() == "none":
            raise VerdictRecordError("verdict file %s ran without a model review_seat" % path_label)
    for gate_key in ("layer1_result", "primitives_result"):
        gate_val = data.get(gate_key)
        if not isinstance(gate_val, dict) or gate_val.get("passed") is not True:
            raise VerdictRecordError("verdict file %s failed or missing %s" % (path_label, gate_key))

    anchor_path = _resolve_review_state_dir(state_dir) / "verdict-attestations" / run_id
    try:
        anchor = anchor_path.read_text(encoding="ascii").strip()
    except (OSError, UnicodeDecodeError) as exc:
        raise VerdictRecordError(
            "verdict file %s missing pr-check attestation %s: %s" % (path_label, anchor_path, exc)
        ) from exc
    if not _HEX64_RE.fullmatch(anchor):
        raise VerdictRecordError("verdict file %s malformed attestation digest" % path_label)
    try:
        canonical = json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise VerdictRecordError("verdict file %s non-canonical JSON payload: %s" % (path_label, exc)) from exc
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    if not hmac.compare_digest(digest, anchor):
        raise VerdictRecordError("verdict file %s does not match pr-check pipeline attestation" % path_label)

    seat_ids = _verify_seat_evidence(data.get("review_evidence"), path_label)
    return run_id, seat_ids


def _load_and_validate_verdict_file(path, state_dir=None):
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
    base_sha = data.get("base_sha")
    if not isinstance(base_sha, str) or not _HEX40_RE.match(base_sha.lower()):
        raise VerdictRecordError("verdict file %s invalid base_sha" % path)
    if base_sha.lower() == head_sha.lower():
        raise VerdictRecordError("verdict file %s base_sha equals head_sha" % path)

    raw_pf = data.get("producer_family")
    if raw_pf is not None and (not isinstance(raw_pf, str) or not raw_pf.strip()):
        raise VerdictRecordError("verdict file %s invalid producer_family" % path)
    producer_family = raw_pf.strip() if isinstance(raw_pf, str) else None

    run_id, seat_ids = _verify_pr_check_attestation(data, path, state_dir=state_dir)
    diff_files, chunk_index, chunk_count = _verify_always_review_and_extract_chunks(data, path)

    return {
        "resolved_path": str(resolved),
        "review_run_id": run_id,
        "verdict": verdict,
        "repo_slug": repo_slug,
        "pr_number": pr_number,
        "base_sha": base_sha.lower(),
        "head_sha": head_sha.lower(),
        "diff_sha256": diff_sha256.lower(),
        "diff_files": diff_files,
        "chunk_index": chunk_index,
        "chunk_count": chunk_count,
        "seat_ids": seat_ids,
        "producer_family": producer_family,
    }


def _git_verify_commit(root, sha, env):
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--verify", "--quiet", "%s^{commit}" % sha],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
            env=env,
            timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise VerdictRecordError("git rev-parse failed in %s: %s" % (root, exc)) from exc
    resolved = (proc.stdout or "").strip().lower()
    if proc.returncode != 0 or resolved != sha:
        raise VerdictRecordError("commit %s not found in repository %s" % (sha, root))


def _read_regular_file_bounded(path, max_bytes, label):
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(str(path), flags)
    except OSError as exc:
        raise VerdictRecordError("cannot open %s %s: %s" % (label, path, exc)) from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise VerdictRecordError("%s %s is not a regular file" % (label, path))
        if st.st_size > max_bytes:
            raise VerdictRecordError("%s %s exceeds %d bytes" % (label, path, max_bytes))
        chunks = []
        total = 0
        while True:
            buf = os.read(fd, 65536)
            if not buf:
                break
            total += len(buf)
            if total > max_bytes:
                raise VerdictRecordError("%s %s exceeds %d bytes" % (label, path, max_bytes))
            chunks.append(buf)
        return b"".join(chunks)
    except OSError as exc:
        raise VerdictRecordError("cannot read %s %s: %s" % (label, path, exc)) from exc
    finally:
        os.close(fd)


def _load_chunk_diffs(chunk_diffs):
    if not chunk_diffs:
        return {}
    by_sha = {}
    seen_paths = set()
    for raw_path in chunk_diffs:
        if not isinstance(raw_path, (str, Path)) or not str(raw_path):
            raise VerdictRecordError("invalid --chunk-diff path")
        try:
            resolved = Path(raw_path).resolve()
        except OSError as exc:
            raise VerdictRecordError("cannot resolve chunk diff %s: %s" % (raw_path, exc)) from exc
        if resolved in seen_paths:
            raise VerdictRecordError("duplicate --chunk-diff file: %s" % resolved)
        seen_paths.add(resolved)
        raw_bytes = _read_regular_file_bounded(resolved, _MAX_CHUNK_DIFF_BYTES, "chunk diff")
        norm = _normalize_patch_text(raw_bytes.decode("utf-8", errors="replace"))
        digest = hashlib.sha256(norm.encode("utf-8", errors="replace")).hexdigest()
        if digest in by_sha:
            raise VerdictRecordError(
                "duplicate chunk diff content (sha256 %s) across --chunk-diff files" % digest[:12]
            )
        by_sha[digest] = {"resolved_path": str(resolved), "norm_text": norm}
    return by_sha


def _parse_single_file_unified_diff(norm_text, label):
    if not norm_text or not norm_text.endswith("\n"):
        raise VerdictRecordError("%s is empty or missing trailing newline" % label)
    lines = norm_text[:-1].split("\n")
    if not lines or not lines[0].startswith("diff --git "):
        raise VerdictRecordError("%s missing diff --git header" % label)
    diff_git_line = lines[0]
    minus_header = None
    plus_header = None
    non_index_headers = []
    i = 1
    while i < len(lines) and not lines[i].startswith("@@ "):
        hdr = lines[i]
        if hdr.startswith("diff --git "):
            raise VerdictRecordError("%s contains multiple file diffs" % label)
        if hdr == "GIT binary patch" or hdr.startswith("Binary files "):
            raise VerdictRecordError("%s is a binary diff; hunk slices require unified text diff" % label)
        if hdr.startswith("--- "):
            if minus_header is not None:
                raise VerdictRecordError("%s has duplicate --- header" % label)
            minus_header = hdr
        elif hdr.startswith("+++ "):
            if plus_header is not None:
                raise VerdictRecordError("%s has duplicate +++ header" % label)
            plus_header = hdr
        if not hdr.startswith("index "):
            non_index_headers.append(hdr)
        i += 1
    if minus_header is None or plus_header is None or i >= len(lines):
        raise VerdictRecordError("%s has no unified diff hunks" % label)

    changed = []
    ctx_map = {}
    ctx_no_eol = set()
    while i < len(lines):
        m = _HUNK_HEADER_RE.match(lines[i])
        if not m:
            raise VerdictRecordError("%s has unexpected line outside hunk" % label)
        old_start = int(m.group(1))
        old_count = int(m.group(2)) if m.group(2) is not None else 1
        new_start = int(m.group(3))
        new_count = int(m.group(4)) if m.group(4) is not None else 1
        if (old_count > 0 and old_start < 1) or (new_count > 0 and new_start < 1):
            raise VerdictRecordError("%s has invalid hunk start coordinates" % label)
        i += 1
        old_seen = 0
        new_seen = 0
        old_ln = old_start
        new_ln = new_start
        last_op = None
        while i < len(lines) and (old_seen < old_count or new_seen < new_count):
            ln = lines[i]
            if ln.startswith(" "):
                if old_seen >= old_count or new_seen >= new_count:
                    raise VerdictRecordError("%s hunk context exceeds declared line count" % label)
                coord = (old_ln, new_ln)
                if coord in ctx_map and ctx_map[coord] != ln[1:]:
                    raise VerdictRecordError("%s has conflicting context line at %r" % (label, coord))
                ctx_map[coord] = ln[1:]
                old_ln += 1
                new_ln += 1
                old_seen += 1
                new_seen += 1
                last_op = " "
                i += 1
            elif ln.startswith("-"):
                if old_seen >= old_count:
                    raise VerdictRecordError("%s hunk deletions exceed declared old count" % label)
                changed.append(("-", old_ln, ln[1:]))
                old_ln += 1
                old_seen += 1
                last_op = "-"
                i += 1
            elif ln.startswith("+"):
                if new_seen >= new_count:
                    raise VerdictRecordError("%s hunk additions exceed declared new count" % label)
                changed.append(("+", new_ln, ln[1:]))
                new_ln += 1
                new_seen += 1
                last_op = "+"
                i += 1
            elif ln == "\\ No newline at end of file":
                if last_op is None or last_op == "\\":
                    raise VerdictRecordError("%s has misplaced no-newline marker" % label)
                if last_op == "-":
                    changed.append(("-\\", old_ln - 1, ""))
                elif last_op == "+":
                    changed.append(("+\\", new_ln - 1, ""))
                else:
                    ctx_no_eol.add((old_ln - 1, new_ln - 1))
                last_op = "\\"
                i += 1
            else:
                raise VerdictRecordError("%s has malformed hunk body line" % label)
        if old_seen != old_count or new_seen != new_count:
            raise VerdictRecordError("%s hunk truncated before declared line count" % label)
        if i < len(lines) and lines[i] == "\\ No newline at end of file":
            if last_op is None or last_op == "\\":
                raise VerdictRecordError("%s has misplaced trailing no-newline marker" % label)
            if last_op == "-":
                changed.append(("-\\", old_ln - 1, ""))
            elif last_op == "+":
                changed.append(("+\\", new_ln - 1, ""))
            else:
                ctx_no_eol.add((old_ln - 1, new_ln - 1))
            i += 1
    if not changed:
        raise VerdictRecordError("%s contains no changed lines" % label)
    return {
        "diff_git_line": diff_git_line,
        "minus_header": minus_header,
        "plus_header": plus_header,
        "non_index_headers": non_index_headers,
        "changed": changed,
        "ctx_map": ctx_map,
        "ctx_no_eol": ctx_no_eol,
    }


def _git_diff_norm(root, env, diff_range, paths, label):
    cmd = [
        "git", "--literal-pathspecs", "-C", str(root),
        "diff", "--ignore-submodules=none", "--binary", diff_range,
    ]
    if paths is not None:
        cmd.append("--")
        cmd.extend(paths)
    try:
        diff_proc = subprocess.run(
            cmd,
            capture_output=True,
            stdin=subprocess.DEVNULL,
            env=env,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise VerdictRecordError("git diff failed for %s: %s" % (label, exc)) from exc
    if diff_proc.returncode != 0:
        raise VerdictRecordError("git diff exited %d for %s" % (diff_proc.returncode, label))
    return _normalize_patch_text(diff_proc.stdout.decode("utf-8", errors="replace"))


def _verify_hunk_split_file(file_path, file_records, chunk_diff_map, whole_norm):
    whole = _parse_single_file_unified_diff(whole_norm, "recomputed diff for %s" % file_path)
    whole_headers = set(whole["non_index_headers"])
    seen_headers = set()
    combined_changed = []
    for rec in file_records:
        if rec["diff_files"] != [file_path]:
            raise VerdictRecordError(
                "verdict file %s mixes hunk-split file %s with other files"
                % (rec["resolved_path"], file_path)
            )
        cd = chunk_diff_map.get(rec["diff_sha256"])
        if cd is None:
            raise VerdictRecordError(
                "verdict file %s covers hunk-split file %s (sha256 %s) without a matching --chunk-diff"
                % (rec["resolved_path"], file_path, rec["diff_sha256"][:12])
            )
        parsed = _parse_single_file_unified_diff(cd["norm_text"], cd["resolved_path"])
        if (
            parsed["diff_git_line"] != whole["diff_git_line"]
            or parsed["minus_header"] != whole["minus_header"]
            or parsed["plus_header"] != whole["plus_header"]
            or not set(parsed["non_index_headers"]).issubset(whole_headers)
        ):
            raise VerdictRecordError(
                "chunk diff %s header does not match recomputed diff for %s"
                % (cd["resolved_path"], file_path)
            )
        seen_headers.update(parsed["non_index_headers"])
        for coord, txt in parsed["ctx_map"].items():
            if coord not in whole["ctx_map"] or whole["ctx_map"][coord] != txt:
                raise VerdictRecordError(
                    "chunk diff %s context line at %r does not match recomputed diff for %s"
                    % (cd["resolved_path"], coord, file_path)
                )
        if not parsed["ctx_no_eol"].issubset(whole["ctx_no_eol"]):
            raise VerdictRecordError(
                "chunk diff %s no-newline context does not match recomputed diff for %s"
                % (cd["resolved_path"], file_path)
            )
        combined_changed.extend(parsed["changed"])

    if seen_headers != whole_headers:
        raise VerdictRecordError(
            "chunk diffs for %s omit file-header metadata from recomputed diff" % file_path
        )
    if combined_changed != whole["changed"]:
        raise VerdictRecordError(
            "chunk diffs for %s do not cover recomputed whole-file diff without gap or overlap"
            % file_path
        )


def _recompute_and_verify_diffs(records, repo_root=None, chunk_diffs=None):
    chunk_diff_map = _load_chunk_diffs(chunk_diffs)
    record_shas = [r["diff_sha256"] for r in records]
    if len(records) > 1 and len(set(record_shas)) != len(records):
        raise VerdictRecordError("duplicate diff_sha256 across chunk verdict files")
    unmatched_diffs = sorted(set(chunk_diff_map) - set(record_shas))
    if unmatched_diffs:
        bad = chunk_diff_map[unmatched_diffs[0]]
        raise VerdictRecordError(
            "chunk diff %s sha256 %s does not match any verdict diff_sha256"
            % (bad["resolved_path"], unmatched_diffs[0][:12])
        )

    root = _resolve_repo_root(repo_root)
    env = _scrubbed_git_env()
    base_sha = records[0]["base_sha"]
    head_sha = records[0]["head_sha"]

    _git_verify_commit(root, base_sha, env)
    _git_verify_commit(root, head_sha, env)

    try:
        anc = subprocess.run(
            ["git", "-C", str(root), "merge-base", "--is-ancestor", base_sha, head_sha],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
            env=env,
            timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise VerdictRecordError("git merge-base failed in %s: %s" % (root, exc)) from exc
    if anc.returncode != 0:
        raise VerdictRecordError(
            "base_sha %s is not an ancestor of head_sha %s in %s" % (base_sha[:12], head_sha[:12], root)
        )

    diff_range = "%s...%s" % (base_sha, head_sha)
    try:
        names_proc = subprocess.run(
            [
                "git", "--literal-pathspecs", "-C", str(root),
                "diff", "--ignore-submodules=none", "--name-only", "-z", diff_range,
            ],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
            env=env,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise VerdictRecordError("git diff --name-only failed in %s: %s" % (root, exc)) from exc
    if names_proc.returncode != 0:
        raise VerdictRecordError(
            "git diff --name-only %s failed (rc=%d)" % (diff_range, names_proc.returncode)
        )
    changed_files = [entry for entry in (names_proc.stdout or "").split("\x00") if entry]
    if not changed_files:
        raise VerdictRecordError("diff range %s has no changed files" % diff_range)

    reviewed_all = [f for rec in records for f in rec["diff_files"]]
    file_counts = Counter(reviewed_all)
    if set(reviewed_all) != set(changed_files):
        missing = sorted(set(changed_files) - set(reviewed_all))
        extra = sorted(set(reviewed_all) - set(changed_files))
        raise VerdictRecordError(
            "verdict files do not cover exact PR changed files (missing=%r, extra=%r)" % (missing, extra)
        )

    hunk_split_files = [f for f in dict.fromkeys(reviewed_all) if file_counts[f] > 1]
    hunk_split_set = set(hunk_split_files)

    for rec in records:
        if any(f in hunk_split_set for f in rec["diff_files"]):
            if len(rec["diff_files"]) != 1:
                raise VerdictRecordError(
                    "verdict file %s mixes hunk-split and other files in always_review.diff_files"
                    % rec["resolved_path"]
                )
            continue
        paths = rec["diff_files"] if len(records) > 1 else None
        norm = _git_diff_norm(root, env, diff_range, paths, rec["resolved_path"])
        recomputed = hashlib.sha256(norm.encode("utf-8", errors="replace")).hexdigest()
        if recomputed != rec["diff_sha256"]:
            raise VerdictRecordError(
                "verdict file %s diff_sha256 %s does not match recomputed diff %s for head %s"
                % (rec["resolved_path"], rec["diff_sha256"][:12], recomputed[:12], head_sha[:12])
            )

    for file_path in hunk_split_files:
        file_records = [rec for rec in records if file_path in rec["diff_files"]]
        whole_norm = _git_diff_norm(root, env, diff_range, [file_path], file_path)
        _verify_hunk_split_file(file_path, file_records, chunk_diff_map, whole_norm)


def collect_approved_verdicts(verdict_files, repo_root=None, state_dir=None, chunk_diffs=None):
    """Validate all pr-check verdict files and return aggregated whole-PR metadata."""
    if not verdict_files:
        raise VerdictRecordError("at least one --verdict-file is required")
    seen_paths = set()
    seen_runs = set()
    records = []
    for vf in verdict_files:
        rec = _load_and_validate_verdict_file(vf, state_dir=state_dir)
        if rec["resolved_path"] in seen_paths:
            raise VerdictRecordError("duplicate verdict file: %s" % rec["resolved_path"])
        seen_paths.add(rec["resolved_path"])
        if rec["review_run_id"] in seen_runs:
            raise VerdictRecordError("duplicate review_run_id across verdict files: %s" % rec["review_run_id"])
        seen_runs.add(rec["review_run_id"])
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
        if rec["base_sha"] != first["base_sha"]:
            raise VerdictRecordError(
                "verdict file %s base_sha %s does not match %s base_sha %s"
                % (rec["resolved_path"], rec["base_sha"][:12], first["resolved_path"], first["base_sha"][:12])
            )
        if rec["chunk_count"] != first["chunk_count"]:
            raise VerdictRecordError(
                "verdict file %s chunk_count %d does not match expected %d"
                % (rec["resolved_path"], rec["chunk_count"], first["chunk_count"])
            )

    expected_chunks = first["chunk_count"]
    seen_indices = [r["chunk_index"] for r in records]
    if len(records) != expected_chunks or set(seen_indices) != set(range(expected_chunks)):
        missing = sorted(set(range(expected_chunks)) - set(seen_indices))
        raise VerdictRecordError(
            "incomplete or duplicate chunk set: got indices %r for chunk_count=%d (missing=%r)"
            % (seen_indices, expected_chunks, missing)
        )

    records.sort(key=lambda r: r["chunk_index"])
    pfs = {r["producer_family"] for r in records if r.get("producer_family") is not None}
    if len(pfs) > 1:
        raise VerdictRecordError("conflicting producer_family across chunk verdict files: %r" % sorted(pfs))
    seat_ids = list(dict.fromkeys(sid for r in records for sid in r.get("seat_ids", ())))
    _recompute_and_verify_diffs(records, repo_root=repo_root, chunk_diffs=chunk_diffs)

    first = records[0]
    return {
        "repo_slug": first["repo_slug"],
        "pr_number": first["pr_number"],
        "base_sha": first["base_sha"],
        "head_sha": first["head_sha"],
        "diff_sha256": first["diff_sha256"],
        "diff_sha256s": [r["diff_sha256"] for r in records],
        "verdict_paths": [r["resolved_path"] for r in records],
        "review_run_ids": [r["review_run_id"] for r in records],
        "seat_ids": seat_ids,
        "producer_family": next(iter(pfs), None),
    }


def _compute_ledger_row_sha256(*, seq, timestamp, kind, actor, payload, prev_sha256):
    canonical_body = {
        "seq": seq,
        "timestamp": timestamp,
        "kind": kind,
        "actor": actor,
        "payload": payload,
        "prev_sha256": prev_sha256,
    }
    serialized = json.dumps(canonical_body, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def _read_verified_ledger_rows(ledger_path):
    """Verify full hash chain from genesis and return (next_seq, prev_sha256, rows)."""
    p = Path(ledger_path)
    if not p.exists():
        return 1, _GENESIS_HASH, []
    if not p.is_file():
        raise VerdictRecordError("existing ledger path %s is not a regular file" % p)
    try:
        raw_bytes = p.read_bytes()
        text = raw_bytes.decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise VerdictRecordError("cannot read existing ledger %s: %s" % (p, exc)) from exc
    if raw_bytes and not raw_bytes.endswith(b"\n"):
        raise VerdictRecordError("existing ledger %s does not end in a newline" % p)

    expected_seq = 1
    expected_prev = _GENESIS_HASH
    parsed_rows = []
    for lineno, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except (ValueError, RecursionError) as exc:
            raise VerdictRecordError("existing ledger %s line %d invalid JSON: %s" % (p, lineno, exc)) from exc
        if not isinstance(row, dict):
            raise VerdictRecordError("existing ledger %s line %d is not a JSON object" % (p, lineno))
        missing = _REQUIRED_LEDGER_KEYS - set(row.keys())
        extra = set(row.keys()) - _REQUIRED_LEDGER_KEYS
        if missing or extra:
            raise VerdictRecordError(
                "existing ledger %s line %d schema keys invalid (missing=%r, extra=%r)"
                % (p, lineno, sorted(missing), sorted(extra))
            )
        seq = row["seq"]
        timestamp = row["timestamp"]
        kind = row["kind"]
        actor = row["actor"]
        payload = row["payload"]
        prev_hash = row["prev_sha256"]
        row_hash = row["sha256"]

        if isinstance(seq, bool) or not isinstance(seq, int) or seq != expected_seq:
            raise VerdictRecordError(
                "existing ledger %s line %d expected seq=%d, got %r" % (p, lineno, expected_seq, seq)
            )
        if not isinstance(timestamp, str) or not timestamp.strip():
            raise VerdictRecordError("existing ledger %s line %d invalid timestamp" % (p, lineno))
        if not isinstance(kind, str) or not kind.strip():
            raise VerdictRecordError("existing ledger %s line %d invalid kind" % (p, lineno))
        if not isinstance(actor, str) or not actor.strip():
            raise VerdictRecordError("existing ledger %s line %d invalid actor" % (p, lineno))
        if not isinstance(payload, dict):
            raise VerdictRecordError("existing ledger %s line %d payload must be a JSON object" % (p, lineno))
        if not isinstance(prev_hash, str) or not _HEX64_RE.fullmatch(prev_hash):
            raise VerdictRecordError("existing ledger %s line %d invalid prev_sha256 format" % (p, lineno))
        if prev_hash != expected_prev:
            raise VerdictRecordError(
                "existing ledger %s line %d prev_sha256 mismatch (expected %s, got %s)"
                % (p, lineno, expected_prev[:12], prev_hash[:12])
            )
        if not isinstance(row_hash, str) or not _HEX64_RE.fullmatch(row_hash):
            raise VerdictRecordError("existing ledger %s line %d invalid sha256 format" % (p, lineno))
        computed = _compute_ledger_row_sha256(
            seq=seq,
            timestamp=timestamp,
            kind=kind,
            actor=actor,
            payload=payload,
            prev_sha256=prev_hash,
        )
        if row_hash != computed:
            raise VerdictRecordError(
                "existing ledger %s line %d sha256 mismatch (expected %s, got %s)"
                % (p, lineno, computed[:12], row_hash[:12])
            )
        expected_prev = row_hash
        expected_seq += 1
        parsed_rows.append(row)

    return expected_seq, expected_prev, parsed_rows


def _read_existing_ledger_tail(ledger_path):
    next_seq, prev_sha256, _rows = _read_verified_ledger_rows(ledger_path)
    return next_seq, prev_sha256


def append_review_run(verdict_files, ledger_path, actor="aesop-review", repo_root=None,
                      state_dir=None, chunk_diffs=None):
    """Validate pr-check verdict files + ledger and append one review_run row under .append.lock."""
    if not isinstance(actor, str) or not actor.strip():
        raise VerdictRecordError("actor must be a non-empty string")
    clean_actor = actor.strip()
    summary = collect_approved_verdicts(
        verdict_files, repo_root=repo_root, state_dir=state_dir, chunk_diffs=chunk_diffs
    )

    target = Path(ledger_path)
    if target.is_symlink():
        raise VerdictRecordError("ledger path must not be a symlink: %s" % target)
    if target.exists() and not target.is_file():
        raise VerdictRecordError("ledger path %s is not a regular file" % target)
    target.parent.mkdir(parents=True, exist_ok=True)

    payload = {
        "schema_version": ACR_VERDICT_SCHEMA_VERSION,
        "trusted": True,
        "verdict": "APPROVED",
        "stage": "pr_review",
        "layer1_passed": True,
        "repo_slug": summary["repo_slug"],
        "pr_number": summary["pr_number"],
        "base_sha": summary["base_sha"],
        "head_sha": summary["head_sha"],
        "diff_sha256": summary["diff_sha256"],
        "diff_sha256s": summary["diff_sha256s"],
        "verdict_paths": summary["verdict_paths"],
        "review_run_ids": summary["review_run_ids"],
        "seat_ids": summary["seat_ids"],
        "producer_family": summary["producer_family"],
    }

    try:
        with _append_lock(target.parent.resolve()):
            if target.is_symlink() or (target.exists() and not target.is_file()):
                raise VerdictRecordError("ledger path %s is invalid or symlink" % target)
            next_seq, prev_sha256 = _read_existing_ledger_tail(target)
            timestamp = datetime.now(timezone.utc).isoformat()
            row_sha256 = _compute_ledger_row_sha256(
                seq=next_seq,
                timestamp=timestamp,
                kind="review_run",
                actor=clean_actor,
                payload=payload,
                prev_sha256=prev_sha256,
            )
            body = {
                "seq": next_seq,
                "timestamp": timestamp,
                "kind": "review_run",
                "actor": clean_actor,
                "payload": payload,
                "prev_sha256": prev_sha256,
                "sha256": row_sha256,
            }
            with target.open("a", encoding="utf-8", newline="\n") as fh:
                fh.write(json.dumps(body) + "\n")
                fh.flush()
                os.fsync(fh.fileno())
    except StoreError as exc:
        raise VerdictRecordError("cannot acquire ledger append lock for %s: %s" % (target, exc)) from exc

    return body


def _verify_legacy_row_provenance(row, root, state_dir):
    payload = row["payload"]
    if row.get("actor") != "aesop-review" or payload.get("stage") != "pr_review":
        raise VerdictRecordError("unverified actor or stage on seq=%s" % row.get("seq"))
    if evaluate_review_run_verdict({**row, "payload": {**payload, "trusted": True}})[1] != "APPROVED":
        raise VerdictRecordError("legacy row rejected by trust/provenance check on seq=%s" % row.get("seq"))
    raw_base, raw_head, raw_diff = payload.get("base_sha"), payload.get("head_sha"), payload.get("diff_sha256")
    base_sha = raw_base.strip(_JS_TRIM).lower() if isinstance(raw_base, str) else ""
    head_sha = raw_head.strip(_JS_TRIM).lower() if isinstance(raw_head, str) else ""
    diff_sha = raw_diff.strip(_JS_TRIM).lower() if isinstance(raw_diff, str) else ""
    if not _HEX40_RE.fullmatch(base_sha) or not _HEX40_RE.fullmatch(head_sha) or base_sha == head_sha or not _HEX64_RE.fullmatch(diff_sha):
        raise VerdictRecordError("invalid SHAs on seq=%s" % row.get("seq"))
    cpaths = payload.get("chunk_diff_paths")
    if "chunk_diff_paths" in payload and (not isinstance(cpaths, list) or not cpaths or not all(isinstance(x, str) and x.strip() for x in cpaths)):
        raise VerdictRecordError("invalid chunk_diff_paths on seq=%s" % row.get("seq"))
    if "verdict_paths" in payload:
        vpaths = payload.get("verdict_paths")
        if not isinstance(vpaths, list) or not vpaths or not all(isinstance(x, str) and x.strip() for x in vpaths):
            raise VerdictRecordError("invalid verdict_paths on seq=%s" % row.get("seq"))
    else:
        rids = payload["review_run_ids"] if "review_run_ids" in payload else ([payload["review_run_id"]] if "review_run_id" in payload else None)
        if not isinstance(rids, list) or not rids or not all(isinstance(x, str) and _HEX32_RE.fullmatch(x.strip(_JS_TRIM).lower()) for x in rids):
            raise VerdictRecordError("missing attested verdict_paths or review_run_ids on seq=%s" % row.get("seq"))
        sdir = _resolve_review_state_dir(state_dir)
        vpaths = [str(sdir / "runs" / x.strip(_JS_TRIM).lower() / "verdict.json") for x in rids]
    summary = collect_approved_verdicts(vpaths, repo_root=root, state_dir=state_dir, chunk_diffs=cpaths)
    if (summary["repo_slug"].strip(_JS_TRIM).lower(), summary["pr_number"], summary["base_sha"], summary["head_sha"], summary["diff_sha256"]) != (
        payload["repo_slug"].strip(_JS_TRIM).lower(), _json_safe_int(payload.get("pr_number")), base_sha, head_sha, diff_sha
    ):
        raise VerdictRecordError("verdict summary mismatch on seq=%s" % row.get("seq"))
    if "diff_sha256s" in payload:
        raw_ds = payload.get("diff_sha256s")
        if not isinstance(raw_ds, list) or not all(isinstance(x, str) for x in raw_ds) or [x.strip(_JS_TRIM).lower() for x in raw_ds] != summary["diff_sha256s"]:
            raise VerdictRecordError("diff_sha256s mismatch on seq=%s" % row.get("seq"))
    if "review_run_ids" in payload:
        raw_rids = payload.get("review_run_ids")
        if not isinstance(raw_rids, list) or not all(isinstance(x, str) for x in raw_rids) or [x.strip(_JS_TRIM).lower() for x in raw_rids] != summary["review_run_ids"]:
            raise VerdictRecordError("review_run_ids mismatch on seq=%s" % row.get("seq"))
    if "review_run_id" in payload:
        raw_rid = payload.get("review_run_id")
        if not isinstance(raw_rid, str) or [raw_rid.strip(_JS_TRIM).lower()] != summary["review_run_ids"]:
            raise VerdictRecordError("review_run_id mismatch on seq=%s" % row.get("seq"))
    return {
        "schema_version": ACR_VERDICT_SCHEMA_VERSION, "trusted": True, "verdict": "APPROVED",
        "stage": "pr_review", "layer1_passed": True, "repo_slug": summary["repo_slug"],
        "pr_number": summary["pr_number"], "base_sha": summary["base_sha"], "head_sha": summary["head_sha"],
        "diff_sha256": summary["diff_sha256"], "diff_sha256s": summary["diff_sha256s"],
        "verdict_paths": summary["verdict_paths"], "review_run_ids": summary["review_run_ids"],
        "seat_ids": summary["seat_ids"], "producer_family": summary["producer_family"],
        "migrated_from_seq": row["seq"],
        "provenance": {"trusted": True, "source": "verified_ledger_migration",
                       "migrated_from_seq": row["seq"], "migrated_from_sha256": row["sha256"]},
    }


def migrate_legacy_verdict_rows(ledger_path, actor="aesop-review", repo_root=None, state_dir=None):
    """Verify provenance on latest unflagged APPROVED review_run rows and append trusted v1 rows."""
    if not isinstance(actor, str) or not actor.strip(_JS_TRIM) or actor.strip(_JS_TRIM).lower() == "reconcile-pr":
        raise VerdictRecordError("invalid migration actor")
    clean_actor = actor.strip(_JS_TRIM)
    target = Path(ledger_path)
    if target.is_symlink():
        raise VerdictRecordError("ledger path must not be a symlink: %s" % target)
    root = _resolve_repo_root(repo_root)
    migrated, skipped = [], []
    try:
        with _append_lock(target.parent.resolve()):
            if target.is_symlink() or not target.is_file():
                raise VerdictRecordError("ledger does not exist or is invalid: %s" % target)
            next_seq, prev_sha, rows = _read_verified_ledger_rows(target)
            latest = {}
            for r in rows:
                key, _ = evaluate_review_run_verdict(r)
                if key is not None:
                    latest[key] = r
            to_write = []
            for r in sorted(latest.values(), key=lambda item: item["seq"]):
                pl = r["payload"]
                if "trusted" in pl or pl.get("verdict") != "APPROVED":
                    continue
                try:
                    new_pl = _verify_legacy_row_provenance(r, root, state_dir)
                except VerdictRecordError as exc:
                    skipped.append((r["seq"], str(exc)))
                    continue
                ts = datetime.now(timezone.utc).isoformat()
                rh = _compute_ledger_row_sha256(seq=next_seq, timestamp=ts, kind="review_run", actor=clean_actor, payload=new_pl, prev_sha256=prev_sha)
                body = {"seq": next_seq, "timestamp": ts, "kind": "review_run", "actor": clean_actor, "payload": new_pl, "prev_sha256": prev_sha, "sha256": rh}
                to_write.append(body)
                migrated.append(body)
                prev_sha, next_seq = rh, next_seq + 1
            if to_write:
                with target.open("a", encoding="utf-8", newline="\n") as fh:
                    for b in to_write:
                        fh.write(json.dumps(b) + "\n")
                    fh.flush()
                    os.fsync(fh.fileno())
    except StoreError as exc:
        raise VerdictRecordError("cannot acquire ledger append lock for %s: %s" % (target, exc)) from exc
    return migrated, skipped


def main(argv=None):
    parser = argparse.ArgumentParser(description="Append or provenance-migrate APPROVED review_run rows in .aesop-review/ledger.jsonl.")
    parser.add_argument("--verdict-file", action="append", default=None,
                        help="Path to an aesop-review pr-check verdict JSON file (repeatable for chunks).")
    parser.add_argument("--migrate-legacy", action="store_true",
                        help="Provenance-verify unflagged historical APPROVED rows and append schema v1 trusted rows.")
    parser.add_argument("--chunk-diff", action="append", default=None,
                        help="Path to a chunk diff file for hunk-split chunk verification (repeatable).")
    parser.add_argument("--ledger", default=None,
                        help="Target review ledger path (defaults to $AESOP_REVIEW_LEDGER or primary .aesop-review/ledger.jsonl).")
    parser.add_argument("--repo-root", default=None,
                        help="Git repository root used to verify commits and recompute PR diff hashes.")
    parser.add_argument("--actor", default="aesop-review",
                        help="Ledger actor field (default: aesop-review).")
    args = parser.parse_args(argv)

    try:
        if bool(args.migrate_legacy) == bool(args.verdict_file):
            raise VerdictRecordError("specify exactly one of --verdict-file or --migrate-legacy")
        if args.migrate_legacy and args.chunk_diff:
            raise VerdictRecordError("--chunk-diff cannot be combined with --migrate-legacy")
        ledger_path = resolve_ledger_path(ledger_arg=args.ledger, checkout_root=args.repo_root)
        if args.migrate_legacy:
            migrated, skipped = migrate_legacy_verdict_rows(ledger_path, actor=args.actor, repo_root=args.repo_root)
            print("MIGRATED count=%d skipped=%d ledger=%s" % (len(migrated), len(skipped), ledger_path))
            return 0
        row = append_review_run(args.verdict_file, ledger_path, actor=args.actor, repo_root=args.repo_root, chunk_diffs=args.chunk_diff)
    except (VerdictRecordError, OSError) as exc:
        msg = " ".join(str(exc).splitlines()).strip()
        print("ERROR: %s" % msg, file=sys.stderr)
        return 1

    pl = row["payload"]
    print(
        "RECORDED seq=%d %s PR#%d head=%s ledger=%s"
        % (row["seq"], pl["repo_slug"], pl["pr_number"], pl["head_sha"][:12], ledger_path)
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
