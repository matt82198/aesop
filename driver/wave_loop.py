#!/usr/bin/env python3
"""Wave loop engine: orchestrates a full multi-item wave through AgentDriver backends.

This module implements Step 3 of the driver integration plan: a Python wave engine
that mirrors the phase sequence from wave-flat-dispatch.template.mjs but runs
offline against AgentDriver backends (Claude Code, Codex, open-model, etc.).

Phases (mirror the template):
  1. Preflight ownership guard: check no two items share an ownsFiles path (per-repo)
  2. Resolve policy ONCE: call verification_policy(caps) and use the returned
     knobs for repair_cap, spot_check_frac, require_adversarial_review
  3. Cost-ceiling gate (fail-closed): before build and before each repair round,
     check spend against ceiling; abort if tripped
  4. Build (PARALLEL): use ThreadPoolExecutor to dispatch items concurrently,
     running each item's test, honoring disjoint ownership
  5. Bounded repair: for failed items, retry with test output appended to prompt,
     up to policy's repair_cap rounds
  5.5. Exact-gate re-runs (fake-green detection): verify sampled verified items
     by re-running testCmd; flip verified=False on gate failure
  5.75. Adversarial review (standard, opt-out, sampled): dispatch reviewer per
     verified item (sampled by manifest adversarial_review.sample_frac); route
     refutations back to repair queue (re-enter once, bounded by repair_cap)
  6. Orchestrator final-catch (HS-2): if configured seat, route final_catch
     decision per verified item through swapped backend; route blocks to quarantine
  7. Per-repo ship: if git config given, group items by repo and run the git
     sequence (add [repo-relative files], commit, push) separately for each repo,
     with expectTopLevel guard verified PER REPO before any write

PHASE 1 (CROSS-REPO) SCOPE:
  - Manifest items support optional `repo` field (absolute path, must exist, resolved)
  - Preflight validates repo exists and rejects non-absolute paths (fail-closed)
  - Ownership disjointness is per-repo (same file in different repos is NOT a conflict)
  - Ship phase respects repo boundaries: one commit per repo, each repo's cwd
  - Journal keys include repo context (safe-slug of repo basename + item slug)
  - Shipped items reported per-repo in the Report JSON
  - Phase-2 (future): per-repo secret-scan gate, per-repo branch rules, multi-box state

HONESTY GUARANTEE:
  - Verified = True ONLY if the item's test passed (exit code 0 from run_command).
  - Any exception -> item.verified = False, never a false green.
  - Ownership is enforced at the driver level (dispatch_worker rejects out-of-scope).
  - Verification happens via orchestrator-level exact-gate re-runs and adversarial verify lanes; in-loop enforcement deferred to a later increment.

FAIL-SAFE:
  - Cost-ceiling check: if exceeded, ABORT the wave immediately (return early).
  - Disjoint ownership: any overlap -> ABORT with structured error, no dispatch.
  - Repair cap bounded: never infinite retry loop.
  - Ship phase: per-repo expectTopLevel guard aborts THAT REPO's ship without corrupting others.

stdlib-only, ASCII-only, Windows + Linux safe.
"""

import concurrent.futures
import hashlib
import json
import os
import posixpath
import re
import shlex
import subprocess
import sys
import threading
import time
import uuid
from math import ceil
from pathlib import Path
from typing import Optional, Dict, Any, List, Tuple
from urllib.parse import urlsplit, urlunsplit
from urllib.request import url2pathname

DELIVERY_STATES = ("BUILT", "VERIFIED", "COMMITTED", "PUSHED", "PR_OPEN", "APPROVED", "MERGED", "LANDING_VERIFIED")
_PUSHED_STATES, _OID_RE = frozenset(DELIVERY_STATES[3:]), re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")
_PUSHED_VERIFY_FAILED = "pushed_remote_verify_failed"

# Add driver/ to path for imports.
REPO = Path(__file__).resolve().parent.parent
DRIVER_DIR = REPO / "driver"
if str(DRIVER_DIR) not in sys.path:
    sys.path.insert(0, str(DRIVER_DIR))

from agent_driver import AgentDriver, CommandResult
from proc_util import kill_process_tree, run_shell_bounded
from wave_bridge import build_manifest_item, dispatch_item
from verification_policy import verification_policy
from brief_lint import apply_brief_lint, is_strict
from repeat_failure import (
    build_fresh_prompt,
    needs_fresh_redispatch,
    read_owned_files,
    record_failure,
)

IDENTICAL_FAILURE_REPEAT = "identical-failure-repeat"

# ========================================================================
# Interrupt Seam (Handoff Proof Testing Only)
# ========================================================================
# Minimal, no-op mechanism for testing crash-only resume:
# If _INTERRUPT_AFTER_PHASE env var is set and matches current phase,
# wave returns early with current state. No side effects in normal runs.


def _should_interrupt_at_phase(phase: str) -> bool:
    """Check if wave should interrupt after this phase (no-op for normal runs).

    Args:
        phase: current phase name (e.g., 'build', 'verify', 'repair', 'ship')

    Returns:
        bool: True if AESOP_WAVE_INTERRUPT_AFTER_PHASE matches phase, False otherwise
    """
    interrupt_phase = os.environ.get('AESOP_WAVE_INTERRUPT_AFTER_PHASE')
    if interrupt_phase and interrupt_phase == phase:
        return True
    return False

# Try to import cost_ceiling, halt, and coordination (optional, for safety gates).
try:
    import sys
    TOOLS_DIR = REPO / "tools"
    if str(TOOLS_DIR) not in sys.path:
        sys.path.insert(0, str(TOOLS_DIR))
    import cost_ceiling
except ImportError:
    cost_ceiling = None

try:
    import sys
    TOOLS_DIR = REPO / "tools"
    if str(TOOLS_DIR) not in sys.path:
        sys.path.insert(0, str(TOOLS_DIR))
    import halt
except ImportError:
    halt = None

try:
    STATE_STORE_DIR = REPO / "state_store"
    if str(STATE_STORE_DIR) not in sys.path:
        sys.path.insert(0, str(STATE_STORE_DIR))
    import coordination
except ImportError:
    coordination = None

# File-claim keyspace shared with tools/multi_dispatch.py (multibox.enabled
# selects the atomic ClaimBackend; off selects the advisory instances stream).
try:
    import multibox_config
except ImportError:
    multibox_config = None

try:
    import instance_projection
except ImportError:
    instance_projection = None


# ========================================================================
# Sanitization and Security
# ========================================================================

def _quote_arg(s: str) -> str:
    """Quote an argument for safe shell execution across Windows and POSIX.

    On Windows (cmd.exe), single quotes don't quote; shlex.quote (POSIX-only)
    is unsafe. This function uses subprocess.list2cmdline semantics for Windows
    and shlex.quote for POSIX systems.

    The durable fix is to refactor run_command to accept a list of arguments
    instead of shell=True strings (deferred).

    Args:
        s: the string to quote for shell execution

    Returns:
        str: properly quoted argument safe for shell execution on this OS
    """
    if os.name == 'nt':
        # Windows: forced-quote variant of the MS C runtime argv rules
        # (subprocess.list2cmdline semantics). RS3-W N6: only backslashes
        # that precede a double quote (or the closing quote) are doubled --
        # doubling EVERY backslash turned `src\util.py` into `src\\util.py`
        # and broke `git add` pathspecs for Windows-separator paths.
        if not s:
            return '""'
        out = ['"']
        pending_backslashes = 0
        for ch in s:
            if ch == '\\':
                pending_backslashes += 1
            elif ch == '"':
                # Backslashes before a quote are doubled, then the quote
                # itself is escaped.
                out.append('\\' * (pending_backslashes * 2 + 1))
                out.append('"')
                pending_backslashes = 0
            else:
                out.append('\\' * pending_backslashes)
                out.append(ch)
                pending_backslashes = 0
        # Backslashes before the CLOSING quote must be doubled.
        out.append('\\' * (pending_backslashes * 2))
        out.append('"')
        return ''.join(out)
    else:
        # POSIX: shlex.quote handles all cases safely
        return shlex.quote(s)


def _validate_repo_path(repo: str) -> str:
    """Validate and normalize a repo path to absolute.

    Rejects relative paths, symlink escapes, and non-existent paths (fail-closed).
    Returns the absolute, normalized path if valid.

    Args:
        repo: the repo path to validate

    Returns:
        str: absolute, normalized repo path

    Raises:
        ValueError: if repo is relative, contains .. escape, or path issues
    """
    repo_path = Path(repo).resolve()

    # Ensure the resolved path is absolute (should always be true after resolve())
    if not repo_path.is_absolute():
        raise ValueError(f"repo path must be absolute: {repo}")

    # Verify the path exists (fail-closed)
    if not repo_path.exists():
        raise ValueError(f"repo path does not exist: {repo}")

    return str(repo_path)


def _validate_file_path(file_path: str, repo_root: str) -> None:
    """Validate a file path for safety before git operations.

    Ensures the path is:
    1. Relative (not absolute)
    2. After joining with repo root and resolving, still inside that repo root (no traversal)

    Args:
        file_path: the path to validate (should be repo-relative)
        repo_root: the absolute repo root path

    Raises:
        ValueError: if path is absolute or escapes the repo root
    """
    # Check if path is absolute (reject).
    if Path(file_path).is_absolute():
        raise ValueError(f"file path must be relative, got absolute: {file_path}")

    # Join with repo root and resolve to get the absolute path.
    repo_root_path = Path(repo_root).resolve()
    full_path = (repo_root_path / file_path).resolve()

    # Verify the resolved path is still inside the repo root (reject traversal).
    try:
        # This will raise ValueError if full_path is not relative to repo_root_path
        full_path.relative_to(repo_root_path)
    except ValueError:
        raise ValueError(f"file path escapes repo root: {file_path} (resolved to {full_path}, outside {repo_root_path})")


def _safe_slug(slug: str) -> str:
    """Sanitize a slug to prevent path traversal attacks and enforce filesystem limits.

    Whitelists [A-Za-z0-9_-]+ and rejects or normalizes everything else.
    This prevents '../../../etc/x' style escape attempts when slug is used
    in path joins.

    LENGTH BOUND:
        The returned slug is guaranteed to produce a journal filename (slug + '.json')
        that fits within the 255-byte filesystem limit (stricter than MAX_PATH on
        Windows). The normalized slug is truncated to ~200 characters, leaving room
        for a '-' separator + 8-char hash suffix + '.json' extension.

        When truncation occurs (slug > 200 chars after normalization), a stable
        hash suffix is always appended to preserve uniqueness.

    COLLISION PREVENTION:
        If normalization changed the string (removed characters), appends a stable
        suffix derived from a hash of the raw slug to prevent collisions when two
        different raw slugs normalize to the same value.

    Args:
        slug: the slug to sanitize

    Returns:
        str: sanitized slug with only alphanumeric, underscore, hyphen,
             optionally truncated and with a hash suffix if truncation or
             normalization occurred

    Raises:
        ValueError: if slug is empty or contains only invalid characters
    """
    MAX_NORMALIZED_LEN = 200  # Leaves room for '-' + 8-char hash + '.json' (< 255)

    if not slug:
        raise ValueError("slug cannot be empty")

    # Keep only alphanumeric, underscore, and hyphen
    sanitized = re.sub(r'[^A-Za-z0-9_-]', '', slug)

    if not sanitized:
        raise ValueError(f"slug contains no valid characters: {slug}")

    # Track if we need to append a hash suffix
    needs_suffix = sanitized != slug  # Normalization changed the string

    # Truncate to MAX_NORMALIZED_LEN if necessary; mark for hash suffix
    if len(sanitized) > MAX_NORMALIZED_LEN:
        sanitized = sanitized[:MAX_NORMALIZED_LEN]
        needs_suffix = True  # Always append hash when truncated for uniqueness

    # If normalization or truncation changed the string, append a stable suffix
    if needs_suffix:
        raw_hash = hashlib.sha1(slug.encode()).hexdigest()[:8]
        sanitized = f"{sanitized}-{raw_hash}"

    return sanitized


def _journal_key_for_item(item: Dict[str, Any]) -> str:
    """Generate a collision-free journal key for an item, including repo context.

    For items with a `repo` field, the key is:
      safe-slug(repo-basename) + '--' + safe-slug(item-slug)
    For items without a repo field, the key is:
      safe-slug(item-slug)

    This ensures same-slug items across repos don't collide.

    Args:
        item: dict with slug and optional repo field

    Returns:
        str: sanitized journal key
    """
    slug = item.get("slug", "unknown")
    repo = item.get("repo")

    if repo:
        try:
            # Get the basename of the repo (last component of the path)
            repo_basename = Path(repo).resolve().name
            repo_key = _safe_slug(repo_basename)
        except Exception:
            # Fallback: use the full repo path hashed
            repo_key = _safe_slug(Path(repo).name or "repo")
        item_key = _safe_slug(slug)
        return f"{repo_key}--{item_key}"
    else:
        return _safe_slug(slug)


# ========================================================================
# Wave Recovery: Journal and Resume Support
# ========================================================================

def _item_fingerprint(item: Dict[str, Any]) -> str:
    """Stable identity fingerprint of a manifest item (RS3-W N10).

    Journal entries persist across waves in state_dir. Without an identity
    check, a NEW tracker item that reuses a prior wave's slug would inherit
    that stale entry's verified=True and be silently skipped from build.
    The fingerprint binds a journal entry to the item CONTENT (slug, prompt,
    ownsFiles, testCmd), so resume-skip only applies to the same work.

    Args:
        item: manifest item dict.

    Returns:
        str: hex sha1 over the canonical identity fields.
    """
    basis = {
        "slug": item.get("slug"),
        "prompt": item.get("prompt"),
        "ownsFiles": sorted(str(f) for f in (item.get("ownsFiles") or [])),
        "testCmd": item.get("testCmd"),
    }
    return hashlib.sha1(
        json.dumps(basis, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()


def _write_journal_entry(state_dir: str, slug: str, phase: str, data: Dict[str, Any], repo: str = None) -> bool:
    """Write a journal entry for an item's progress.

    Args:
        state_dir: directory path for state files
        slug: item slug (identifier)
        phase: phase name (e.g., "verified", "failed", "dispatched")
        data: dict with outcome data (verified, testExit, repairs, etc.)
        repo: optional repo path for repo-aware journal keying

    Returns:
        True when the entry was written. False when it was NOT written; the
        reason is always printed to stderr as an explicit
        "journal write failed" line naming the item and phase, so a lost
        recovery entry is never silent.

    Journal is stored as: state_dir/journal/<journal-key>.json with timestamp.
    Journal key includes repo context if provided, to prevent collisions.
    """
    state_path = Path(state_dir)
    journal_dir = state_path / "journal"
    journal_dir.mkdir(parents=True, exist_ok=True)

    # Generate repo-aware journal key.
    try:
        item_stub = {"slug": slug}
        if repo:
            item_stub["repo"] = repo
        journal_key = _journal_key_for_item(item_stub)
    except ValueError as exc:
        # Fail-closed: if key generation fails, skip journaling, but say so.
        print(
            f"journal write failed: slug={slug} phase={phase} "
            f"could not derive journal key ({exc}); entry NOT recorded",
            file=sys.stderr,
        )
        return False

    journal_file = journal_dir / f"{journal_key}.json"
    entry = {
        "slug": slug,
        "repo": repo,
        "phase": phase,
        "timestamp": time.time(),
        **data,
    }

    tmp_file = journal_file.with_name(journal_file.name + ".tmp")
    try:
        # ATOMIC write (RS3-W N10): serialize first, write to a sibling temp
        # file, then os.replace into place. A crash mid-write can no longer
        # leave a torn/malformed entry at the journal path (a torn entry is
        # silently skipped on load, losing the item's recovery state).
        payload = json.dumps(entry, default=str) + "\n"
        tmp_file.write_text(payload)
        os.replace(str(tmp_file), str(journal_file))
    except Exception as exc:
        # Fail-closed: if journal write fails, continue without journaling,
        # but report it. A silent drop means resume re-dispatches the item.
        print(
            f"journal write failed: slug={slug} phase={phase} "
            f"path={journal_file} error={exc!r}; entry NOT recorded, "
            f"resume will re-dispatch this item",
            file=sys.stderr,
        )
        try:
            if tmp_file.exists():
                tmp_file.unlink()
        except Exception:
            pass
        return False
    return True


def _load_journal_state(state_dir: str) -> Dict[str, Dict[str, Any]]:
    """Load journal state from state_dir.

    Reads all JSON files from state_dir/journal/ and returns a dict
    mapping journal_key (repo--slug or just slug) -> journal_entry.

    The entry is looked up by (repo, slug) tuple for resume matching.

    Returns:
        dict mapping journal_key -> {phase, verified, testExit, repo, ...}
        Returns empty dict if journal dir doesn't exist.
    """
    state_path = Path(state_dir)
    journal_dir = state_path / "journal"

    if not journal_dir.exists():
        return {}

    journal_state = {}
    try:
        # Only read files that match the safe slug pattern to avoid traversal attacks.
        for journal_file in journal_dir.glob("[A-Za-z0-9_-]*.json"):
            try:
                entry = json.loads(journal_file.read_text())
                slug = entry.get("slug")
                repo = entry.get("repo")
                if slug:
                    # Use (repo, slug) as a composite key for lookup.
                    # If repo is None, key is just slug.
                    key = (repo, slug)
                    journal_state[key] = entry
            except Exception:
                # Skip malformed entries.
                pass
    except Exception:
        # Fail-closed: if reading fails, return empty state.
        pass

    return journal_state


def _cap_test_output(stdout: str, stderr: str, max_chars: int = 4000) -> str:
    """Cap test output to a reasonable size (tail last ~4000 chars / ~60 lines).

    Combines stdout and stderr, truncates to max_chars from the end,
    preserving the most recent/important output.

    Args:
        stdout: test stdout text
        stderr: test stderr text
        max_chars: maximum characters to keep (default ~4000)

    Returns:
        str: capped test output, or empty string if both are empty
    """
    combined = ""
    if stdout:
        combined += stdout
    if stderr:
        if combined:
            combined += "\n--- STDERR ---\n"
        combined += stderr

    if not combined:
        return ""

    # If under limit, return as-is
    if len(combined) <= max_chars:
        return combined

    # Truncate to last max_chars, preserving tail
    return combined[-max_chars:]


_OWNS_FILE_FORBIDDEN_CHARS = frozenset("\"'&|;<>^%!`$")


def _validate_owns_file_entry(entry: Any) -> str:
    """Validate one ownsFiles entry as a plain relative path (fail-closed).

    ownsFiles values are data. Anything shell-significant (quotes, & | ; < > ^ %
    ! ` $) or any control character (including newline and NUL) is rejected,
    as is an absolute path. Backslash separators are allowed.

    Args:
        entry: the ownsFiles value to check

    Returns:
        str: the entry, unchanged, when it is valid

    Raises:
        ValueError: if the entry is not a plain relative path
    """
    if not isinstance(entry, str) or not entry.strip():
        raise ValueError(f"ownsFiles entry must be a non-empty string, got {entry!r}")
    for ch in entry:
        if ord(ch) < 32 or ord(ch) == 127:
            raise ValueError(f"ownsFiles entry contains a control character (code {ord(ch)}): {entry!r}")
        if ch in _OWNS_FILE_FORBIDDEN_CHARS:
            raise ValueError(f"ownsFiles entry contains forbidden character {ch!r}: {entry!r}")
    if Path(entry).is_absolute() or entry.startswith(("/", "\\")):
        raise ValueError(f"ownsFiles entry must be a relative path, got absolute: {entry!r}")
    return entry


def _run_argv_bounded(argv: List[str], cwd: str, timeout_s: float) -> CommandResult:
    """Run argv directly (shell=False), hard-bounded by timeout_s.

    Mirrors proc_util.run_shell_bounded (own process group/session, whole-tree
    kill on timeout) but takes an argument list, so no shell parses the args.

    Returns:
        CommandResult: exit 124 on timeout, 127 on spawn failure
    """
    popen_kwargs: Dict[str, Any] = {}
    if os.name == "nt":
        popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        popen_kwargs["start_new_session"] = True

    try:
        proc = subprocess.Popen(
            argv,
            cwd=cwd,
            shell=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            **popen_kwargs,
        )
    except OSError as exc:
        return CommandResult(exit_code=127, stdout="", stderr=str(exc))

    try:
        stdout, stderr = proc.communicate(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        kill_process_tree(proc)
        try:
            proc.communicate(timeout=5)
        except (subprocess.TimeoutExpired, ValueError, OSError):
            pass
        return CommandResult(exit_code=124, stdout="", stderr="command timed out")
    return CommandResult(exit_code=proc.returncode, stdout=stdout or "", stderr=stderr or "")


def _get_owned_files_diff(workdir: str, owned_files: List[str], max_chars: int = 8000) -> str:
    """Get git diff of owned files, capped to a reasonable size.

    Runs git diff on the specified files and returns the diff output,
    truncated to max_chars if needed.

    Args:
        workdir: working directory (repo root)
        owned_files: list of owned file paths (repo-relative)
        max_chars: maximum characters to keep (default ~8000)

    Returns:
        str: git diff output for owned files, capped, or empty string if no diff
    """
    if not owned_files:
        return ""

    # Validate every entry BEFORE any process is spawned. ValueError is raised
    # outside the fail-closed handler below so a malformed entry is a loud
    # error, never a silently empty diff.
    for f in owned_files:
        _validate_owns_file_entry(f)

    try:
        # argv list, no shell: ownsFiles entries are never parsed by cmd.exe/sh.
        argv = ["git", "diff", "--"] + [str(f) for f in owned_files]
        result = _run_argv_bounded(argv, cwd=workdir, timeout_s=10)

        if result.exit_code != 0:
            # No diff or git error (not a repo, files not tracked, etc.)
            return ""

        diff_output = result.stdout
        if not diff_output:
            return ""

        # Cap to max_chars from the end (preserve most recent diff hunks)
        if len(diff_output) <= max_chars:
            return diff_output

        return diff_output[-max_chars:]

    except Exception:
        # Fail-closed: any error (timeout, git not found, etc.) -> no diff
        return ""


def _run_and_capture_test_output(
    workdir: str, test_cmd: str, timeout_sec: int = 120
) -> Tuple[str, bool]:
    """Pre-dispatch: run testCmd and capture output if it FAILS.

    This is an optimization for initial dispatch: if testCmd is available and fails
    before dispatch, we capture the failure output and enrich the initial worker
    prompt. This lifted one-shot solve from 43% to 60% in A/B testing.

    Args:
        workdir: working directory (repo root)
        test_cmd: the test command to run (e.g., "python -m unittest discover")
        timeout_sec: bounded timeout in seconds (default ~120s)

    Returns:
        Tuple[str, bool]: (capped_output_if_failed, test_passed)
            - If test passes (exit 0): returns ("", True)
            - If test fails (non-zero exit, except 5): returns (capped_output, False)
            - If exit 5 (pytest no tests collected): returns ("", False) -- no-op
            - If times out or exception: returns ("", False) -- no-op, silent fail
            - If test_cmd is empty: returns ("", False) -- no-op, no test

    NOTE: This returns the FAILURE tail only (strict no-op when test passes).
    Timeout and exceptions are silent (no-op): we never enrich with speculative
    output or error noise. Exit 5 is pytest's "no tests collected" — also no-op.
    The prompt stays byte-identical to today if the test passes pre-dispatch,
    times out, is absent, or exits with code 5.
    """
    if not test_cmd:
        return "", False

    try:
        # Bounded via proc_util: the whole process tree is killed at
        # timeout_sec (exit 124). A plain subprocess.run(shell=True, timeout=)
        # blocked for the full grandchild lifetime on Windows.
        result = run_shell_bounded(test_cmd, cwd=workdir, timeout_s=timeout_sec)

        # Test passed: strict no-op (empty output, don't enrich)
        if result.exit_code == 0:
            return "", True

        # Timeout (124): silent fail-closed (no-op, no enrichment)
        if result.exit_code == 124:
            return "", False

        # Exit 5 (pytest no tests collected): no-op, silent fail
        if result.exit_code == 5:
            return "", False

        # Test failed (other non-zero exit): cap and return the failure output
        failure_output = _cap_test_output(result.stdout, result.stderr)
        return failure_output, False

    except Exception:
        # Any other exception (subprocess not found, shell error, etc.): silent fail
        return "", False


def _should_skip_from_journal(journal_entry: Dict[str, Any]) -> bool:
    """Determine if an item should be skipped based on journal entry.

    Skip only if verified=True (even then, trust-but-verify will re-run the test).
    Re-run if verified=False or not present.

    Args:
        journal_entry: dict with verified, testExit, etc.

    Returns:
        bool: True if item should be skipped from build (only trust-verify),
              False if item should be re-built.
    """
    return journal_entry.get("verified", False) is True


def _release_stale_leases(state_dir: str, journal_state: Dict[str, Dict[str, Any]]) -> None:
    """Release stale leases from dead instances.

    Scans journal for old instance_ids and releases their coordination leases
    so resume can re-claim resources. Fail-closed: any release error is ignored.

    Args:
        state_dir: directory path for state files
        journal_state: dict of journal entries by slug
    """
    if coordination is None:
        return

    try:
        STATE_STORE_DIR = REPO / "state_store"
        if str(STATE_STORE_DIR) not in sys.path:
            sys.path.insert(0, str(STATE_STORE_DIR))
        from state_store import store

        db_path = Path(state_dir) / "state.db"
        if not db_path.exists():
            return

        event_store = store.EventStore(str(db_path))
        try:
            for entry in journal_state.values():
                old_instance_id = entry.get("instance_id")
                resource = entry.get("slug")
                if old_instance_id and resource:
                    try:
                        coordination.release(event_store, resource=resource, instance_id=old_instance_id)
                    except Exception:
                        pass
        finally:
            event_store.close()
    except Exception:
        pass


# ========================================================================
# RS5: claim-gate lifecycle (ttl sized to the work, fence before repair/
# ship, hold across the full lifecycle, exactly-once release)
# ========================================================================

# F1a: the claim TTL must comfortably cover the WORK it protects (build +
# bounded repair + ship), not coordination's 300s default -- a single real
# build outlives 300s, letting a second instance reclaim a LIVE slug
# mid-build (double-dispatch). Sized from the driver's command timeout with
# a generous multiple and a sane floor; the fence (F1b) closes the window
# even when a build outruns this ttl.
_CLAIM_TTL_FLOOR_S = 3600.0          # never below 1h, even for fast drivers
_CLAIM_TTL_TIMEOUT_MULTIPLE = 10.0   # covers build + repair rounds + ship


def _claim_ttl_for_driver(driver: Any) -> float:
    """Derive the per-item claim TTL from the driver's command timeout.

    Checks the public and private timeout knobs used by the concrete
    drivers (CodexDriver: command_timeout_s/_command_timeout_s;
    ClaudeCodeDriver: _timeout_s). Unusable values fall back to the floor.
    """
    best = 0.0
    for attr in (
        "command_timeout_s", "_command_timeout_s", "timeout_s", "_timeout_s"
    ):
        try:
            value = getattr(driver, attr, None)
            if value is None:
                continue
            value = float(value)
        except (TypeError, ValueError):
            continue
        if value > best:
            best = value
    return max(_CLAIM_TTL_FLOOR_S, best * _CLAIM_TTL_TIMEOUT_MULTIPLE)


def _load_repo_config() -> Optional[dict]:
    """Parsed <repo>/aesop.config.json, or None when the file is absent.

    An unreadable or malformed config raises (fail-closed): the caller's
    claim attempt fails and the item is skipped, never dispatched unclaimed.
    """
    path = REPO / "aesop.config.json"
    if not path.is_file():
        return None
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _advisory_file_conflict(store, file_paths: List[str], this_instance_id: str) -> Optional[str]:
    """Mirror of tools/multi_dispatch.check_conflict over the instances stream.

    Fail-closed: an unreadable claims store raises instance_projection.ClaimStateUnknown
    (logged with the store path) rather than reporting "no conflict"; the caller
    skips the item.
    """
    wanted = set(file_paths)
    for other_instance, other_files in instance_projection.get_all_claimed_files_strict(store).items():
        if other_instance == this_instance_id:
            continue
        if wanted & set(other_files):
            return other_instance
    return None


class _ClaimContext:
    """Per-wave claim registry: acquire in build, fence before repair/ship,
    release exactly once at the true end of the lifecycle (RS5 F1/F3).

    - acquire(slug): coordination.try_claim with the wave-level instance id
      and the work-sized ttl. Exceptions propagate so build_item keeps its
      fail-closed SKIP (RS3-W N5).
    - fence_ok(slug): True unless WE claimed the slug and can no longer
      prove we hold it (ttl lapsed / reclaimed / read error). Items this
      wave never claimed (journal-resumed, no state_dir, no coordination
      module) always pass: single-instance behavior is unchanged.
    - release_all(): pops each held slug exactly once and best-effort
      releases it; called from run_wave's finally on EVERY exit path
      (success, abort, exception) -- never from build_item, so the claim
      survives Phase 5 repair and Phase 7 ship.
    """

    def __init__(self, state_dir: Optional[str], instance_id: str, ttl: float):
        self.state_dir = state_dir
        self.instance_id = instance_id
        self.ttl = ttl
        self._held: Dict[str, bool] = {}
        self._lock = threading.Lock()
        self._cached_store = None
        # slug -> ("lease", backend, lease_id, files) | ("advisory", None, None, files)
        self._file_claims: Dict[str, Tuple[Any, Any, Any, List[str]]] = {}
        self._file_backend: Any = None
        self._file_backend_resolved = False

    def _enabled(self) -> bool:
        return coordination is not None and self.state_dir is not None

    def _event_store(self):
        if self._cached_store is None:
            from state_store import store
            self._cached_store = store.EventStore(str(Path(self.state_dir) / "state.db"))
        return self._cached_store

    def acquire(self, slug: str, owned_files: Optional[List[str]] = None) -> bool:
        """Claim slug for this wave, and its owned files; True only if all held.

        File claims use the SAME keyspace multi_dispatch checks, selected by
        multibox.enabled: the atomic ClaimBackend (LeaseStore) when on, the
        advisory instances stream when off. Any file conflict releases the
        slug claim and returns False (fail-closed). Exceptions (e.g. a refused
        multibox preflight) release the slug claim and propagate, so the item
        is skipped by _try_claim_item.
        """
        if not self._enabled():
            return False
        won = coordination.try_claim(
            self._event_store(),
            resource=slug,
            instance_id=self.instance_id,
            ttl=self.ttl,
        )
        if not won:
            return False
        try:
            files = [str(f) for f in (owned_files or []) if f]
            if files and not self._claim_files(slug, files):
                self._release_slug(slug)
                return False
        except BaseException:
            self._release_slug(slug)
            raise
        with self._lock:
            self._held[slug] = True
        return True

    def _release_slug(self, slug: str) -> None:
        try:
            coordination.release(
                self._event_store(),
                resource=slug,
                instance_id=self.instance_id,
            )
        except Exception:
            pass

    def _resolve_file_backend(self):
        """Resolve the active file-claim backend once per context (None = advisory)."""
        with self._lock:
            if self._file_backend_resolved:
                return self._file_backend
            if multibox_config is None:
                raise RuntimeError("multibox_config unavailable; file claims fail closed")
            config = _load_repo_config()
            self._file_backend = multibox_config.build_backend(
                str(Path(self.state_dir) / "state.db"),
                config,
                repo_root=str(REPO),
            )
            self._file_backend_resolved = True
            return self._file_backend

    def _claim_files(self, slug: str, files: List[str]) -> bool:
        backend = self._resolve_file_backend()
        if backend is not None:
            from state_store.claim_backend import ClaimConflict
            try:
                lease_id = backend.claim(files, self.instance_id, ttl_seconds=self.ttl)
            except ClaimConflict:
                return False
            with self._lock:
                self._file_claims[slug] = ("lease", backend, lease_id, files)
            return True
        if instance_projection is None:
            raise RuntimeError("instance_projection unavailable; file claims fail closed")
        store = self._event_store()
        if _advisory_file_conflict(store, files, self.instance_id) is not None:
            return False
        if not instance_projection.claim_files(store, self.instance_id, files):
            return False
        with self._lock:
            self._file_claims[slug] = ("advisory", None, None, files)
        return True

    def holds(self, slug: str) -> bool:
        with self._lock:
            return slug in self._held

    def fence_ok(self, slug: str) -> bool:
        """FENCE (F1b): may this wave still ship/re-dispatch slug?

        Fail-closed: if we claimed the slug but cannot prove we still hold
        it, the answer is False -- never double-ship on a lapsed claim.
        """
        if not self._enabled() or not self.holds(slug):
            return True
        try:
            return (
                coordination.current_holder(self._event_store(), slug)
                == self.instance_id
            )
        except Exception:
            return False

    def release_all(self) -> None:
        """Release every held claim exactly once (idempotent by pop).

        Also closes the cached EventStore so SQLite connections are freed
        before TemporaryDirectory cleanup (Windows file-lock fix).
        """
        with self._lock:
            slugs = list(self._held)
            self._held.clear()
            file_claims = dict(self._file_claims)
            self._file_claims.clear()
        if coordination is None or self.state_dir is None:
            self._close_store()
            return
        for slug in slugs:
            try:
                coordination.release(
                    self._event_store(),
                    resource=slug,
                    instance_id=self.instance_id,
                )
            except Exception:
                pass
        for kind, backend, lease_id, files in file_claims.values():
            try:
                if kind == "lease":
                    backend.release(lease_id, self.instance_id)
                elif instance_projection is not None:
                    instance_projection.release_files(
                        self._event_store(), self.instance_id, files
                    )
            except Exception:
                pass
        with self._lock:
            file_backend = self._file_backend
            self._file_backend = None
            self._file_backend_resolved = False
        if file_backend is not None:
            try:
                file_backend.close()
            except Exception:
                pass
        self._close_store()

    def _close_store(self) -> None:
        if self._cached_store is not None:
            try:
                self._cached_store.close()
            except Exception:
                pass
            self._cached_store = None


def _is_live_orchestrator_backend(backend: Any) -> bool:
    """True when a passed orchestrator backend is a REAL swapped seat.

    None and the null HarnessOrchestratorBackend both mean "the live harness
    is the orchestrator" (the no-op default): the wave engine must behave
    byte-identically to pre-HS-2 in that case.
    """
    if backend is None:
        return False
    try:
        from orchestrator_backend import HarnessOrchestratorBackend
    except ImportError:
        # Cannot classify; an explicitly passed backend is treated as live
        # (fail loud downstream rather than silently ignoring the config).
        return True
    return not isinstance(backend, HarnessOrchestratorBackend)


def _seat_tokens_spent(backend: Any) -> int:
    """Best-effort token spend of an orchestrator seat backend (0 if the
    backend does not meter). Never raises; never fabricates."""
    getter = getattr(backend, "get_tokens_spent", None)
    if not callable(getter):
        return 0
    try:
        return max(0, int(getter()))
    except Exception:
        return 0


def _quarantine_blocked_files(
    driver: Any, item: Dict[str, Any], item_result: Dict[str, Any]
) -> None:
    """Restore a BLOCKED item's written files to their pre-build state.

    Without this, Phase 4's writes stay in the working tree after a block and
    a later `git add -A` (outside this loop) would ship the refused code.

    Semantics (conservative, only the blocked item's own filesWritten):
      - tracked file  -> `git checkout -- <file>` (restore index version)
      - untracked file -> did not exist pre-build; deleted (ONLY on a clean
        exit-1 "untracked" determination; any other ls-files failure is
        AMBIGUOUS -> error record, never delete: fail-safe, not fail-delete)
      - not inside a git worktree -> SKIP with an honest record (we cannot
        know pre-build state without git; never guess-delete)

    PATHSPEC GUARD (re-attack-proven destructive defect): quarantine acts on
    actual FILE paths ONLY. Empty strings, "."/"..", and directory entries
    are REJECTED with an error record -- `git checkout -- subdir` (or ".")
    would revert OTHER items' uncommitted verified work under that tree, not
    just the blocked item's files. On Windows, backslash separators are
    normalized to "/" first so a tracked file is never misclassified
    untracked (and deleted) because git could not match the pathspec.

    Records the outcome in item_result["quarantine"]:
      {"attempted", "restored", "deleted", "errors", "skipped_reason"}.
    Windows + POSIX safe: git args go through _quote_arg; deletion is
    pathlib. Errors are per-file and never raise out of the gate.
    """
    files = list(item_result.get("filesWritten") or [])
    outcome = {
        "attempted": bool(files),
        "restored": [],
        "deleted": [],
        "errors": [],
        "skipped_reason": None,
    }
    item_result["quarantine"] = outcome
    if not files:
        return
    if driver is None:
        outcome["skipped_reason"] = "no_driver"
        return

    root = item.get("repo") or item.get("workDir") or "."
    try:
        probe = driver.run_command(
            "git rev-parse --is-inside-work-tree", cwd=root
        )
        inside = probe.exit_code == 0 and "true" in (probe.stdout or "").lower()
    except Exception:
        inside = False
    if not inside:
        outcome["skipped_reason"] = "not_a_git_worktree"
        return

    for f in files:
        raw = f if isinstance(f, str) else str(f)
        # Windows: normalize separators so the git pathspec matches the
        # index entry (backslash pathspecs silently match nothing -> a
        # tracked file would be misclassified untracked and DELETED).
        # POSIX: backslash is a legal filename character; leave it alone.
        norm = raw.replace("\\", "/") if os.name == "nt" else raw
        # PATHSPEC GUARD: reject empty/dot specs outright -- "." or ""
        # as a checkout pathspec reverts the WHOLE repo, destroying other
        # items' uncommitted verified work. Record, never act.
        stripped = norm.strip().rstrip("/")
        if stripped in ("", ".", ".."):
            outcome["errors"].append(
                {"file": raw, "error": "rejected pathspec: empty or dot "
                 "entry (would revert beyond the blocked item's own files)"}
            )
            continue
        # Only touch paths that stay inside the item's root (never escape).
        try:
            _validate_file_path(norm, root)
        except ValueError as exc:
            outcome["errors"].append({"file": raw, "error": f"path validation: {exc}"})
            continue
        try:
            target = Path(root) / norm
            # PATHSPEC GUARD: directories are never quarantined -- a
            # directory checkout reverts EVERY file under it, including
            # other items' uncommitted verified work. Files only.
            if target.is_dir():
                outcome["errors"].append(
                    {"file": raw, "error": "rejected pathspec: resolves to "
                     "a directory (quarantine operates on file paths only; "
                     "a directory spec would revert other items' files "
                     "under it)"}
                )
                continue
            # :(literal) pathspec magic: glob characters (*, ?, [) in an
            # entry must never expand -- "*" would match (and checkout
            # would revert) EVERY tracked file, not the blocked item's.
            spec = _quote_arg(":(literal)" + norm)
            tracked = driver.run_command(
                "git ls-files --error-unmatch -- " + spec, cwd=root
            )
            if tracked.exit_code == 0:
                restore = driver.run_command(
                    "git checkout -- " + spec, cwd=root
                )
                if restore.exit_code == 0:
                    outcome["restored"].append(f)
                else:
                    outcome["errors"].append(
                        {"file": raw, "error": "git checkout failed: "
                         + (restore.stderr or "")[:200]}
                    )
            elif tracked.exit_code == 1:
                # Clean "untracked" determination (--error-unmatch exits 1
                # on no-match): the file did not exist pre-build; remove it.
                if target.exists() or target.is_symlink():
                    target.unlink()
                outcome["deleted"].append(f)
            else:
                # AMBIGUOUS classification (exit 128, index lock, ...):
                # fail-SAFE, never fail-delete. Tracked content is index-
                # recoverable; an uncertain file must not be destroyed.
                outcome["errors"].append(
                    {"file": raw, "error": "untracked classification "
                     "ambiguous (git ls-files exit "
                     f"{tracked.exit_code}): refusing to delete"}
                )
        except Exception as exc:
            outcome["errors"].append({"file": raw, "error": str(exc)})


def _dispatch_adversarial_review(
    driver: Any,
    item: Dict[str, Any],
    item_result: Dict[str, Any],
    state_dir: Optional[str] = None,
) -> bool:
    """Dispatch an adversarial reviewer to refute or approve a change.

    Simulates a reviewer worker that examines the change and attempts to
    refute it (find problems). If the reviewer finds issues (returns ok=False),
    the item is marked as refuted and should re-enter repair. If the reviewer
    approves (ok=True), the item passes through.

    Args:
        driver: AgentDriver for dispatching the reviewer
        item: the original manifest item
        item_result: the result dict to update with review outcome
        state_dir: optional state directory for journaling

    Returns:
        bool: True if item was refuted (should re-enter repair), False if approved
    """
    slug = item.get("slug", "unknown")
    workdir = item.get("workDir", ".")
    owned_files = item.get("ownsFiles", [])
    original_prompt = item.get("prompt", "")

    # A review replaces the item's journal record. Keep the evidence used by
    # trust-verify and remote reconciliation if tracker bookkeeping is interrupted.
    evidence = {key: item_result[key] for key in (
        "filesWritten", "testExit", "delivery_state", "commit_sha", "head_ref",
        "push_remote", "remote_ref", "push_endpoints", "ship_error",
    ) if key in item_result}
    evidence["fingerprint"] = _item_fingerprint(item)

    # Build a review prompt: ask reviewer to refute the change
    review_prompt = (
        f"You are a code reviewer. Examine the following change and attempt to refute it. "
        f"Find any problems, logic errors, edge cases, or inconsistencies with the spec.\n\n"
        f"Original task: {original_prompt}\n\n"
        f"Files changed: {owned_files}\n\n"
        f"Attempt to refute this change. If you find problems, describe them clearly."
    )

    # Create a review request
    from wave_bridge import build_manifest_item

    review_item = dict(item)
    review_item["prompt"] = review_prompt
    manifest_item = build_manifest_item(driver, review_item)

    try:
        from wave_bridge import dispatch_item

        review_result = dispatch_item(driver, manifest_item, workdir=workdir)

        # Refuted = reviewer found issues (ok=False), approved = no issues found (ok=True)
        refuted = not review_result.get("verified", False)

        if refuted:
            item_result["adversarial_review"] = "refuted"
            item_result["review_error"] = review_result.get("error", "Issues found")
            if state_dir:
                _write_journal_entry(state_dir, slug, "adversarial_refuted", {
                    **evidence,
                    "verified": False,
                    "delivery_state": "BUILT",
                    "refuted_reason": review_result.get("error"),
                }, repo=item.get("repo"))
        else:
            item_result["adversarial_review"] = "approved"
            if state_dir:
                _write_journal_entry(state_dir, slug, "adversarial_approved", {
                    **evidence,
                    "verified": True,
                }, repo=item.get("repo"))

        return refuted

    except Exception as exc:
        # Review dispatch failed; conservative: mark as requiring attention
        item_result["adversarial_review"] = "review_failed"
        item_result["review_error"] = str(exc)
        if state_dir:
            failed_verified = bool(item_result.get("verified", False))
            _write_journal_entry(state_dir, slug, "adversarial_failed", {
                **evidence,
                "verified": failed_verified,
                "delivery_state": item_result.get("delivery_state", "BUILT") if failed_verified else "BUILT",
                "error": str(exc),
            }, repo=item.get("repo"))
        return False  # Don't re-enter repair on dispatch failure


def _orchestrator_final_catch(
    backend: Any,
    items: List[Dict[str, Any]],
    result: Dict[str, Any],
    state_dir: Optional[str] = None,
    driver: Any = None,
) -> None:
    """HS-2: route the pre-ship final-catch decision through a configured
    orchestrator seat (Phase 6, replacing 'deferred' ONLY when a seat is
    configured).

    Semantics (conservative, incumbent-safe):
      - Only test-VERIFIED items are reviewed (failed items already do not
        ship; they consume no seat decisions).
      - verdict 'merge'  -> approved; item ships as today.
      - verdict 'block'  -> verified flipped False; item does NOT ship;
        journal updated so a resume cannot skip-and-ship it.
      - 'escalate' / 'undetermined' / DECISION_FAILED -> degrade to today's
        behavior (ship to branch; merge stays manual downstream) with an
        honest per-item record. A seat outage NEVER fabricates a verdict
        and NEVER blocks a test-proven item (crash-only degradation).

    Mutates result in place: per-item 'final_catch' + 'adversarial_review'
    (+ 'quarantine' on block), plus a wave-level 'orchestrator_review'
    summary block with verdict counts, blocked detail, seat token spend,
    and a gate_status flag ("active" | "degraded" when every decision
    failed | "no_decisions" when nothing was verified to review).
    """
    from context_pack import ContextPack
    from orchestrator_driver import OrchestratorDriver

    orch = OrchestratorDriver(backend, schema_dir=str(DRIVER_DIR))
    review = {
        "seat": type(backend).__name__,
        "model": getattr(backend, "model", None),
        "decisions": 0,
        "blocked": [],
        "blocked_detail": [],
        "decision_failed": [],
        "verdict_counts": {
            "merge": 0,
            "block": 0,
            "escalate": 0,
            "undetermined": 0,
            "decision_failed": 0,
        },
    }
    slug_to_item = {
        item.get("slug", f"item-{i}"): item for i, item in enumerate(items)
    }
    result["adversarial_review"] = "orchestrator_final_catch"

    for item_result in result["built"]:
        if not item_result.get("verified", False):
            item_result["adversarial_review"] = "skipped_not_verified"
            continue

        slug = item_result.get("slug", "unknown")
        item = slug_to_item.get(slug, {})
        evidence = {
            "item": json.dumps(
                {
                    "slug": slug,
                    "prompt_excerpt": str(item.get("prompt", ""))[:1000],
                    "ownsFiles": list(item.get("ownsFiles", [])),
                    "filesWritten": item_result.get("filesWritten", []),
                    "repairs": item_result.get("repairs", 0),
                },
                sort_keys=True,
            ),
            # NOTE (F6): this final_catch evidence is currently LOW-SIGNAL --
            # test_passed is hardcoded True (only verified items reach this
            # point) and no secret-scan/CI/branch-protection results are fed
            # in yet. Future work should enrich it with the real gate outputs
            # so the seat has something substantive to judge.
            "verification_results": json.dumps(
                {
                    "test_passed": True,
                    "test_exit_code": item_result.get("testExit"),
                    "spot_check_failed": bool(
                        item_result.get("spot_check_failed", False)
                    ),
                },
                sort_keys=True,
            ),
        }
        pack = ContextPack(
            decision_type="final_catch",
            sources_requested=(),
            evidence=evidence,
        )
        try:
            decision = orch.decide("final_catch", pack)
        except Exception as exc:
            # decide() never raises by contract; belt and braces anyway.
            decision = {
                "verdict": "DECISION_FAILED",
                "evidence": [f"decide() raised: {exc}"],
            }
        review["decisions"] += 1
        verdict = str(decision.get("verdict", "DECISION_FAILED"))
        item_result["final_catch"] = verdict

        if verdict == "block":
            review["verdict_counts"]["block"] += 1
            item_result["verified"], item_result["delivery_state"] = False, "BUILT"
            item_result["adversarial_review"] = "blocked_by_orchestrator"
            item_result["error"] = "orchestrator final_catch verdict: block"
            review["blocked"].append(slug)
            # Persist WHY (hold_reason, else first evidence citation) so the
            # Report's blocked lane is actionable, not just a slug.
            reason = decision.get("hold_reason")
            if not reason:
                evidence_list = decision.get("evidence")
                if isinstance(evidence_list, list) and evidence_list:
                    reason = str(evidence_list[0])
            review["blocked_detail"].append(
                {"slug": slug, "reason": reason or "final_catch verdict: block"}
            )
            if state_dir:
                _write_journal_entry(
                    state_dir,
                    slug,
                    "final_catch_blocked",
                    {
                        "verified": False, "delivery_state": "BUILT",
                        "testExit": item_result.get("testExit"),
                        "final_catch": "block",
                    },
                    repo=item.get("repo"),
                )
            # QUARANTINE: refused code must not linger in the working tree.
            _quarantine_blocked_files(driver, item, item_result)
        elif verdict == "merge":
            review["verdict_counts"]["merge"] += 1
            item_result["adversarial_review"] = "approved_by_orchestrator"
        elif verdict in ("escalate", "undetermined"):
            review["verdict_counts"][verdict] += 1
            item_result["adversarial_review"] = verdict
        else:  # DECISION_FAILED (or anything unrecognized -> fail-safe path)
            review["verdict_counts"]["decision_failed"] += 1
            item_result["adversarial_review"] = "decision_failed_deferred"
            review["decision_failed"].append(slug)

    # Gate visibility: a 100%-failing seat must NOT look like an approving
    # one. decisions>0 with every one DECISION_FAILED = the gate made zero
    # successful decisions -> "degraded" (crash-only ship semantics are
    # unchanged; this only makes the outage VISIBLE).
    if review["decisions"] == 0:
        review["gate_status"] = "no_decisions"
    elif review["verdict_counts"]["decision_failed"] == review["decisions"]:
        review["gate_status"] = "degraded"
    else:
        review["gate_status"] = "active"
    review["seat_tokens_spent"] = _seat_tokens_spent(backend)

    result["orchestrator_review"] = review


def run_wave(
    driver: AgentDriver,
    manifest: Dict[str, Any],
    *,
    state_dir: Optional[str] = None,
    git: Optional[Dict[str, str]] = None,
    resume_journal: bool = False,
    orchestrator_backend: Any = None,
) -> Dict[str, Any]:
    """Run a full multi-item wave through an AgentDriver backend.

    Public entry point: owns the wave's claim lifecycle (RS5). A single
    wave-level instance id claims each dispatched item with a ttl sized to
    the driver's command timeout (_claim_ttl_for_driver), HOLDS the claim
    across build -> repair -> ship, fences repair/ship against lost claims,
    and releases every claim exactly once here -- on every exit path,
    including exceptions. All other semantics are documented on
    _run_wave_inner (same signature plus claim_ctx).
    """
    claim_ctx = _ClaimContext(
        state_dir=state_dir,
        instance_id="wave-%s" % uuid.uuid4(),
        ttl=_claim_ttl_for_driver(driver),
    )
    try:
        return _run_wave_inner(
            driver,
            manifest,
            state_dir=state_dir,
            git=git,
            resume_journal=resume_journal,
            orchestrator_backend=orchestrator_backend,
            claim_ctx=claim_ctx,
        )
    finally:
        # RS5 F3: exactly-once release at the TRUE end of the lifecycle
        # (build -> repair -> ship), success or terminal failure -- never
        # in build_item's finally, which left Phase 5/7 claim-less.
        claim_ctx.release_all()


# ========================================================================
# _run_wave_inner phase helpers (extracted 2026-07-31 to bring cyclomatic
# complexity of the monolithic wave loop under control; see
# driver/CLAUDE.md for the phase contract). Each phase function that can
# short-circuit the wave returns a bool: True means "abort now, `result`
# is already populated the same way the inline code used to populate it",
# False means "continue to the next phase". This mirrors the 19 inline
# `return result` escapes it replaces, one-for-one.
# ========================================================================


def _preflight_check_duplicate_slugs(items: List[Dict[str, Any]], result: Dict[str, Any]) -> bool:
    """SLUG-UNIQUENESS PREFLIGHT (RS3-W N7): slugs are the identity key for
    journal entries, coordination claims, and slug->item lookups. Duplicate
    slugs silently collide in all three (last-writer-wins journal, claim
    starvation, wrong item shipped). Reject loudly, before any dispatch.

    Returns:
        bool: True if the wave must abort now (result populated with
        abort_reason="duplicate_slugs"), False to continue.
    """
    seen_slugs = {}
    duplicate_slugs = []
    for item in items:
        slug = item.get("slug")
        if slug is None:
            continue
        if slug in seen_slugs:
            duplicate_slugs.append(slug)
        else:
            seen_slugs[slug] = True
    if duplicate_slugs:
        result["aborted"] = True
        result["abort_reason"] = "duplicate_slugs"
        result["duplicate_slugs"] = sorted(set(duplicate_slugs))
        result["error"] = (
            "duplicate item slugs in manifest (slugs key the journal, "
            "coordination claims, and ship lookups): "
            + ", ".join(sorted(set(duplicate_slugs)))
        )
        return True
    return False


def _preflight_load_resume_journal(
    state_dir: Optional[str], resume_journal: bool, result: Dict[str, Any]
) -> Tuple[Dict[Tuple[Any, Any], Dict[str, Any]], Dict[str, Any], threading.Lock]:
    """PHASE 0 (optional): Resume - load journal state and release stale leases.

    Returns:
        Tuple of (journal_state, resume_stats, resume_stats_lock).
        resume_stats_lock guards resume_stats from concurrent mutation by
        the parallel build phase (_build_items_parallel / _dispatch_single_item).
    """
    journal_state = {}
    resume_stats = {"skipped_from_journal": 0, "rebuilt": 0}
    resume_stats_lock = threading.Lock()
    if resume_journal and state_dir:
        journal_state = _load_journal_state(state_dir)
        _release_stale_leases(state_dir, journal_state)
        if journal_state:
            result["resume_stats"] = resume_stats
    return journal_state, resume_stats, resume_stats_lock


def _preflight_resolve_repos(
    items: List[Dict[str, Any]], git: Optional[Dict[str, str]], result: Dict[str, Any]
) -> bool:
    """Explicit-repo preflight: detect mixed manifests and resolve each
    item's `repo` field to an absolute, validated path (mutates items
    in-place so downstream phases see a byte-identical resolved cwd).

    Contract:
      - Pure-legacy manifest (NO item has repo) -> use expectTopLevel default
      - Fully-explicit manifest (ALL items have repo) -> use explicit repos
      - Mixed manifest (SOME items have repo) -> REJECT (fail-closed)

    Returns:
        bool: True if the wave must abort now (result populated with one of
        abort_reason in {"mixed_repo_manifest", "repo_field_missing_no_default",
        "invalid_repo_path"}), False to continue.
    """
    default_repo = None
    if git is not None:
        default_repo = git.get("expectTopLevel")

    if git is not None:
        items_with_repo = sum(1 for item in items if item.get("repo"))
        items_without_repo = len(items) - items_with_repo

        if items_with_repo > 0 and items_without_repo > 0:
            result["aborted"] = True
            result["abort_reason"] = "mixed_repo_manifest"
            result["error"] = (
                "mixed manifest detected: some items have explicit 'repo' field, others don't. "
                "Manifests must be fully explicit (all items have 'repo') or fully implicit (none have 'repo'). "
                "To fix: either add 'repo' field to all items or remove it from all items (use expectTopLevel instead)."
            )
            result["items_with_repo"] = items_with_repo
            result["items_without_repo"] = items_without_repo
            return True

    repo_paths = set()

    for item in items:
        repo = item.get("repo")

        if not repo:
            if git is not None:
                if default_repo:
                    repo = default_repo
                else:
                    result["aborted"] = True
                    result["abort_reason"] = "repo_field_missing_no_default"
                    result["error"] = "item requires 'repo' field when git shipping is configured (set expectTopLevel or add repo field)"
                    result["item_slug"] = item.get("slug", "unknown")
                    return True
            else:
                continue

        try:
            repo_resolved = _validate_repo_path(repo)
            repo_paths.add(repo_resolved)
            item["repo"] = repo_resolved
        except ValueError as e:
            result["aborted"] = True
            result["abort_reason"] = "invalid_repo_path"
            result["invalid_repo"] = repo
            result["error"] = str(e)
            return True

    return False


def _preflight_check_ownership(items: List[Dict[str, Any]], result: Dict[str, Any]) -> bool:
    """Per-repo ownership guard: track ownership within each repo separately.

    Returns:
        bool: True if the wave must abort now (result populated with
        abort_reason="ownership_overlap"), False to continue.
    """
    repo_owner_map = {}  # repo -> (normalized file -> slug)
    conflicts = []

    for item in items:
        slug = item.get("slug", "unknown")
        owned_files = item.get("ownsFiles", [])
        repo = item.get("repo", ".")  # Default to cwd if no repo specified

        # Fail closed on malformed ownsFiles before any git/shell use downstream.
        for f in owned_files:
            try:
                _validate_owns_file_entry(f)
            except ValueError as e:
                result["aborted"] = True
                result["abort_reason"] = "invalid_owns_file"
                result["item_slug"] = slug
                result["error"] = str(e)
                return True

        repo_normalized = str(Path(repo).resolve()).lower()

        if repo_normalized not in repo_owner_map:
            repo_owner_map[repo_normalized] = {}

        owner_map = repo_owner_map[repo_normalized]

        for f in owned_files:
            normalized = posixpath.normpath(f.replace("\\", "/")).lower()
            if normalized in owner_map:
                conflicts.append(
                    {
                        "file": f,
                        "normalized": normalized,
                        "repo": repo,
                        "items": [owner_map[normalized], slug],
                    }
                )
            else:
                owner_map[normalized] = slug

    if conflicts:
        result["aborted"] = True
        result["abort_reason"] = "ownership_overlap"
        result["conflicts"] = conflicts
        return True
    return False


def _resolve_verification_policy(
    driver: AgentDriver, manifest: Dict[str, Any], result: Dict[str, Any]
) -> Tuple[Dict[str, Any], int, float, bool, int]:
    """PHASE 2: Resolve verification policy ONCE from the driver's probed capabilities.

    Returns:
        Tuple of (policy, repair_cap, spot_check_frac, pre_dispatch_repro_enabled,
        pre_dispatch_repro_timeout).
    """
    caps = driver.probe_capabilities()
    policy = verification_policy(caps)
    result["policy"] = policy

    repair_cap = policy.get("repair_cap", 1)
    spot_check_frac = policy.get("spot_check_frac", 0.0)

    # Extract pre-dispatch repro config knobs (latency gate FIX 1).
    # Default: enabled=True (backward-compatible), timeout=120s.
    pre_dispatch_repro_enabled = manifest.get("pre_dispatch_repro_enabled", True)
    pre_dispatch_repro_timeout = manifest.get("pre_dispatch_repro_timeout", 120)

    return policy, repair_cap, spot_check_frac, pre_dispatch_repro_enabled, pre_dispatch_repro_timeout


def _check_cost_ceiling(
    driver: AgentDriver,
    state_dir: Optional[str],
    result: Dict[str, Any],
    abort_reason: str,
    set_ceiling_field: bool = True,
) -> bool:
    """Cost-ceiling gate (fail-closed): abort if spend has tripped the ceiling.

    Shared by the pre-build check (PHASE 3) and the per-round repair check
    (PHASE 5); each call site passes its own abort_reason so
    result["abort_reason"] stays distinguishable. set_ceiling_field=False
    preserves the original repair-round behavior, which (unlike the
    pre-build check) never wrote result["ceiling"] on a non-exceeded check.

    Returns:
        bool: True if the wave must abort now (result populated), False to continue.
    """
    if cost_ceiling is None or state_dir is None:
        return False

    ceiling_result = cost_ceiling.check(
        spent=driver.get_tokens_spent(),
        trip=True,
        state_dir=state_dir,
    )
    if set_ceiling_field:
        result["ceiling"] = ceiling_result

    if ceiling_result.get("exceeded", False):
        result["aborted"] = True
        result["abort_reason"] = abort_reason
        return True
    return False


def _validate_halt_available(state_dir: Optional[str]) -> None:
    """Validate halt module is available at wave entry (fail-closed).

    The halt kill-switch is a mandatory safety gate. If the halt module is
    unavailable (import failed, rename, packaging change), the wave MUST refuse
    to start with a clear error rather than silently proceeding unguarded.

    If state_dir is None, log a warning (legitimate for tests/dry-run) but allow.

    Raises:
        RuntimeError: if halt module is unavailable
    """
    if halt is None:
        raise RuntimeError(
            "FATAL: halt module unavailable (import failed). "
            "The kill-switch safety gate is mandatory and cannot be disabled. "
            "Check for ImportError, module rename, or packaging issues."
        )

    if state_dir is None:
        # Legitimate case: tests, dry-run, or harness without coordination.
        # Warn prominently so operators know halt enforcement is OFF.
        print(
            "[HALT] WARNING: state_dir is None; halt enforcement disabled. "
            "This is legitimate for tests/dry-run, but in production coordination "
            "must be enabled. Set state_dir or AESOP_STATE_ROOT.",
            file=sys.stderr,
        )


def _check_halt(
    state_dir: Optional[str],
    result: Dict[str, Any],
    abort_reason: str,
) -> bool:
    """Halt-kill-switch gate (fail-closed): abort if HALT sentinel exists.

    PRECONDITION: _validate_halt_available() must be called at wave entry.
    This function assumes the halt module is available.

    Mirrors _check_cost_ceiling's pattern: check at phase boundaries for
    graceful abort. Checkpoint whatever the wave loop already checkpoints,
    then abort without shipping.

    Args:
        state_dir: state directory for halt check (AESOP_STATE_ROOT)
        result: result dict to populate on abort
        abort_reason: reason string for result["abort_reason"]

    Returns:
        bool: True if the wave must abort now (result populated), False to continue.
    """
    # state_dir None is legitimate (tests/dry-run); skip checks.
    if state_dir is None:
        return False

    if halt is None:
        # This should not happen if _validate_halt_available was called.
        # Fail-closed: treat as if halted to prevent silent bypass.
        result["aborted"] = True
        result["abort_reason"] = f"{abort_reason} (halt module unavailable - fail-closed)"
        return True

    if halt.is_halted(state_dir):
        halt_info = halt.get_halt_info(state_dir)
        result["aborted"] = True
        result["abort_reason"] = abort_reason
        if halt_info:
            result["halt_reason"] = halt_info.get("reason")
            result["halt_timestamp"] = halt_info.get("timestamp")
        return True
    return False


# ------------------------------------------------------------------------
# PHASE 4: Build (parallel dispatch). `_dispatch_single_item` is the
# extraction of the former nested `build_item` closure, split further into
# `_try_resume_from_journal` / `_try_claim_item` / `_dispatch_and_journal`
# so no single function exceeds cyclomatic 20. All free variables the
# closure used to capture are now EXPLICIT parameters.
# ------------------------------------------------------------------------


def _try_resume_from_journal(
    item_index: int,
    item: Dict[str, Any],
    slug: str,
    workdir: str,
    repo: Optional[str],
    journal_state: Dict[Tuple[Any, Any], Dict[str, Any]],
    resume_stats: Dict[str, Any],
    resume_stats_lock: threading.Lock,
    driver: AgentDriver,
) -> Optional[Tuple[int, Dict[str, Any]]]:
    """RESUME CHECK: if this item is in the journal and verified, skip
    dispatch and trust-but-verify (re-run its test).

    RS3-W N10: resume-skip requires the journal entry to MATCH the current
    item's content fingerprint. Entries without a fingerprint (older
    format) or with a different one (a NEW item reusing a prior wave's
    slug) are rebuilt -- never silently inherited (fail-closed).

    Returns:
        Optional[Tuple[int, Dict]]: the (index, result) tuple to return from
        the build if this item was resumed from the journal, else None to
        continue the normal build lifecycle.
    """
    journal_key = (repo, slug)
    journal_entry = journal_state.get(journal_key)
    if not (
        journal_entry
        and _should_skip_from_journal(journal_entry)
        and journal_entry.get("fingerprint") == _item_fingerprint(item)
    ):
        return None

    with resume_stats_lock:
        resume_stats["skipped_from_journal"] += 1

    # RS3-W N3: restore the journaled filesWritten so a resumed verified
    # item can still SHIP (Phase 7) or be quarantined on a block. Without
    # this the resumed item verified green but never produced a shipped
    # record -> tracker stayed todo -> the item was re-selected and
    # re-verified every wave, forever.
    journal_files_written = [
        str(f) for f in (journal_entry.get("filesWritten") or [])
        if isinstance(f, str) and f
    ]

    test_cmd = item.get("testCmd", "")
    if not test_cmd:
        return (
            item_index,
            {
                "slug": slug,
                "dispatched": False,
                "verified": False,
                "testExit": None,
                "repairs": 0,
                "error": "no test command for trust-verify",
                "filesWritten": [],
                "skipped_from_journal": True,
                "trust_verified": False,
            },
        )

    try:
        test_result = driver.run_command(test_cmd, cwd=workdir)
        if test_result.exit_code == 0:
            resumed_state = journal_entry.get("delivery_state")
            return (
                item_index,
                {
                    "slug": slug,
                    "dispatched": False,
                    "verified": True,
                    "delivery_state": resumed_state if resumed_state in DELIVERY_STATES else "VERIFIED",
                    **({"ship_error": _PUSHED_VERIFY_FAILED} if journal_entry.get("ship_error") == _PUSHED_VERIFY_FAILED else {}),
                    **{k: journal_entry.get(k) for k in ("commit_sha", "head_ref", "push_remote", "remote_ref", "push_endpoints")},
                    "testExit": 0,
                    "repairs": 0,
                    "error": None,
                    "filesWritten": journal_files_written,
                    "skipped_from_journal": True,
                    "trust_verified": True,
                },
            )
        with resume_stats_lock:
            resume_stats["rebuilt"] += 1
        return (
            item_index,
            {
                "slug": slug,
                "dispatched": False,
                "verified": False,
                "testExit": test_result.exit_code,
                "repairs": 0,
                "error": "trust-verify test failed (re-run)",
                "filesWritten": [],
                "skipped_from_journal": True,
                "trust_verified": False,
            },
        )
    except Exception as exc:
        with resume_stats_lock:
            resume_stats["rebuilt"] += 1
        return (
            item_index,
            {
                "slug": slug,
                "dispatched": False,
                "verified": False,
                "testExit": None,
                "repairs": 0,
                "error": f"trust-verify exception: {exc}",
                "filesWritten": [],
                "skipped_from_journal": True,
                "trust_verified": False,
            },
        )


def _try_claim_item(
    item_index: int,
    slug: str,
    claim_ctx: "_ClaimContext",
    state_dir: Optional[str],
    owned_files: Optional[List[str]] = None,
) -> Optional[Tuple[int, Dict[str, Any]]]:
    """Try to claim the item if state_dir is given (fail-closed on claim failure).

    RS5 F1/F3: the claim uses the WAVE-level instance id and a ttl sized to
    the driver's command timeout, and is HELD across the item's full
    lifecycle (build -> repair -> ship). Release happens exactly once in
    run_wave's finally, never here.

    Returns:
        Optional[Tuple[int, Dict]]: the (index, result) tuple to return from
        the build if the claim could not be acquired (skip this item), else
        None to proceed with dispatch.
    """
    if coordination is None or state_dir is None:
        return None
    try:
        if not claim_ctx.acquire(slug, owned_files):
            # Item is claimed by another instance; skip it.
            return (
                item_index,
                {
                    "slug": slug,
                    "dispatched": False,
                    "verified": False,
                    "testExit": None,
                    "repairs": 0,
                    "error": "resource claimed by another instance",
                    "filesWritten": [],
                    "claim_skipped": True,
                },
            )
    except Exception as claim_exc:
        # RS3-W N5: fail-CLOSED means SKIP, not dispatch. Falling through
        # here dispatched the item WITHOUT holding a claim (two racing
        # instances both hit the SQLite lock exception and both dispatched
        # -> double-dispatch). Skip the item and record why; another
        # instance (or the next wave) retries.
        return (
            item_index,
            {
                "slug": slug,
                "dispatched": False,
                "verified": False,
                "testExit": None,
                "repairs": 0,
                "error": f"claim check failed (fail-closed skip): {claim_exc}",
                "filesWritten": [],
                "claim_skipped": True,
            },
        )
    return None


def _dispatch_and_journal(
    item_index: int,
    item: Dict[str, Any],
    slug: str,
    workdir: str,
    repo: Optional[str],
    instance_id: str,
    *,
    driver: AgentDriver,
    state_dir: Optional[str],
    pre_dispatch_repro_enabled: bool,
    pre_dispatch_repro_timeout: int,
) -> Tuple[int, Dict[str, Any]]:
    """Build the manifest item, optionally enrich with pre-dispatch test
    output, dispatch, and write the journal entry for the outcome.

    Catch-all: any exception -> failed result, never a false green.
    """
    try:
        manifest_item = build_manifest_item(driver, item)

        # Brief lint: the prompt must carry every name and string the acceptance
        # test checks. Default appends a required section; strict refuses (raises
        # into the catch-all below, so the item is marked failed, never dispatched).
        manifest_item = apply_brief_lint(
            manifest_item, workdir, state_dir, strict=is_strict(item)
        )

        # INCREMENT 1: Pre-dispatch test enrichment. If the item has a
        # testCmd, run it once pre-dispatch (bounded timeout). If it FAILS,
        # capture the failure output and enrich the initial prompt. Strict
        # no-op when test passes, times out, or is absent (prompt
        # byte-identical).
        test_cmd = item.get("testCmd", "")
        if test_cmd and pre_dispatch_repro_enabled:
            import time as time_module
            elapsed_start = time_module.time()
            pre_dispatch_output, test_passed = _run_and_capture_test_output(
                workdir, test_cmd, timeout_sec=pre_dispatch_repro_timeout
            )
            elapsed_sec = time_module.time() - elapsed_start
            # Log elapsed time per enriched item (metadata only, no test output).
            if state_dir:
                try:
                    journal_path = Path(state_dir) / "pre_dispatch_enrichment.log"
                    with open(journal_path, "a", encoding="utf-8") as f:
                        f.write(f"{slug}: {elapsed_sec:.2f}s\n")
                except Exception:
                    # Fail-closed: if logging fails, continue without it
                    pass
            # Only enrich if test FAILED and output captured (not empty).
            if not test_passed and pre_dispatch_output:
                manifest_item["initialFailedTestOutput"] = pre_dispatch_output

        dispatch_result = dispatch_item(driver, manifest_item, workdir=workdir)

        item_result = {
            "slug": slug,
            "dispatched": dispatch_result.get("route") == "driver",
            "verified": dispatch_result.get("verified", False),
            "delivery_state": "VERIFIED" if dispatch_result.get("verified", False) else "BUILT",
            "testExit": dispatch_result.get("testExit"),
            "repairs": 0,
            "error": dispatch_result.get("error"),
            "filesWritten": dispatch_result.get("filesWritten", []),
            "workerId": dispatch_result.get("workerId"),
            "testStdout": dispatch_result.get("testStdout", ""),
            "testStderr": dispatch_result.get("testStderr", ""),
            "reason": dispatch_result.get("reason"),
            "gateFailures": dispatch_result.get("gateFailures", []),
        }

        # Write journal entry for this item's outcome. filesWritten is
        # persisted so a journal-resumed item can still ship/quarantine
        # (RS3-W N3); fingerprint binds the entry to this item's content
        # so a new item reusing the slug is never skipped (RS3-W N10).
        if state_dir:
            _write_journal_entry(state_dir, slug, "dispatched", {
                "verified": item_result["verified"],
                "delivery_state": item_result["delivery_state"],
                "testExit": item_result["testExit"],
                "instance_id": instance_id,
                "filesWritten": item_result["filesWritten"],
                "fingerprint": _item_fingerprint(item),
                "reason": item_result["reason"],
                "gateFailures": item_result["gateFailures"],
            }, repo=repo)

        return (item_index, item_result)

    except Exception as exc:
        if state_dir:
            _write_journal_entry(state_dir, slug, "failed", {
                "verified": False,
                "testExit": None,
                "instance_id": instance_id,
                "error": str(exc),
            }, repo=repo)

        return (
            item_index,
            {
                "slug": slug,
                "dispatched": False,
                "verified": False,
                "testExit": None,
                "repairs": 0,
                "error": f"build exception: {exc}",
                "filesWritten": [],
            },
        )
    # NOTE (RS5 F3): no finally-release here. The claim protects the WHOLE
    # lifecycle -- Phase 5 repair and Phase 7 ship run under it -- and
    # run_wave's finally releases it exactly once at the true end.


def _dispatch_single_item(
    item_index: int,
    item: Dict[str, Any],
    *,
    driver: AgentDriver,
    claim_ctx: "_ClaimContext",
    state_dir: Optional[str],
    journal_state: Dict[Tuple[Any, Any], Dict[str, Any]],
    resume_stats: Dict[str, Any],
    resume_stats_lock: threading.Lock,
    pre_dispatch_repro_enabled: bool,
    pre_dispatch_repro_timeout: int,
) -> Tuple[int, Dict[str, Any]]:
    """Build one item and return (index, result_dict).

    Extraction of the former nested `build_item` closure with EXPLICIT
    parameters -- no captured free variables -- per the constraint that a
    thread-dispatched item builder must be independently callable/testable.
    Delegates to _try_resume_from_journal, _try_claim_item, and
    _dispatch_and_journal in the same order the original closure ran them.
    """
    slug = item.get("slug", f"item-{item_index}")
    workdir = item.get("workDir", ".")
    repo = item.get("repo")

    # ====================================================================
    # RESUME CHECK: If in journal and verified, skip dispatch and trust-verify
    # ====================================================================
    resumed = _try_resume_from_journal(
        item_index, item, slug, workdir, repo, journal_state, resume_stats,
        resume_stats_lock, driver,
    )
    if resumed is not None:
        return resumed

    # ====================================================================
    # NORMAL BUILD: Not in journal or was marked as failed
    # ====================================================================
    with resume_stats_lock:
        resume_stats["rebuilt"] += 1

    # Try to claim the item if state_dir is given (fail-closed on claim failure).
    instance_id = claim_ctx.instance_id
    claim_failure = _try_claim_item(
        item_index, slug, claim_ctx, state_dir,
        owned_files=list(item.get("ownsFiles") or []),
    )
    if claim_failure is not None:
        return claim_failure

    return _dispatch_and_journal(
        item_index, item, slug, workdir, repo, instance_id,
        driver=driver, state_dir=state_dir,
        pre_dispatch_repro_enabled=pre_dispatch_repro_enabled,
        pre_dispatch_repro_timeout=pre_dispatch_repro_timeout,
    )


def _build_items_parallel(
    items: List[Dict[str, Any]],
    *,
    driver: AgentDriver,
    claim_ctx: "_ClaimContext",
    state_dir: Optional[str],
    journal_state: Dict[Tuple[Any, Any], Dict[str, Any]],
    resume_stats: Dict[str, Any],
    resume_stats_lock: threading.Lock,
    pre_dispatch_repro_enabled: bool,
    pre_dispatch_repro_timeout: int,
) -> Tuple[
    List[Tuple[int, Dict[str, Any], Dict[str, Any]]],
    List[Tuple[int, Dict[str, Any], Dict[str, Any]]],
]:
    """PHASE 4: Build (PARALLEL with ThreadPoolExecutor).

    Dispatches every item concurrently via _dispatch_single_item, then
    collects (index, item, item_result) triples. built_items is sorted by
    index to preserve deterministic ordering (thread completion order is
    not the same as submission order).

    Returns:
        Tuple of (built_items, failed_items). failed_items excludes
        claim-skipped items -- they are NOT repair candidates: repair would
        dispatch them WITHOUT a claim, the double-dispatch the skip exists
        to prevent.
    """
    built_items = []
    failed_items = []

    max_workers = min(8, len(items)) if items else 1
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
        future_to_item = {
            executor.submit(
                _dispatch_single_item, i, item,
                driver=driver, claim_ctx=claim_ctx, state_dir=state_dir,
                journal_state=journal_state, resume_stats=resume_stats,
                resume_stats_lock=resume_stats_lock,
                pre_dispatch_repro_enabled=pre_dispatch_repro_enabled,
                pre_dispatch_repro_timeout=pre_dispatch_repro_timeout,
            ): (i, item)
            for i, item in enumerate(items)
        }
        for future in concurrent.futures.as_completed(future_to_item):
            submitted_index, submitted_item = future_to_item[future]
            try:
                item_index, item_result = future.result()
            except Exception as exc:
                # RS3-W N7: build_item catches internally, but if the future
                # STILL raises the item must NEVER silently vanish from both
                # built and failed_items (it made green vacuously true).
                # Record an honest failed result for the submitted item.
                item_index = submitted_index
                item_result = {
                    "slug": submitted_item.get("slug", f"item-{submitted_index}"),
                    "dispatched": False,
                    "verified": False,
                    "testExit": None,
                    "repairs": 0,
                    "error": f"executor exception: {exc}",
                    "filesWritten": [],
                }
            built_items.append((item_index, items[item_index], item_result))

            if not item_result["verified"] and not item_result.get("claim_skipped"):
                failed_items.append((item_index, items[item_index], item_result))

    built_items.sort(key=lambda x: x[0])
    return built_items, failed_items


# ------------------------------------------------------------------------
# PHASE 5: Bounded repair
# ------------------------------------------------------------------------


def _repair_one_round(
    failed_items: List[Tuple[int, Dict[str, Any], Dict[str, Any]]],
    driver: AgentDriver,
    state_dir: Optional[str],
    claim_ctx: "_ClaimContext",
) -> List[Tuple[int, Dict[str, Any], Dict[str, Any]]]:
    """Repair each failed item once. Returns the items still failing
    afterward (candidates for the next round, or terminal if repair_cap
    is exhausted).
    """
    next_failed = []
    for item_index, item, item_result in failed_items:
        slug = item.get("slug", f"item-{item_index}")
        workdir = item.get("workDir", ".")

        # RS5 F1b FENCE: never repair-dispatch an item whose claim we no
        # longer hold (ttl lapsed and another instance may have reclaimed
        # it and be dispatching the same files right now). Terminal honest
        # abort -- recorded, never silently retried.
        if not claim_ctx.fence_ok(slug):
            item_result["error"] = (
                "claim lost before repair (fenced): not re-dispatched"
            )
            item_result["claim_lost"] = True
            if state_dir:
                _write_journal_entry(state_dir, slug, "claim_lost", {
                    "verified": False,
                    "testExit": item_result.get("testExit"),
                    "repairs": item_result.get("repairs", 0),
                    "instance_id": claim_ctx.instance_id,
                    "error": "claim lost before repair",
                }, repo=item.get("repo"))
            continue

        # Repeat-failure streak (driver/repeat_failure.py). The baseline is the
        # initial failure; later rounds record their own dispatch output.
        fail_state = item_result.setdefault("failureState", {})
        if not fail_state and item_result.get("testExit") is not None:
            record_failure(
                fail_state,
                item_result.get("testStdout", ""),
                item_result.get("testStderr", ""),
                item_result.get("testExit"),
            )
        fresh_round = needs_fresh_redispatch(fail_state)

        # Build repair prompt: append test output to original prompt.
        original_prompt = item.get("prompt", "")
        repair_item = dict(item)

        if fresh_round:
            # Fresh-context redispatch after the first identical repeat: task,
            # current owned file content and one failing case only.
            repair_item["prompt"] = build_fresh_prompt(
                original_prompt,
                read_owned_files(workdir, item.get("ownsFiles", [])),
                fail_state.get("lastCase", ""),
            )
        else:
            test_output = f"\n\nTest failed with exit code {item_result['testExit']}.\n"
            if item_result.get("error"):
                test_output += f"Error: {item_result['error']}\n"
            repair_item["prompt"] = original_prompt + test_output

            # Enrich repair item with lastTestOutput if test output was captured.
            captured_stdout = item_result.get("testStdout", "")
            captured_stderr = item_result.get("testStderr", "")
            if captured_stdout or captured_stderr:
                last_test_output = _cap_test_output(captured_stdout, captured_stderr)
                if last_test_output:
                    repair_item["lastTestOutput"] = last_test_output

            # Enrich repair item with ownsFilesDiff (git diff of owned files).
            owned_files = item.get("ownsFiles", [])
            if owned_files:
                owns_files_diff = _get_owned_files_diff(workdir, owned_files)
                if owns_files_diff:
                    repair_item["ownsFilesDiff"] = owns_files_diff

        try:
            manifest_item = build_manifest_item(driver, repair_item)
            dispatch_result = dispatch_item(driver, manifest_item, workdir=workdir)

            item_result["verified"] = dispatch_result.get("verified", False); item_result["delivery_state"] = "VERIFIED" if item_result["verified"] else "BUILT"
            item_result["testExit"] = dispatch_result.get("testExit")
            item_result["error"] = dispatch_result.get("error")
            item_result["filesWritten"] = dispatch_result.get("filesWritten", [])
            # Refresh captured test output from THIS round so the next repair
            # round's LAST TEST OUTPUT is the latest, not round 0's.
            item_result["testStdout"] = dispatch_result.get("testStdout", "")
            item_result["testStderr"] = dispatch_result.get("testStderr", "")
            item_result["repairs"] += 1

            if state_dir:
                repo = item.get("repo")
                _write_journal_entry(state_dir, slug, "repaired", {
                    "verified": item_result["verified"], "delivery_state": item_result["delivery_state"],
                    "testExit": item_result["testExit"],
                    "repairs": item_result["repairs"],
                    "filesWritten": item_result["filesWritten"],
                    "fingerprint": _item_fingerprint(item),
                }, repo=repo)

            if not item_result["verified"]:
                verdict = "repair"
                if dispatch_result.get("testExit") is not None:
                    verdict = record_failure(
                        fail_state,
                        dispatch_result.get("testStdout", ""),
                        dispatch_result.get("testStderr", ""),
                        dispatch_result.get("testExit"),
                    )
                if verdict == "end":
                    # Second identical repeat: the item ends as failed. The
                    # repair cap is unchanged; this only stops re-asking.
                    item_result["error"] = IDENTICAL_FAILURE_REPEAT
                    if state_dir:
                        _write_journal_entry(state_dir, slug, "identical_failure_repeat", {
                            "verified": False,
                            "testExit": item_result["testExit"],
                            "repairs": item_result["repairs"],
                            "error": IDENTICAL_FAILURE_REPEAT,
                        }, repo=item.get("repo"))
                else:
                    next_failed.append((item_index, item, item_result))

        except Exception as exc:
            item_result["error"] = f"repair exception: {exc}"
            item_result["repairs"] += 1

            if state_dir:
                repo = item.get("repo")
                _write_journal_entry(state_dir, slug, "repair_failed", {
                    "verified": False,
                    "testExit": None,
                    "repairs": item_result["repairs"],
                    "error": str(exc),
                }, repo=repo)

            next_failed.append((item_index, item, item_result))

    return next_failed


def _repair_failed_items(
    failed_items: List[Tuple[int, Dict[str, Any], Dict[str, Any]]],
    repair_cap: int,
    driver: AgentDriver,
    state_dir: Optional[str],
    claim_ctx: "_ClaimContext",
    result: Dict[str, Any],
) -> bool:
    """PHASE 5: Bounded repair loop over up to repair_cap rounds.

    Returns:
        bool: True if the wave must abort now (cost ceiling tripped in a
        repair round, result populated with
        abort_reason="cost_ceiling_exceeded_in_repair"), False to continue.
    """
    for _repair_round in range(repair_cap):
        if not failed_items:
            break

        if _check_cost_ceiling(
            driver, state_dir, result, "cost_ceiling_exceeded_in_repair",
            set_ceiling_field=False,
        ):
            return True

        if _check_halt(state_dir, result, "halt_in_repair"):
            return True

        failed_items = _repair_one_round(failed_items, driver, state_dir, claim_ctx)

    return False


# ------------------------------------------------------------------------
# PHASE 5.5: Verify-exact-gate (fake-green detection, INCREMENT 2)
# ------------------------------------------------------------------------


def _verify_exact_gate(
    items: List[Dict[str, Any]],
    result: Dict[str, Any],
    spot_check_frac: float,
    driver: AgentDriver,
    state_dir: Optional[str],
) -> None:
    """PHASE 5.5: verdict must come from an orchestrator-side re-run of
    testCmd (exact gate), never from the worker's self-report alone.

    Deterministic sampling applies the spot_check_frac cap: if
    spot_check_frac=0.10, only 10% of verified items are re-verified
    (backward-compatible). If worker self-reported success but the gate
    re-run fails: FAKE-GREEN marker. Mutates result["built"][i] in place;
    has no return value (matches the original inline block, which never
    returned early here).
    """
    verified_items_list = [
        (items[i], result["built"][i]) for i in range(len(items))
        if i < len(result["built"]) and result["built"][i].get("verified", False)
    ]

    if not (verified_items_list and spot_check_frac > 0):
        return

    # Deterministic sampling: sort by slug, then take first N.
    verified_items_list.sort(key=lambda x: x[0].get("slug", ""))
    num_to_verify = max(1, ceil(len(verified_items_list) * spot_check_frac))
    items_to_verify = verified_items_list[:num_to_verify]

    for original_item, item_result in items_to_verify:
        test_cmd = original_item.get("testCmd", "")
        workdir = original_item.get("workDir", ".")
        slug = original_item.get("slug", "")

        if not test_cmd:
            continue

        try:
            rerun_result = driver.run_command(test_cmd, cwd=workdir)
            # EXACT GATE VERDICT: only exit 0 = true pass.
            if rerun_result.exit_code != 0:
                item_result["verified"], item_result["delivery_state"] = False, "BUILT"
                item_result["fake_green"] = True
                item_result["gate_test_exit"] = rerun_result.exit_code

                if state_dir:
                    repo = original_item.get("repo")
                    _write_journal_entry(state_dir, slug, "fake_green", {
                        "verified": False, "delivery_state": "BUILT",
                        "testExit": rerun_result.exit_code,
                        "gate_rerun": True,
                        "worker_claimed_verified": True,
                    }, repo=repo)
        except Exception as exc:
            item_result["verified"], item_result["delivery_state"] = False, "BUILT"
            item_result["gate_exception"] = True

            if state_dir:
                repo = original_item.get("repo")
                _write_journal_entry(state_dir, slug, "gate_exception", {
                    "verified": False, "delivery_state": "BUILT",
                    "error": str(exc),
                    "gate_rerun": True,
                }, repo=repo)


# ------------------------------------------------------------------------
# PHASE 5.75: Adversarial review (opt-in via manifest, sampled, repair-routed)
# ------------------------------------------------------------------------


def _resolve_adversarial_review_config(
    manifest: Dict[str, Any], policy: Dict[str, Any]
) -> Tuple[bool, float]:
    """Adversarial review is opt-in: it runs ONLY if explicitly enabled in
    the manifest. The policy's adversarial_review_sample_frac informs
    defaults when enabled.
    """
    adv_review_config = manifest.get("adversarial_review", {})
    if isinstance(adv_review_config, dict):
        enabled = adv_review_config.get("enabled", False)
        sample_frac = adv_review_config.get(
            "sample_frac", policy.get("adversarial_review_sample_frac", 0.1)
        )
    else:
        enabled = False
        sample_frac = policy.get("adversarial_review_sample_frac", 0.1)
    return enabled, sample_frac


def _repair_refuted_item(
    item_index: int,
    item: Dict[str, Any],
    item_result: Dict[str, Any],
    driver: AgentDriver,
    state_dir: Optional[str],
    claim_ctx: "_ClaimContext",
) -> None:
    """Re-enter one adversarial-review-refuted item into repair (one more
    round; bounded by the caller checking repair_cap > 0 first).
    """
    slug = item.get("slug", f"item-{item_index}")
    workdir = item.get("workDir", ".")

    # Verify claim is still held (fence check)
    if not claim_ctx.fence_ok(slug):
        item_result["error"] = (
            "claim lost during adversarial review (fenced): not repaired"
        )
        item_result["claim_lost"], item_result["delivery_state"] = True, "BUILT"
        if state_dir:
            _write_journal_entry(state_dir, slug, "claim_lost_adv_review", {
                "verified": False, "delivery_state": "BUILT",
                "repairs": item_result.get("repairs", 0),
                "instance_id": claim_ctx.instance_id,
                "error": "claim lost during adversarial review",
            }, repo=item.get("repo"))
        return

    # Build repair prompt: append review findings
    original_prompt = item.get("prompt", "")
    review_error = item_result.get("review_error", "Issues found by reviewer")
    repair_prompt = (
        original_prompt
        + f"\n\nReviewer found issues: {review_error}\n"
        + "Please fix the identified issues."
    )

    repair_item = dict(item)
    repair_item["prompt"] = repair_prompt

    try:
        manifest_item = build_manifest_item(driver, repair_item)
        dispatch_result = dispatch_item(driver, manifest_item, workdir=workdir)

        item_result["verified"] = dispatch_result.get("verified", False); item_result["delivery_state"] = "VERIFIED" if item_result["verified"] else "BUILT"
        item_result["testExit"] = dispatch_result.get("testExit")
        item_result["error"] = dispatch_result.get("error")
        item_result["filesWritten"] = dispatch_result.get("filesWritten", [])
        item_result["repairs"] = item_result.get("repairs", 0) + 1

        if state_dir:
            repo = item.get("repo")
            _write_journal_entry(state_dir, slug, "adversarial_repair", {
                "verified": item_result["verified"], "delivery_state": item_result["delivery_state"],
                "testExit": item_result["testExit"],
                "repairs": item_result["repairs"],
                "filesWritten": item_result["filesWritten"],
                "fingerprint": _item_fingerprint(item),
            }, repo=repo)

    except Exception as exc:
        item_result["error"], item_result["delivery_state"] = f"adversarial repair exception: {exc}", "BUILT"
        item_result["repairs"] = item_result.get("repairs", 0) + 1

        if state_dir:
            repo = item.get("repo")
            _write_journal_entry(state_dir, slug, "adversarial_repair_failed", {
                "verified": False, "delivery_state": "BUILT",
                "repairs": item_result["repairs"],
                "error": str(exc),
            }, repo=repo)


def _dispatch_adversarial_review_phase(
    manifest: Dict[str, Any],
    policy: Dict[str, Any],
    items: List[Dict[str, Any]],
    result: Dict[str, Any],
    driver: AgentDriver,
    state_dir: Optional[str],
    claim_ctx: "_ClaimContext",
    repair_cap: int,
) -> None:
    """PHASE 5.75: sample verified items, dispatch an adversarial reviewer
    for each, and route refutations back into one bounded repair round.
    Mutates result["built"][i] in place; no return value (matches the
    original inline block).
    """
    adv_review_enabled, adv_review_sample_frac = _resolve_adversarial_review_config(manifest, policy)

    reviewable_items = [
        (i, items[i], result["built"][i])
        for i in range(len(items))
        if i < len(result["built"]) and result["built"][i].get("verified", False)
    ]

    if adv_review_enabled and reviewable_items and adv_review_sample_frac > 0:
        # Deterministic sampling: sort by slug, then take first N
        reviewable_items.sort(key=lambda x: x[1].get("slug", ""))
        num_to_review = max(1, ceil(len(reviewable_items) * adv_review_sample_frac))
        items_to_review = reviewable_items[:num_to_review]

        refuted_for_repair = []  # Items that reviewer refuted; re-enter repair

        for item_index, original_item, item_result in items_to_review:
            refuted = _dispatch_adversarial_review(
                driver, original_item, item_result, state_dir=state_dir
            )
            if refuted:
                item_result["verified"], item_result["delivery_state"] = False, "BUILT"
                refuted_for_repair.append((item_index, original_item, item_result))

        if refuted_for_repair and repair_cap > 0:
            for item_index, item, item_result in refuted_for_repair:
                _repair_refuted_item(item_index, item, item_result, driver, state_dir, claim_ctx)

    elif adv_review_enabled and reviewable_items:
        # Enabled but sample_frac = 0: mark all as skipped
        for item_index, original_item, item_result in reviewable_items:
            item_result["adversarial_review"] = "skipped_zero_frac"

    elif reviewable_items:
        # Not enabled: mark all as skipped
        for item_index, original_item, item_result in reviewable_items:
            item_result["adversarial_review"] = "skipped_disabled"


# ------------------------------------------------------------------------
# PHASE 6: Orchestrator final catch (HS-2)
# ------------------------------------------------------------------------


def _run_orchestrator_final_catch_phase(
    orchestrator_backend: Any,
    items: List[Dict[str, Any]],
    result: Dict[str, Any],
    state_dir: Optional[str],
    driver: AgentDriver,
) -> bool:
    """PHASE 6: adversarial review / orchestrator final catch (HS-2).

    If no live seat is configured, the live harness IS the orchestrator and
    review stays deferred (byte-identical to pre-HS-2 behavior). Otherwise
    routes a final_catch decision per verified item through the swapped
    backend, then re-checks the cost ceiling AFTER decisions and BEFORE
    ship (the seat's own spend counts against the ceiling too).

    Returns:
        bool: True if the wave must abort now (result populated with
        abort_reason="cost_ceiling_exceeded_after_decisions"), False to continue.
    """
    if not _is_live_orchestrator_backend(orchestrator_backend):
        # No configured seat: the live harness IS the orchestrator; review
        # stays deferred to it. Byte-identical to pre-HS-2 behavior.
        result["adversarial_review"] = "deferred"
        for item_result in result["built"]:
            item_result["adversarial_review"] = "deferred"
        return False

    _orchestrator_final_catch(
        orchestrator_backend, items, result, state_dir=state_dir,
        driver=driver,
    )

    # Check halt kill-switch after orchestrator decisions but before cost ceiling
    if _check_halt(state_dir, result, "halt_after_orchestrator_decisions"):
        return True

    if cost_ceiling is None or state_dir is None:
        return False

    # RS3-W N1: driver.get_tokens_spent() may be None BY CONTRACT
    # (ClaudeCodeDriver always; CodexDriver at zero spend). Adding None +
    # int crashed the flagship "Claude worker + swapped orchestrator seat"
    # wave AFTER seat decisions, BEFORE ship -- verified work never shipped
    # and the item looped. With an unmetered driver: count the metered seat
    # spend when there is any; otherwise pass None so cost_ceiling keeps
    # its windowed ledger fallback (same contract as the Phase 3 check).
    driver_spent = driver.get_tokens_spent()
    seat_spent = _seat_tokens_spent(orchestrator_backend)
    if driver_spent is None:
        spent_arg = seat_spent if seat_spent > 0 else None
    else:
        spent_arg = driver_spent + seat_spent
    ceiling_result = cost_ceiling.check(
        spent=spent_arg,
        trip=True,
        state_dir=state_dir,
    )
    result["ceiling"] = ceiling_result
    if ceiling_result.get("exceeded", False):
        result["aborted"] = True
        result["abort_reason"] = "cost_ceiling_exceeded_after_decisions"
        return True
    return False


# ------------------------------------------------------------------------
# PHASE 7: Per-repo ship (git operations)
# ------------------------------------------------------------------------


def _ship_verify_toplevel_guard(git: Dict[str, str], result: Dict[str, Any]) -> bool:
    """Verify expectTopLevel guard: MUST be a non-empty string.

    Returns:
        bool: True if the wave must abort now (result populated with
        abort_reason="git_toplevel_missing_or_empty"), False to continue.
    """
    expect_top_level = git.get("expectTopLevel")
    if not expect_top_level or not isinstance(expect_top_level, str):
        result["aborted"] = True
        result["abort_reason"] = "git_toplevel_missing_or_empty"
        return True
    return False


def _collect_verified_items_for_ship(
    items: List[Dict[str, Any]], result: Dict[str, Any], claim_ctx: "_ClaimContext"
) -> List[Tuple[int, Dict[str, Any], Dict[str, Any]]]:
    """Only ship items that verified green AND still hold their claim fence.

    RS5 F1b FENCE: an item whose claim lapsed and was reclaimed must NOT
    ship -- the reclaiming instance may ship its own build of the same
    slug (double-ship). Items this wave never claimed (journal-resumed,
    claim-gate disabled) always pass the fence.
    """
    slug_to_item = {item.get("slug"): (i, item) for i, item in enumerate(items)}

    verified_items = []
    for item_result in result["built"]:
        if not item_result.get("verified", False):
            continue
        slug = item_result.get("slug")
        if slug not in slug_to_item:
            continue
        if not claim_ctx.fence_ok(slug):
            item_result["ship_error"] = (
                "claim lost before ship (fenced): not shipped"
            )
            item_result["claim_lost"] = True
            continue
        item_index, original_item = slug_to_item[slug]
        verified_items.append((item_index, original_item, item_result))
    return verified_items


def _group_items_by_repo(
    verified_items: List[Tuple[int, Dict[str, Any], Dict[str, Any]]]
) -> Dict[str, List[Tuple[int, Dict[str, Any], Dict[str, Any]]]]:
    """Group verified items by their resolved repo. Fail-closed per item:
    an invalid repo path marks that item's ship_error but doesn't affect
    other items/repos.
    """
    repo_to_items = {}
    for item_index, original_item, item_result in verified_items:
        repo = original_item.get("repo", ".")
        try:
            repo_resolved = _validate_repo_path(repo)
        except ValueError:
            item_result["ship_error"] = f"invalid repo path: {repo}"
            continue

        if repo_resolved not in repo_to_items:
            repo_to_items[repo_resolved] = []
        repo_to_items[repo_resolved].append((item_index, original_item, item_result))
    return repo_to_items


def _ship_check_repo_toplevel(
    repo_path: str,
    repo_items: List[Tuple[int, Dict[str, Any], Dict[str, Any]]],
    driver: AgentDriver,
) -> Optional[Dict[str, Any]]:
    """Verify expectTopLevel guard PER REPO: the repo must actually be a git
    repo whose toplevel equals its own resolved root (not a subdirectory or
    a symlink escaping it). Mutates ship_error on repo_items when failing.

    Returns:
        Optional[Dict]: a repo_ship_results entry if this repo's ship must
        be aborted, else None to proceed.
    """
    toplevel_result = driver.run_command(
        "git rev-parse --show-toplevel",
        cwd=repo_path
    )
    if toplevel_result.exit_code != 0:
        for _, _, item_result in repo_items:
            item_result["ship_error"] = "git_toplevel_check_failed"
        return {
            "repo": repo_path,
            "committed": False,
            "error": "git_toplevel_check_failed",
            "files_count": len(repo_items),
        }

    toplevel = toplevel_result.stdout.strip()
    # Normalize paths for comparison (git may return with / on Windows)
    toplevel_normalized = str(Path(toplevel).resolve())
    repo_path_normalized = str(Path(repo_path).resolve())

    if toplevel_normalized != repo_path_normalized:
        for _, _, item_result in repo_items:
            item_result["ship_error"] = "git_toplevel_mismatch"
        return {
            "repo": repo_path,
            "committed": False,
            "error": "git_toplevel_mismatch",
            "files_count": len(repo_items),
            "expected_repo_root": repo_path_normalized,
            "actual_toplevel": toplevel_normalized,
        }
    return None


def _ship_add_files(
    repo_path: str,
    repo_items: List[Tuple[int, Dict[str, Any], Dict[str, Any]]],
    driver: AgentDriver,
) -> Tuple[List[str], Optional[Dict[str, Any]]]:
    """Collect this repo's filesWritten, validate them (VALIDATION P2: must
    be relative and stay inside the repo root), and `git add` them.

    Returns:
        Tuple of (files_to_add, error_or_None). error_or_None is a
        repo_ship_results entry if validation or `git add` failed (already
        marked ship_error on repo_items), else None.
    """
    files_to_add = []
    for _, _, item_result in repo_items:
        files_to_add.extend(item_result.get("filesWritten", []))

    if not files_to_add:
        return files_to_add, None

    invalid_files = []
    for file_path in files_to_add:
        try:
            _validate_file_path(file_path, repo_path)
        except ValueError as e:
            invalid_files.append((file_path, str(e)))

    if invalid_files:
        for _, _, item_result in repo_items:
            item_result["ship_error"] = f"invalid file paths: {invalid_files}"
        return files_to_add, {
            "repo": repo_path,
            "committed": False,
            "error": "invalid_file_paths",
            "files_count": len(repo_items),
            "invalid_files": invalid_files,
        }

    # Add files. Escape each filename to prevent shell injection.
    escaped_files = [_quote_arg(f) for f in files_to_add]
    add_cmd = "git add " + " ".join(escaped_files)
    add_result = driver.run_command(add_cmd, cwd=repo_path)
    if add_result.exit_code != 0:
        # GIT ADD FAILURE P1: git add may have partially succeeded, leaving
        # staged residue. Run git reset to clean the index.
        reset_result = driver.run_command("git reset", cwd=repo_path)
        unstage_ok = reset_result.exit_code == 0

        for _, _, item_result in repo_items:
            item_result["ship_error"] = "git_add_failed"
        return files_to_add, {
            "repo": repo_path,
            "committed": False,
            "error": "git_add_failed",
            "error_detail": ((add_result.stderr or "") + " | " + (add_result.stdout or ""))[:300],
            "files_count": len(repo_items),
            "files_unstaged": unstage_ok,
            "unstage_error": None if unstage_ok else reset_result.stderr,
        }

    return files_to_add, None


_GIT_STATE_DIR_ERROR = "--git requires --state-dir for the shipping journal"


def _has_state_dir(state_dir: Any) -> bool:
    if state_dir is None:
        return False
    try:
        raw = os.fspath(state_dir)
    except TypeError:
        return False
    if isinstance(raw, bytes):
        return bool(raw.strip())
    return isinstance(raw, str) and bool(raw.strip())


_OMITTED = object()


def _persist_delivery_state(
    state_dir, repo_path, repo_items, state, commit_sha=_OMITTED, ship_error=None,
    push_remote=None, remote_ref=None, head_ref=_OMITTED, push_endpoints=None,
) -> bool:
    """Omitted commit evidence survives recovery. Explicit None clears stale evidence."""
    has_dir = _has_state_dir(state_dir)
    all_ok = has_dir
    for _, item, ir in repo_items:
        if commit_sha is not _OMITTED:
            ir["commit_sha"] = commit_sha
        if head_ref is not _OMITTED:
            ir["head_ref"] = head_ref
        if push_remote is not None:
            ir["push_remote"] = push_remote
        if remote_ref is not None:
            ir["remote_ref"] = remote_ref
        if push_endpoints is not None:
            ir["push_endpoints"] = list(push_endpoints)
        vals = {k: ir.get(k) for k in ("commit_sha", "head_ref", "push_remote", "remote_ref", "push_endpoints")}
        ok = has_dir and bool(_write_journal_entry(state_dir, ir["slug"], state.lower(), {"verified": bool(ir.get("verified", True)), "testExit": ir.get("testExit", 0), "fingerprint": _item_fingerprint(item), "filesWritten": list(ir.get("filesWritten") or []), "delivery_state": state, "ship_error": ship_error, **vals}, repo=repo_path))
        if not ok:
            all_ok, ir["ship_error"] = False, ("journal_write_failed" if has_dir else "state_dir_required")
            if state != "PUSHED": ir["delivery_state"] = state
        else:
            ir["delivery_state"] = state
            ir.__setitem__("ship_error", ship_error) if ship_error else ir.pop("ship_error", None)
    return all_ok

def _qualify_branch_ref(raw: str) -> str:
    if (not raw or raw.startswith(("-", "/")) or raw.endswith("/") or ".." in raw
            or "//" in raw or "@{" in raw or any(ch.isspace() or ord(ch) < 32
                                                or ch in "*:?[]^\\" for ch in raw)):
        return ""
    return raw if raw.startswith("refs/") else f"refs/heads/{raw}"


def _short_target_is_branch(repo_path, urls, dst, driver):
    """Git first tries to resolve a short destination against advertised refs."""
    alternatives = {dst, f"refs/{dst}", f"refs/tags/{dst}",
                    f"refs/remotes/{dst}", f"refs/remotes/{dst}/HEAD"}
    if not urls or not _scrub_push_urls(urls) or dst == "HEAD":
        return False
    for url in urls:
        # ls-remote patterns match suffixes at slash boundaries.
        patterns = f"{_quote_arg(dst)} {_quote_arg(f'refs/remotes/{dst}/HEAD')}"
        ls = driver.run_command(f"git ls-remote -- {_quote_arg(url)} {patterns}", cwd=repo_path)
        if ls.exit_code:
            return False
        for line in (ls.stdout or "").splitlines():
            oid, _, ref = line.partition("\t")
            if not _OID_RE.fullmatch(oid) or not ref or ref in alternatives:
                return False
    return True


def _short_source_is_branch(repo_path, src: str, head_ref: str, driver) -> bool:
    """Git rejects an ambiguous short source ref even when a branch matches."""
    if driver is None:
        return False
    patterns = " ".join(_quote_arg(p) for p in (
        f"refs/{src}", f"refs/tags/{src}", f"refs/heads/{src}",
        f"refs/remotes/{src}", f"refs/remotes/{src}/HEAD",
    ))
    fer = driver.run_command(
        f"git for-each-ref {_quote_arg('--format=%(refname)')} -- {patterns}",
        cwd=repo_path,
    )
    if fer.exit_code != 0 or [ln.strip() for ln in (fer.stdout or "").splitlines() if ln.strip()] != [head_ref]:
        return False
    rp = driver.run_command(
        f"git rev-parse --symbolic-full-name {_quote_arg(src)}",
        cwd=repo_path,
    )
    return (
        rp.exit_code == 0
        and (rp.stdout or "").strip() == head_ref
        and "ambiguous" not in (rp.stderr or "").lower()
    )


def _resolve_configured_push_ref(head_ref: str, push_specs: List[str], repo_path, urls, driver) -> Optional[str]:
    def _match(src: str) -> Optional[str]:
        if "*" not in src:
            return "" if src == "HEAD" or _qualify_branch_ref(src) == head_ref else None
        # Git applies a pattern to the full ref, even when its prefix is empty.
        prefix, suffix = src.split("*", 1)
        end = len(head_ref) - len(suffix)
        if head_ref.startswith(prefix) and head_ref.endswith(suffix) and end >= len(prefix):
            return head_ref[len(prefix):end]
        return None

    matched = set()
    for spec in push_specs:
        if not spec or spec.count(":") > 1 or spec.startswith(":") or spec.endswith(":"):
            return None
        negative = spec.startswith("^")
        body = spec[1:] if negative or spec.startswith("+") else spec
        src, _, dst = body.partition(":")
        if not src or src.count("*") > 1 or (negative and dst):
            return None
        if not negative and dst.count("*") != src.count("*"):
            return None
        mid = _match(src)
        if mid is None:
            continue
        if ("*" not in src and src != "HEAD" and not src.startswith("refs/")
                and not _short_source_is_branch(repo_path, src, head_ref, driver)):
            return None
        if negative:
            return None
        target = dst.replace("*", mid) if dst else head_ref
        branch_ref = _qualify_branch_ref(target)
        if not branch_ref.startswith("refs/heads/"):
            return None
        if branch_ref != target and ("*" in src or not _short_target_is_branch(repo_path, urls, target, driver)):
            return None
        matched.add(branch_ref)
    return next(iter(matched)) if len(matched) == 1 else None


def _is_local_push_url(u: str) -> bool:
    return bool(u) and not re.match(r"^[A-Za-z][A-Za-z0-9+.-]*(?:://|::)", u) and ((os.name == "nt" and len(u) >= 2 and u[0].isalpha() and u[1] == ":") or ":" not in re.split(r"[/\\]" if os.name == "nt" else "/", u, 1)[0])
def _scrub_push_url(raw: str) -> str:
    if not (s := (raw or "").strip()) or _is_local_push_url(s): return s
    if (m := re.match(r"^([A-Za-z][A-Za-z0-9+.-]*)::(.*)$", s)): return f"{m.group(1)}::{inner}" if "::" not in m.group(2) and (inner := _scrub_push_url(m.group(2))) else ""
    if re.match(r"^[A-Za-z][A-Za-z0-9+.-]*://", s):
        try:
            p = urlsplit(s); ui, hp = p.netloc.rsplit("@", 1) if "@" in p.netloc else ("", p.netloc); u = ui.split(":", 1)[0] if p.scheme.lower() in ("ssh", "git+ssh", "ssh+git", "sftp") else ""
            return urlunsplit((p.scheme, f"{u}@{hp}" if u else hp, p.path, "", "")) if hp or (p.scheme.lower() == "file" and p.path) else ""
        except ValueError: return ""
    pat = r"^(?:([^/\\]*)@)?(\[[^\]/\\]+\]|[^/\\:@]+):(.*)$" if os.name == "nt" else r"^(?:([^/]*)@)?(\[[^\]/]+\]|[^/:@]+):(.*)$"
    if (m := re.match(pat, s)): u = (m.group(1) or "").split(":", 1)[0]; return f"{f'{u}@' if u else ''}{m.group(2)}:{m.group(3)}"
    return ""
def _scrub_push_urls(urls: Tuple[str, ...]) -> Tuple[str, ...]:
    eps = tuple(_scrub_push_url(u) for u in urls); return eps if eps and all(eps) else ()


def _git_common_dir(path: str, driver: AgentDriver) -> Optional[str]:
    # A nonempty prefix means Git discovered a parent repository above this path.
    result = driver.run_command(
        "git rev-parse --path-format=absolute --git-common-dir --show-prefix", cwd=path
    )
    lines = (result.stdout or "").rstrip("\r\n").splitlines()
    if result.exit_code or len(lines) != 1:
        return None
    common = lines[0]
    return common if os.path.isabs(common) and os.path.isdir(common) else None


def _resolve_remote_push_urls(repo_path: str, remote_name: Optional[str], driver: AgentDriver) -> Tuple[str, ...]:
    res = driver.run_command(f"git remote get-url --push --all {_quote_arg(remote_name)}", cwd=repo_path) if remote_name and not remote_name.startswith("-") else None
    if not res or res.exit_code != 0:
        return ()
    # Spaces can be part of the push destination. Remove only the line ending.
    records = (line.removesuffix("\r") for line in (res.stdout or "").split("\n"))
    urls = tuple(url for url in records if url)
    if not urls or any(u.startswith("-") for u in urls):
        return ()
    resolved = []
    source = None
    for url in urls:
        try:
            if _is_local_push_url(url):
                # On POSIX, link/.. refers to the parent of the link target.
                path = url = os.path.realpath(os.path.join(repo_path, url), strict=True)
            elif url.lower().startswith("file://"):
                parts = urlsplit(url)
                if parts.netloc.lower() not in ("", "localhost") or parts.query or parts.fragment:
                    return ()
                path = url2pathname(parts.path)
                if not os.path.isabs(path):
                    return ()
            else:
                resolved.append(url)
                continue

            # Linked worktrees have different Git dirs but advertise the same branch refs.
            source = source or _git_common_dir(repo_path, driver)
            target = _git_common_dir(path, driver)
            if not source or not target or os.path.samefile(source, target):
                return ()
        except (OSError, ValueError):
            return ()
        resolved.append(url)
    return tuple(resolved)


def _remote_ref_oids(repo_path: str, push_urls: Tuple[str, ...], remote_ref: Optional[str], driver: AgentDriver) -> Optional[Tuple[str, ...]]:
    if not (push_urls and remote_ref) or remote_ref.startswith("-") or any(not u or u.startswith("-") for u in push_urls): return None
    found: List[str] = []
    for u in push_urls:
        ls = driver.run_command(f"git ls-remote {_quote_arg(u)} {_quote_arg(remote_ref)}", cwd=repo_path)
        oids = [p[0] for p in (ln.strip().split() for ln in (ls.stdout or "").splitlines()) if len(p) >= 2 and p[1] == remote_ref and _OID_RE.match(p[0])] if ls.exit_code == 0 else []
        if len(oids) != 1: return None
        found.append(oids[0])
    return tuple(found)
def _verify_push_urls(repo_path: str, push_urls: Tuple[str, ...], remote_ref: Optional[str], commit_sha: Optional[str], driver: AgentDriver) -> bool:
    return bool((oids := _remote_ref_oids(repo_path, push_urls, remote_ref, driver) if commit_sha else None)) and all(o == commit_sha for o in oids)
def _verify_remote_contains_sha(repo_path: str, push_urls: Tuple[str, ...], remote_ref: Optional[str], commit_sha: Optional[str], driver: AgentDriver) -> bool:
    if not (oids := _remote_ref_oids(repo_path, push_urls, remote_ref, driver) if isinstance(commit_sha, str) and _OID_RE.match(commit_sha) else None): return False
    for u, o in zip(push_urls, oids):
        if o != commit_sha and (rc := driver.run_command(f"git --no-replace-objects merge-base --is-ancestor {_quote_arg(commit_sha)} {_quote_arg(o)}", cwd=repo_path).exit_code) != 0 and (rc == 1 or driver.run_command(f"git -c gc.auto=0 fetch --no-tags --no-write-fetch-head --quiet -- {_quote_arg(u)} {_quote_arg(remote_ref)}", cwd=repo_path).exit_code != 0 or driver.run_command(f"git --no-replace-objects merge-base --is-ancestor {_quote_arg(commit_sha)} {_quote_arg(o)}", cwd=repo_path).exit_code != 0): return False
    return True
def _resolve_push_destination_for_head(repo_path: str, head_ref: Optional[str], driver: AgentDriver) -> Tuple[Optional[str], Tuple[str, ...], Optional[str], bool]:
    cfg_res = driver.run_command("git config --list -z", cwd=repo_path) if (isinstance(head_ref, str) and head_ref.startswith("refs/heads/") and head_ref[11:]) else None
    if not cfg_res or cfg_res.exit_code != 0: return None, (), None, False
    cfg: Dict[str, str] = {}; cfg_multi: Dict[str, List[str]] = {}
    for entry in (cfg_res.stdout or "").split("\0"):
        if "\n" in entry: k, v = (p.strip() for p in entry.split("\n", 1)); cfg[k] = v; cfg_multi.setdefault(k, []).append(v)
    remotes = {k[7:k.rfind(".")] for k in cfg if k.startswith("remote.") and k.count(".") >= 2 and k[7:k.rfind(".")]}; def_remote = "origin" if ("origin" in remotes or len(remotes) != 1) else next(iter(remotes))
    branch = head_ref[11:]; push_remote, branch_remote = cfg.get(f"branch.{branch}.pushremote") or cfg.get("remote.pushdefault"), cfg.get(f"branch.{branch}.remote")
    remote_name = push_remote or branch_remote or def_remote; push_specs = cfg_multi.get(f"remote.{remote_name}.push", [])
    merges, fetch_remote = cfg_multi.get(f"branch.{branch}.merge", []), branch_remote or (def_remote if def_remote in remotes else None)
    mode, merge_ref, same, auto_setup, push_urls = (cfg.get("push.default") or "simple").lower(), (merges[0] if len(merges) == 1 else ""), (not fetch_remote or fetch_remote == remote_name), (cfg.get("push.autosetupremote") or "").lower() in ("true", "1", "yes", "on"), ()
    auto_track = bool(not push_specs and same and auto_setup and not merges and mode in ("simple", "upstream", "tracking"))
    if push_specs:
        push_urls = _resolve_remote_push_urls(repo_path, remote_name, driver)
        remote_ref = _resolve_configured_push_ref(head_ref, push_specs, repo_path, push_urls, driver)
    elif mode in ("upstream", "tracking"): remote_ref = (head_ref if auto_track else (merge_ref if branch_remote == remote_name and len(merges) == 1 and merge_ref.startswith("refs/heads/") and _qualify_branch_ref(merge_ref) == merge_ref else None)) if same else None
    elif mode == "simple": remote_ref = head_ref if (not same or (len(merges) == 1 and branch_remote == remote_name and merge_ref == head_ref) or auto_track) else None
    elif mode == "matching": push_urls = _resolve_remote_push_urls(repo_path, remote_name, driver); remote_ref = head_ref if _remote_ref_oids(repo_path, push_urls, head_ref, driver) is not None else None
    else: remote_ref = head_ref if mode == "current" else None
    return (remote_name, push_urls or _resolve_remote_push_urls(repo_path, remote_name, driver), remote_ref, auto_track) if (remote_name and not remote_name.startswith("-") and remote_ref and not remote_ref.startswith("-")) else (None, (), None, False)
def _resolve_push_destination(repo_path: str, driver: AgentDriver) -> Tuple[Optional[str], Optional[str], Optional[str], Tuple[str, ...], Optional[str], bool]:
    sha_res, sym_res = driver.run_command("git rev-parse HEAD", cwd=repo_path), driver.run_command("git symbolic-ref --quiet HEAD", cwd=repo_path)
    commit_sha = sha if sha_res.exit_code == 0 and _OID_RE.match(sha := (sha_res.stdout or "").strip()) else None
    head_ref = raw if sym_res.exit_code == 0 and (raw := (sym_res.stdout or "").strip()).startswith("refs/heads/") and raw[11:] else None
    remote_name, push_urls, remote_ref, auto_track = _resolve_push_destination_for_head(repo_path, head_ref, driver)
    return commit_sha, head_ref, remote_name, push_urls, remote_ref, auto_track
def _ship_fail(repo_path: str, count: int, sha: Optional[str], error: str, committed: bool = True, pushed: bool = False, state: Optional[str] = None):
    return {"repo": repo_path, "committed": committed, "pushed": pushed, "delivery_state": state or ("COMMITTED" if committed else "VERIFIED"), "sha": sha, "error": error, "files_count": count}, []
def _mark_pushed_record(state_dir, repo_path, repo_items, sha, remote, ref, *, head_ref=None, push_endpoints=None, no_changes=False, total_count=None):
    if not _persist_delivery_state(state_dir, repo_path, repo_items, "PUSHED", sha, None, remote, ref, head_ref=head_ref, push_endpoints=push_endpoints):
        return _ship_fail(repo_path, total_count or len(repo_items), sha, "journal_write_failed", committed=not no_changes, pushed=True, state="COMMITTED")
    if no_changes:
        for _, _, ir in repo_items: ir["ship_no_changes"] = True
    return {"repo": repo_path, "committed": not no_changes, "pushed": True, "delivery_state": "PUSHED", "sha": sha, "files_count": total_count or len(repo_items), **({"no_changes": True} if no_changes else {})}, [ir["slug"] for _, _, ir in repo_items]
def _push_and_verify_remote(repo_path, repo_items, commit_sha, remote_name, push_urls, remote_ref, driver, state_dir=None, *, head_ref=None, no_changes=False, auto_track=False):
    eps = list(_scrub_push_urls(push_urls))
    err = "push_destination_unresolved" if not (commit_sha and remote_name and push_urls and eps and remote_ref) else ("git_push_failed" if driver.run_command(f"git push {_quote_arg(remote_name)} {_quote_arg(f'{commit_sha}:{remote_ref}')}", cwd=repo_path).exit_code != 0 else (None if _verify_push_urls(repo_path, push_urls, remote_ref, commit_sha, driver) else "git_remote_verify_failed"))
    if err: _persist_delivery_state(state_dir, repo_path, repo_items, "COMMITTED", commit_sha, err, remote_name, remote_ref, head_ref=head_ref, push_endpoints=eps); return _ship_fail(repo_path, len(repo_items), commit_sha, err)
    if auto_track and head_ref and head_ref.startswith("refs/heads/"): driver.run_command(f"git config {_quote_arg(f'branch.{head_ref[11:]}.remote')} {_quote_arg(remote_name)}", cwd=repo_path); driver.run_command(f"git config {_quote_arg(f'branch.{head_ref[11:]}.merge')} {_quote_arg(remote_ref)}", cwd=repo_path)
    return _mark_pushed_record(state_dir, repo_path, repo_items, commit_sha, remote_name, remote_ref, head_ref=head_ref, push_endpoints=eps, no_changes=no_changes)
def _parse_eps(raw) -> Tuple[Tuple[str, ...], bool]:
    if raw is None or (isinstance(raw, (list, tuple)) and len(raw) == 0):
        return (), True
    if isinstance(raw, (list, tuple)) and all(isinstance(x, str) and bool(x.strip()) and not x.startswith("-") for x in raw):
        return tuple(raw), True
    return (), False
def _valid_eps(raw) -> Tuple[str, ...]:
    return _parse_eps(raw)[0]
def _verify_resumed_pushed_items(repo_path, pushed_items, driver, total_count, *, state_dir):
    groups: Dict[Tuple[Any, ...], List[Tuple[int, Dict[str, Any], Dict[str, Any]]]] = {}; verified, failed, last_sha = [], [], None
    verified_shas = set()
    for e in pushed_items:
        sha = e[2].get("commit_sha")
        rec_eps = _valid_eps(e[2].get("push_endpoints"))
        if not rec_eps or not isinstance(sha, str) or not _OID_RE.fullmatch(sha):
            failed.append(e)
            continue
        groups.setdefault((sha, e[2].get("push_remote"), e[2].get("remote_ref"), rec_eps), []).append(e)
    for (sha, rem, ref, rec_eps), grp in groups.items():
        urls = _resolve_remote_push_urls(repo_path, rem, driver) if rem and ref else ()
        if urls and _scrub_push_urls(urls) == rec_eps and _verify_remote_contains_sha(repo_path, urls, ref, sha, driver):
            for _, _, ir in grp: ir["ship_no_changes"] = True; verified.append(ir["slug"])
            last_sha = sha
            if isinstance(sha, str) and sha:
                verified_shas.add(sha)
        else: failed.extend(grp)
    if not failed:
        ok_rec = {"repo": repo_path, "committed": False, "pushed": True, "no_changes": True, "delivery_state": "PUSHED", "sha": last_sha, "files_count": total_count}
        if verified_shas:
            ok_rec["verified_shas"] = sorted(verified_shas)
        return ok_rec, verified, True
    error = _PUSHED_VERIFY_FAILED
    _persist_delivery_state(state_dir, repo_path, failed, "COMMITTED", ship_error=error)
    fail_rec = _ship_fail(repo_path, total_count, None, error, committed=False, state="COMMITTED")[0]
    if verified_shas:
        fail_rec["verified_shas"] = sorted(verified_shas)
    failed_shas = sorted({ir["commit_sha"] for _, _, ir in failed if isinstance(ir.get("commit_sha"), str) and ir["commit_sha"]})
    if failed_shas:
        fail_rec["failed_shas"] = failed_shas
    return fail_rec, verified, False
def _recover_committed_items(repo_path, committed_items, driver, state_dir=None, total_count=None):
    groups: Dict[Tuple[Any, ...], List[Tuple[int, Dict[str, Any], Dict[str, Any]]]] = {}; deferred: List[Tuple[int, Dict[str, Any], Dict[str, Any]]] = []; recovered, last_sha, cnt = [], None, total_count or len(committed_items)
    verified_shas = set()
    demoted = []
    for e in committed_items:
        sha, rec_head = e[2].get("commit_sha"), e[2].get("head_ref")
        rec_eps, eps_ok = _parse_eps(e[2].get("push_endpoints"))
        # Current config cannot establish where a previously claimed push went.
        if not rec_eps and e[2].get("ship_error") == _PUSHED_VERIFY_FAILED:
            demoted.append(e)
            continue
        can_reconcile = eps_ok and isinstance(sha, str) and bool(_OID_RE.match(sha)) and (bool(rec_eps) or (isinstance(rec_head, str) and rec_head.startswith("refs/heads/") and bool(rec_head[11:])))
        (groups.setdefault((sha, rec_head, e[2].get("push_remote"), e[2].get("remote_ref"), rec_eps), []) if can_reconcile else deferred).append(e)
    for (rec_sha, rec_head, rec_remote, rec_ref, rec_eps), grp in groups.items():
        if rec_eps:
            urls = _resolve_remote_push_urls(repo_path, rec_remote, driver) if rec_remote and rec_ref else ()
            if urls and _scrub_push_urls(urls) == rec_eps and _verify_remote_contains_sha(repo_path, urls, rec_ref, rec_sha, driver):
                rec, slugs = _mark_pushed_record(state_dir, repo_path, grp, rec_sha, rec_remote, rec_ref, head_ref=rec_head, push_endpoints=list(rec_eps), no_changes=True, total_count=cnt)
                if not slugs:
                    if verified_shas:
                        rec["verified_shas"] = sorted(verified_shas)
                    return rec, list(recovered)
                recovered.extend(slugs); last_sha = rec_sha
                if isinstance(rec_sha, str) and rec_sha:
                    verified_shas.add(rec_sha)
            else: deferred.extend(grp)
        else:
            res_remote, res_urls, res_ref, _ = _resolve_push_destination_for_head(repo_path, rec_head, driver)
            res_eps = _scrub_push_urls(res_urls)
            if (
                res_remote and res_urls and res_eps and res_ref
                and (not rec_remote or res_remote == rec_remote)
                and (not rec_ref or res_ref == rec_ref)
                and _verify_remote_contains_sha(repo_path, res_urls, res_ref, rec_sha, driver)
            ):
                rec, slugs = _mark_pushed_record(state_dir, repo_path, grp, rec_sha, res_remote, res_ref, head_ref=rec_head, push_endpoints=list(res_eps), no_changes=True, total_count=cnt)
                if not slugs:
                    if verified_shas:
                        rec["verified_shas"] = sorted(verified_shas)
                    return rec, list(recovered)
                recovered.extend(slugs); last_sha = rec_sha
                if isinstance(rec_sha, str) and rec_sha:
                    verified_shas.add(rec_sha)
            else: deferred.extend(grp)
    if deferred:
        _persist_delivery_state(state_dir, repo_path, deferred, "COMMITTED", ship_error="committed_recovery_deferred")
    # Report these as deferred without overwriting their journaled verification error.
    deferred.extend(demoted)
    if not deferred:
        ok_rec = {"repo": repo_path, "committed": False, "pushed": True, "no_changes": True, "delivery_state": "PUSHED", "sha": last_sha, "files_count": cnt}
        if verified_shas:
            ok_rec["verified_shas"] = sorted(verified_shas)
        return ok_rec, recovered
    failure, _ = _ship_fail(repo_path, cnt, None, "committed_recovery_deferred")
    if verified_shas:
        failure["verified_shas"] = sorted(verified_shas)
    failure["deferred_shas"] = sorted({ir["commit_sha"] for _, _, ir in deferred
                                       if isinstance(ir.get("commit_sha"), str)})
    return failure, recovered


def _ship_commit_and_push(
    repo_path: str,
    repo_items: List[Tuple[int, Dict[str, Any], Dict[str, Any]]],
    driver: AgentDriver,
    state_dir: Optional[str] = None,
) -> Tuple[Dict[str, Any], List[str]]:
    """Commit and push the already-staged files for one repo.

    Returns:
        Tuple of (repo_ship_result, shipped_slugs).
    """
    shipped_slugs = []
    commit_msg = f"Wave: {len(repo_items)} items verified"
    commit_cmd = f"git commit -m {_quote_arg(commit_msg)}"
    commit_result = driver.run_command(commit_cmd, cwd=repo_path)

    if commit_result.exit_code != 0 and (
        "nothing to commit"
        in ((commit_result.stdout or "") + (commit_result.stderr or "")).lower()
    ):
        head_sha, head_ref, remote_name, push_urls, remote_ref, _ = _resolve_push_destination(repo_path, driver)
        if head_sha and head_ref and remote_name and (eps := list(_scrub_push_urls(push_urls))) and remote_ref and _verify_push_urls(repo_path, push_urls, remote_ref, head_sha, driver):
            return _mark_pushed_record(state_dir, repo_path, repo_items, head_sha, remote_name, remote_ref, head_ref=head_ref, push_endpoints=eps, no_changes=True)
        for _, _, ir in repo_items: ir["ship_error"] = "unverified_local_head"
        return _ship_fail(repo_path, len(repo_items), None, "unverified_local_head", committed=False)

    if commit_result.exit_code != 0:
        # UNSTAGE P3: Commit failed; run git reset to unstage the files.
        # This prevents staged-files residue on partial failure.
        reset_result = driver.run_command("git reset", cwd=repo_path)
        unstage_ok = reset_result.exit_code == 0

        for _, _, item_result in repo_items:
            item_result["ship_error"] = "git_commit_failed"
        return {
            "repo": repo_path,
            "committed": False,
            "error": "git_commit_failed",
            "error_detail": ((commit_result.stderr or "") + " | " + (commit_result.stdout or ""))[:300],
            "files_count": len(repo_items),
            "files_unstaged": unstage_ok,
            "unstage_error": None if unstage_ok else reset_result.stderr,
        }, shipped_slugs

    commit_sha, head_ref, remote_name, push_urls, remote_ref, auto_track = _resolve_push_destination(repo_path, driver)
    if not commit_sha:
        if not _persist_delivery_state(state_dir, repo_path, repo_items, "COMMITTED", None, "head_sha_unresolved", None, None, head_ref=None, push_endpoints=[]):
            return _ship_fail(repo_path, len(repo_items), None, "journal_write_failed")
        return _ship_fail(repo_path, len(repo_items), None, "head_sha_unresolved")
    if not head_ref:
        if not _persist_delivery_state(state_dir, repo_path, repo_items, "COMMITTED", commit_sha, "push_destination_unresolved", None, None, head_ref=None, push_endpoints=[]):
            return _ship_fail(repo_path, len(repo_items), commit_sha, "journal_write_failed")
        return _ship_fail(repo_path, len(repo_items), commit_sha, "push_destination_unresolved")
    if not _persist_delivery_state(state_dir, repo_path, repo_items, "COMMITTED", commit_sha, None, remote_name, remote_ref, head_ref=head_ref, push_endpoints=list(_scrub_push_urls(push_urls))):
        return _ship_fail(repo_path, len(repo_items), commit_sha, "journal_write_failed")
    return _push_and_verify_remote(repo_path, repo_items, commit_sha, remote_name, push_urls, remote_ref, driver, state_dir, head_ref=head_ref, auto_track=auto_track)


def _ship_one_repo(
    repo_path: str,
    repo_items: List[Tuple[int, Dict[str, Any], Dict[str, Any]]],
    driver: AgentDriver,
    state_dir: Optional[str] = None,
) -> Tuple[Dict[str, Any], List[str]]:
    """Ship one repo's verified items: per-repo toplevel guard, stage,
    commit, push -- or an honest no-changes terminal record.

    Returns:
        Tuple of (repo_ship_result, shipped_slugs).
    """
    toplevel_error = _ship_check_repo_toplevel(repo_path, repo_items, driver)
    if toplevel_error is not None:
        return toplevel_error, []

    if not _has_state_dir(state_dir):
        for _, _, ir in repo_items:
            ir["ship_error"] = "state_dir_required"
        return _ship_fail(repo_path, len(repo_items), None, "state_dir_required", committed=False, pushed=False)

    total_items, committed_items, pushed_items = len(repo_items), [e for e in repo_items if e[2].get("delivery_state") == "COMMITTED"], [e for e in repo_items if e[2].get("delivery_state") in _PUSHED_STATES]
    repo_items = [e for e in repo_items if e[2].get("delivery_state") not in _PUSHED_STATES and e[2].get("delivery_state") != "COMMITTED"]
    c_res, c_shipped = _recover_committed_items(repo_path, committed_items, driver, state_dir, total_count=total_items) if committed_items else (None, [])
    p_res, p_shipped, p_ok = _verify_resumed_pushed_items(
        repo_path, pushed_items, driver, total_items, state_dir=state_dir
    ) if pushed_items else (None, [], True)
    c_ok, prior_shipped = len(c_shipped) == len(committed_items), p_shipped + c_shipped
    prior_verified = set()
    for src in (c_res, p_res):
        if isinstance(src, dict) and isinstance(src.get("verified_shas"), (list, tuple, set)):
            prior_verified.update(s for s in src["verified_shas"] if isinstance(s, str) and s)
    if not c_ok or not p_ok:
        err_res = dict(c_res if not c_ok else p_res)
        if prior_verified:
            err_res["verified_shas"] = sorted(prior_verified)
        if not c_ok and not p_ok and isinstance(p_res, dict) and isinstance(p_res.get("failed_shas"), (list, tuple, set)):
            merged_failed = sorted({
                s for s in list(err_res.get("failed_shas") or []) + list(p_res["failed_shas"])
                if isinstance(s, str) and s
            })
            if merged_failed:
                err_res["failed_shas"] = merged_failed
        for _, _, ir in repo_items: ir["ship_error"] = err_res.get("error", "committed_recovery_deferred")
        return err_res, prior_shipped
    if not repo_items:
        out_res = dict(c_res or p_res)
        if prior_verified:
            out_res["verified_shas"] = sorted(prior_verified)
        return out_res, prior_shipped

    files_to_add, add_error = _ship_add_files(repo_path, repo_items, driver)
    if add_error is not None:
        if prior_verified:
            add_error = dict(add_error)
            add_error["verified_shas"] = sorted(prior_verified)
        return add_error, prior_shipped

    if not files_to_add:
        # RS3-W N3: a VERIFIED item with no files to add must still reach a
        # TERMINAL shipped record -- otherwise the scheduler never marks
        # the tracker and the item is re-selected, re-verified, and
        # "succeeds" every wave, forever (recovery livelock). Nothing to
        # commit is an honest no-op ship, not a silent drop.
        shipped_slugs = list(prior_shipped)
        for _, _, item_result in repo_items:
            item_result["ship_no_changes"] = True
            shipped_slugs.append(item_result["slug"])
        no_changes_res = {
            "repo": repo_path,
            "committed": False,
            "no_changes": True,
            "files_count": total_items,
        }
        if prior_verified:
            no_changes_res["verified_shas"] = sorted(prior_verified)
        return no_changes_res, shipped_slugs

    f_res, f_shipped = _ship_commit_and_push(repo_path, repo_items, driver, state_dir)
    merged_verified = set(prior_verified)
    if (
        isinstance(f_res, dict)
        and f_res.get("pushed") is True
        and not f_res.get("error")
        and isinstance(f_res.get("sha"), str)
        and f_res["sha"]
    ):
        merged_verified.add(f_res["sha"])
    if merged_verified and isinstance(f_res, dict):
        f_res = dict(f_res)
        f_res["verified_shas"] = sorted(merged_verified)
    return f_res, prior_shipped + f_shipped


def _ship_verified_items_per_repo(
    git: Dict[str, str],
    items: List[Dict[str, Any]],
    result: Dict[str, Any],
    driver: AgentDriver,
    claim_ctx: "_ClaimContext",
    state_dir: Optional[str] = None,
) -> bool:
    """PHASE 7: per-repo ship. Groups verified items by resolved repo and
    runs the git sequence (add, commit, push) separately for each, with the
    expectTopLevel guard verified PER REPO before any write.

    Returns:
        bool: True if the wave must abort now (missing/empty expectTopLevel;
        result populated), False to continue (ship attempted, or skipped
        because there was nothing verified to ship).
    """
    if _ship_verify_toplevel_guard(git, result):
        return True

    verified_items = _collect_verified_items_for_ship(items, result, claim_ctx)
    if not verified_items:
        return False

    repo_to_items = _group_items_by_repo(verified_items)

    shipped_items = []
    repo_ship_results = []

    for repo_path, repo_items in repo_to_items.items():
        repo_result, repo_shipped = _ship_one_repo(repo_path, repo_items, driver, state_dir)
        repo_ship_results.append(repo_result)
        shipped_items.extend(repo_shipped)

    if shipped_items:
        result["shipped"] = shipped_items
    if repo_ship_results:
        result["shipped_repos"] = repo_ship_results

    return False


def _run_wave_inner(
    driver: AgentDriver,
    manifest: Dict[str, Any],
    *,
    state_dir: Optional[str] = None,
    git: Optional[Dict[str, str]] = None,
    resume_journal: bool = False,
    orchestrator_backend: Any = None,
    claim_ctx: "_ClaimContext",
) -> Dict[str, Any]:
    """Run a full multi-item wave through an AgentDriver backend.

    Implements the complete wave algorithm: preflight ownership guard, parallel
    build, bounded repair, optional adversarial review, and batched git ship.

    Supports resumable waves: if resume_journal=True and state_dir exists,
    skips items marked as verified in the journal and does trust-but-verify
    re-running of their tests. Releases stale leases from dead instances.

    Args:
        driver: AgentDriver instance providing dispatch_worker, run_command, etc.
        manifest: dict with:
          - items: list of item dicts with {slug, ownsFiles, prompt, testCmd, workDir, ...}
          - (optional) other manifest fields
        state_dir: path for coordination claims, cost tracking and the shipping
                   journal. Required when git is configured.
        git: optional dict with {expectTopLevel: str} for git operations. If None,
             ship phase is skipped.
        resume_journal: if True and state_dir exists, load journal and skip items
                       marked as verified (but re-run their tests for trust-but-verify).
        orchestrator_backend: optional OrchestratorBackend for the DECISION seat
                       (HS-2). None or the null HarnessOrchestratorBackend means
                       the live harness stays the orchestrator: Phase 6 remains
                       'deferred', byte-identical to pre-HS-2 (no key required,
                       no backend called). A live backend (e.g. from
                       build_orchestrator_backend(load_backend_config()) with a
                       seats.orchestrator block) routes a final_catch decision
                       per verified item through OrchestratorDriver.decide();
                       verdict 'block' stops that item from shipping.

    Returns:
        dict with structure:
          {
            "preflight_ok": bool,
            "aborted": bool,
            "abort_reason": str or None,
            "built": [
              {
                "slug": str,
                "dispatched": bool,
                "verified": bool,
                "testExit": int or None,
                "repairs": int,
                "error": str or None,
                "filesWritten": [str],
                "skipped_from_journal": bool (only if resume_journal=True),
              },
              ...
            ],
            "shipped": [str] or None (list of slugs, or None if git not configured),
            "ceiling": dict or None (from cost_ceiling.check, or None if no ceiling),
            "policy": dict (the resolved verification_policy),
            "resume_stats": dict (only if resume_journal=True) with:
              {
                "skipped_from_journal": int,
                "rebuilt": int,
              }
          }

    Fail-safe invariants:
      - Verified is True ONLY from run_command exit code 0.
      - Any exception in an item's dispatch -> verified=False for that item.
      - Cost ceiling: if check() says exceeded, abort immediately with no more dispatch.
      - Disjoint ownership: any overlap -> abort with structured error, no dispatch.

    Explicit-repo preflight (deprecate expectTopLevel default):
      When git shipping is configured AND a manifest contains ANY item with an
      explicit 'repo' field, items WITHOUT 'repo' are REJECTED at preflight
      with a clear error. This prevents silent mismatches caused by mixed
      manifests (some items use expectTopLevel default, others are explicit).

      Pure-legacy manifests (NO item has 'repo') keep the expectTopLevel
      default unchanged (backward compat). Fully-explicit manifests (ALL items
      have 'repo') work unchanged. Mixed manifests are fail-closed.

      Error: abort_reason="mixed_repo_manifest", with items_with_repo and
      items_without_repo counts in the result.
    """
    result = {
        "preflight_ok": False,
        "aborted": False,
        "abort_reason": None,
        "built": [],
        "shipped": None,
        "ceiling": None,
        "policy": None,
        "resume_stats": None,
    }

    if git is not None and not _has_state_dir(state_dir):
        result["aborted"] = True
        result["abort_reason"] = "state_dir_required"
        result["error"] = _GIT_STATE_DIR_ERROR
        return result

    # ========================================================================
    # HALT VALIDATION (fail-closed at wave entry)
    # ========================================================================
    # The halt kill-switch is a mandatory safety gate. Ensure it's available
    # before proceeding.
    try:
        _validate_halt_available(state_dir)
    except RuntimeError as e:
        result["aborted"] = True
        result["abort_reason"] = "halt_module_unavailable"
        result["error"] = str(e)
        result["preflight_ok"] = False
        return result

    # Ensure the state directory exists up-front: claims (EventStore) and
    # the journal both live under it. Without this, a fresh state_dir made
    # EventStore construction raise inside the claim block -- which is a
    # fail-closed SKIP (RS3-W N5), not a license to dispatch claim-less.
    if state_dir:
        try:
            Path(state_dir).mkdir(parents=True, exist_ok=True)
        except Exception:
            # Downstream consumers (claims, journal, ceiling) each fail
            # closed on their own if the directory is truly unusable.
            pass

    # Extract items from manifest.
    items = manifest.get("items", [])

    # ========================================================================
    # PHASE 0/1: Preflight (duplicate slugs, resume journal, repo resolution,
    # ownership guard). Each _preflight_* helper returns True to signal an
    # abort (result already populated identically to the former inline
    # `return result` escape it replaces).
    # ========================================================================
    if _preflight_check_duplicate_slugs(items, result):
        return result

    journal_state, resume_stats, resume_stats_lock = _preflight_load_resume_journal(
        state_dir, resume_journal, result
    )

    if _preflight_resolve_repos(items, git, result):
        return result

    if _preflight_check_ownership(items, result):
        return result

    result["preflight_ok"] = True

    # ========================================================================
    # PHASE 2: Resolve verification policy ONCE
    # ========================================================================
    (
        policy, repair_cap, spot_check_frac,
        pre_dispatch_repro_enabled, pre_dispatch_repro_timeout,
    ) = _resolve_verification_policy(driver, manifest, result)

    # ========================================================================
    # PHASE 3: Cost-ceiling gate (before build)
    # ========================================================================
    if _check_cost_ceiling(driver, state_dir, result, "cost_ceiling_exceeded"):
        return result

    # Check halt kill-switch after cost ceiling (same phase boundary)
    if _check_halt(state_dir, result, "halt_before_build"):
        return result

    # ========================================================================
    # PHASE 4: Build (PARALLEL with ThreadPoolExecutor)
    # ========================================================================
    built_items, failed_items = _build_items_parallel(
        items,
        driver=driver,
        claim_ctx=claim_ctx,
        state_dir=state_dir,
        journal_state=journal_state,
        resume_stats=resume_stats,
        resume_stats_lock=resume_stats_lock,
        pre_dispatch_repro_enabled=pre_dispatch_repro_enabled,
        pre_dispatch_repro_timeout=pre_dispatch_repro_timeout,
    )
    result["built"] = [item_result for _, _, item_result in built_items]

    # ====================================================================
    # INTERRUPT SEAM (for handoff-proof testing only): no-op for normal runs
    # ====================================================================
    if _should_interrupt_at_phase("build"):
        result["interrupted"] = True
        result["interrupt_phase"] = "build"
        return result

    # ========================================================================
    # PHASE 5: Bounded repair
    # ========================================================================
    if _repair_failed_items(failed_items, repair_cap, driver, state_dir, claim_ctx, result):
        return result

    # ========================================================================
    # PHASE 5.5: Verify-exact-gate (fake-green detection, INCREMENT 2)
    # ========================================================================
    _verify_exact_gate(items, result, spot_check_frac, driver, state_dir)

    # Check halt kill-switch before adversarial review
    if _check_halt(state_dir, result, "halt_before_adversarial_review"):
        return result

    # ========================================================================
    # PHASE 5.75: Adversarial review (opt-in via manifest, sampled, repair-routed)
    # ========================================================================
    _dispatch_adversarial_review_phase(
        manifest, policy, items, result, driver, state_dir, claim_ctx, repair_cap
    )

    # Check halt kill-switch before orchestrator final-catch
    if _check_halt(state_dir, result, "halt_before_final_catch"):
        return result

    # ========================================================================
    # PHASE 6: Adversarial review / orchestrator final catch (HS-2)
    # ========================================================================
    if _run_orchestrator_final_catch_phase(orchestrator_backend, items, result, state_dir, driver):
        return result

    # Check halt kill-switch before ship
    if _check_halt(state_dir, result, "halt_before_ship"):
        return result

    # ========================================================================
    # PHASE 7: Per-repo ship (git operations, if configured)
    # ========================================================================
    if git is not None:
        if _ship_verified_items_per_repo(git, items, result, driver, claim_ctx, state_dir=state_dir):
            return result

    return result


def result_to_report(wave_result: Dict[str, Any]) -> Dict[str, Any]:
    """Convert run_wave result dict to fleet_ledger Report JSON format.

    The Report JSON is compatible with `fleet_ledger.py append-wave` and contains:
      - tokens: {buildOut, verifyOut, repairOut, totalOut}
      - integration: {green: bool, ...}
      - repairsUsed: int
      - built: [item results]
      - preflight_ok: bool
      - aborted: bool

    Args:
        wave_result: dict returned from run_wave()

    Returns:
        dict in fleet_ledger Report format
    """
    built_items = wave_result.get("built", [])
    repairs_used = sum(item.get("repairs", 0) for item in built_items)

    # Determine if wave was fully green (all items verified and not aborted).
    # RS3-W N7: green must be False when ZERO items ran -- all() over an
    # empty list is vacuously True, which turned a wave where every item
    # silently vanished into a green report.
    shipped_repos = wave_result.get("shipped_repos") or []
    # Only a no-files ship can succeed without a push result.
    ship_ok = all(
        not repo.get("error")
        and (
            repo.get("pushed") is True
            or (
                "pushed" not in repo
                and repo.get("committed") is False
                and repo.get("no_changes") is True
            )
        )
        for repo in shipped_repos
    )
    green = (
        not wave_result.get("aborted", False)
        and len(built_items) > 0
        and all(item.get("verified", False) for item in built_items)
        and ship_ok
    )

    report = {
        "tokens": {
            "buildOut": 100,  # Placeholder; driver should track real tokens
            "verifyOut": 0,
            "repairOut": repairs_used * 50 if repairs_used > 0 else 0,
            "totalOut": 100 + repairs_used * 50,
        },
        "integration": {
            "green": green,
        },
        "repairsUsed": repairs_used,
        "built": built_items,
        "preflight_ok": wave_result.get("preflight_ok", False),
        "aborted": wave_result.get("aborted", False),
    }

    return report


def main():
    """CLI entrypoint for one-turn wave mode.

    Usage:
      python -m driver.wave_loop --manifest <path> [--one-turn] [--state-dir <path>] [--output <path>]

    The --one-turn flag enables the complete wave sequence in one invocation.
    Output is JSON (either to stdout or --output file).
    """
    import argparse

    parser = argparse.ArgumentParser(
        description="One-turn wave mode: run a complete wave (preflight - build - verify - repair - report)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python driver/wave_loop.py --manifest wave.json --one-turn
  python driver/wave_loop.py --manifest wave.json --one-turn --output report.json
  python driver/wave_loop.py --manifest wave.json --one-turn --state-dir ./state
        """,
    )

    parser.add_argument(
        "--manifest",
        required=True,
        type=str,
        help="Path to wave manifest JSON file (required)",
    )
    parser.add_argument(
        "--one-turn",
        action="store_true",
        help="Run the complete wave in one turn (preflight - build - verify - repair - report)",
    )
    parser.add_argument(
        "--state-dir",
        type=str,
        default=None,
        help="State directory for coordination, cost tracking and the shipping journal (required with --git)",
    )
    parser.add_argument(
        "--output",
        type=str,
        default=None,
        help="Output file for Report JSON (default: stdout)",
    )
    parser.add_argument(
        "--git",
        action="store_true",
        help="Enable git operations (stage, commit, push verified items)",
    )
    parser.add_argument(
        "--driver",
        choices=["claude", "codex", "codex-exec", "agy-headless", "copilot-cli"],
        default=None,
        help=(
            "OVERRIDE the configured worker seat (claude|codex|codex-exec|"
            "agy-headless|copilot-cli). Default: seats.worker from aesop.config.json, "
            "else claude"
        ),
    )
    parser.add_argument(
        "--config",
        default=None,
        help="Path to aesop.config.json (default: ./aesop.config.json)",
    )

    args = parser.parse_args()
    if args.git and not _has_state_dir(args.state_dir):
        parser.error(_GIT_STATE_DIR_ERROR)

    # Load manifest from JSON file.
    try:
        manifest_path = Path(args.manifest)
        if not manifest_path.exists():
            print(f"Error: manifest file not found: {args.manifest}", file=sys.stderr)
            return 1

        with open(manifest_path, encoding="utf-8") as f:
            manifest = json.load(f)
    except json.JSONDecodeError as e:
        print(f"Error: invalid JSON in manifest file: {e}", file=sys.stderr)
        return 1
    except Exception as e:
        print(f"Error: failed to load manifest: {e}", file=sys.stderr)
        return 1

    # Worker seat: seats.worker from aesop.config.json when present, else the
    # Claude Code driver (byte-identical default). --driver overrides.
    from wave_scheduler import resolve_worker_driver

    driver, driver_error = resolve_worker_driver(
        driver_override=args.driver,
        config_path=args.config,
        execute=False,
    )
    if driver_error:
        print(f"ERROR: {driver_error}", file=sys.stderr)
        return 1

    # Prepare git config if --git flag is used.
    git_config = None
    if args.git:
        # Get the current top-level directory as a guard.
        toplevel_result = driver.run_command("git rev-parse --show-toplevel")
        if toplevel_result.exit_code != 0:
            print("Error: could not determine git top-level directory", file=sys.stderr)
            return 1
        toplevel = toplevel_result.stdout.strip()
        git_config = {"expectTopLevel": toplevel}

    # Run the wave.
    try:
        result = run_wave(
            driver,
            manifest,
            state_dir=args.state_dir,
            git=git_config,
        )
    except Exception as e:
        print(f"Error: wave execution failed: {e}", file=sys.stderr)
        return 1

    # Convert result to Report JSON format.
    report = result_to_report(result)

    # Output Report JSON.
    report_json = json.dumps(report, indent=2)

    if args.output:
        try:
            with open(args.output, "w", encoding="utf-8") as f:
                f.write(report_json)
            print(f"Report written to {args.output}", file=sys.stderr)
        except Exception as e:
            print(f"Error: failed to write report file: {e}", file=sys.stderr)
            return 1
    else:
        print(report_json)

    # Return exit code based on wave status.
    # Exit 0 if wave completed (aborted or not), exit 1 if preflight failed.
    if not result.get("preflight_ok"):
        return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
