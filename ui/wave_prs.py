#!/usr/bin/env python3
"""Wave PR board collector — read-only snapshot of open PRs + feat/* branches.

Gathers the current wave's pull-request / branch status so the dashboard can
show CI, mergeability, age, and the top blocker at a glance without a trip to
GitHub. Read-only: only `gh pr list` and `git for-each-ref` are ever run, both
with a short timeout and cwd pinned to the repo root.

Robustness (wave-27 lesson): every subprocess text read passes
encoding='utf-8', errors='replace'. Missing `gh`, an un-authenticated `gh`, a
non-git cwd, or simply zero PRs all degrade to a well-formed empty payload
(available flag + human error), never an exception that 500s the endpoint.

A tiny module-level cache (default 5s) keeps repeated polls snappy — `gh pr
list` hits the network, so we do not want to run it on every dashboard tick.
"""
from datetime import datetime, timezone
import json
import os
import re
import shutil
import subprocess
import sys
import time
from urllib.parse import urlsplit

import config

# gh fields we request. statusCheckRollup carries per-check conclusions; we
# roll them up into one of passing/failing/pending/none client-agnostic states.
_GH_FIELDS = (
    "number,title,headRefName,headRefOid,mergeable,mergeStateStatus,isDraft,url,createdAt,"
    "reviewDecision,statusCheckRollup"
)
_LIFECYCLE_STATES = ("INTAKE", "ACR_SEAT", "FIX_R1", "FIX_R2", "READY_TO_LAND", "HELD_MATT", "SUPERSEDED_CANDIDATE")
_HEAD_BOUND_STATES = ("ACR_SEAT", "FIX_R1", "FIX_R2", "READY_TO_LAND")
_READY_MERGE_STATES = frozenset({"CLEAN", "HAS_HOOKS"})
_PASSING_CI_STRINGS = frozenset({"passing", "success", "pass", "green"})
_FAILING_CI_STRINGS = frozenset({"failing", "failure", "error", "red"})
_PENDING_CI_STRINGS = frozenset({"pending", "queued", "in_progress", "waiting"})
_POSITIVE_REVIEW_VALUES = frozenset({"APPROVED"})
_POSITIVE_REVIEW_KEYS = frozenset({"review_decision", "reviewDecision", "acr_verdict", "acrVerdict"})
_HELD_VERDICT_VALUES = frozenset({"ESCALATE_HUMAN", "HELD_MATT", "HOLD"})
_PENDING_VERDICT_VALUES = frozenset({"PENDING", "IN_PROGRESS", "RUNNING", "SEATED"})
_REVIEW_VERDICT_KEYS = frozenset({
    "review_decision", "reviewDecision",
    "acr_verdict", "acrVerdict", "verdict",
    "review_verdict", "reviewVerdict",
    "review_state", "reviewState",
    "review_status", "reviewStatus",
})
_FAILING_CHECK_STATES = frozenset({"FAILURE", "ERROR"})
_FAILING_CHECK_CONCLUSIONS = frozenset({
    "FAILURE", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED", "STARTUP_FAILURE",
})
_PENDING_CHECK_STATES = frozenset({"PENDING", "EXPECTED"})
_PENDING_CHECK_STATUSES = frozenset({"QUEUED", "IN_PROGRESS", "PENDING", "WAITING", "REQUESTED"})
_PASSING_CHECK_STATES = frozenset({"SUCCESS"})
_PASSING_CHECK_CONCLUSIONS = frozenset({"SUCCESS"})
_SKIPPED_CHECK_CONCLUSIONS = frozenset({"NEUTRAL", "SKIPPED"})
_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,64}$")
_SCP_GITHUB_RE = re.compile(r"^(?:[A-Za-z0-9._-]+@)?github\.com:/*([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)/?$", re.IGNORECASE)
_GIT_REPO_ENV_VARS = frozenset({
    "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_PREFIX", "GIT_SUPER_PREFIX", "GIT_NAMESPACE",
})

_CACHE_TTL_SECONDS = 5.0
_SUBPROCESS_TIMEOUT_SECONDS = 12

# Module-level cache: (expires_at_epoch, payload_dict). Guarded by the GIL for
# the simple read-modify-write here; the collector is I/O bound, not a hot loop.
_cache = {"expires": 0.0, "payload": None}


def _gh_bin():
    """Path to the GitHub CLI binary.

    Defaults to `gh` (resolved on PATH). Override with AESOP_GH_BIN to point at
    a specific install or a wrapper — read at call time so it stays live.
    """
    return os.environ.get("AESOP_GH_BIN", "gh")


def _resolve_gh_script(gh):
    if os.path.basename(gh) != gh or os.path.splitdrive(gh)[0]: return gh
    found = shutil.which(gh)
    if found: return os.path.abspath(found)
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        if entry and os.path.isfile(os.path.join(entry, gh)): return os.path.abspath(os.path.join(entry, gh))
    return gh


def _gh_cmd(*args):
    gh = _gh_bin()
    return ([sys.executable, _resolve_gh_script(gh)] if gh.lower().endswith(".py") else [gh]) + list(args)


def _run(cmd):
    """Run a subprocess, return (ok, stdout, stderr).

    ok is False on a missing binary, a non-zero exit, or a timeout. Text is
    decoded utf-8 with errors='replace' so undecodable bytes never raise.
    """
    try:
        env = {k: v for k, v in os.environ.items() if k not in _GIT_REPO_ENV_VARS}
        proc = subprocess.run(
            cmd,
            cwd=str(config.AESOP_ROOT),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_SUBPROCESS_TIMEOUT_SECONDS,
        )
    except FileNotFoundError:
        return False, "", f"{cmd[0]}: command not found"
    except subprocess.TimeoutExpired:
        return False, "", f"{cmd[0]}: timed out"
    except OSError as e:
        return False, "", f"{cmd[0]}: {e}"
    return proc.returncode == 0, proc.stdout or "", proc.stderr or ""


def _is_valid_status_check_rollup(status_check_rollup):
    """True when statusCheckRollup is a list of check objects with string/null fields."""
    if not isinstance(status_check_rollup, list):
        return False
    for check in status_check_rollup:
        if not isinstance(check, dict):
            return False
        for field in ("state", "status", "conclusion"):
            val = check.get(field)
            if val is not None and not isinstance(val, str):
                return False
    return True


def _parse_iso_epoch(raw):
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
        return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).timestamp()
    except ValueError:
        return None


def _evidence_stamp(raw_iso, fallback_epoch, now_epoch):
    ep = _parse_iso_epoch(raw_iso)
    if ep is None:
        ep = fallback_epoch
    iso = raw_iso.strip() if (isinstance(raw_iso, str) and _parse_iso_epoch(raw_iso) is not None) else time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ep))
    return iso, max(0, int(now_epoch - ep))


def _rollup_ci(status_check_rollup, head_sha=None):
    """Reduce gh's statusCheckRollup list to one state.

    Returns one of: 'passing', 'failing', 'pending', 'stale', 'unknown', 'none'.
    Requires at least one positive SUCCESS check; all-skipped/neutral rollups return 'none'.
    """
    if not status_check_rollup:
        return "none"
    saw_pending = saw_unknown = saw_stale = saw_positive = False
    for check in status_check_rollup:
        state = (check.get("state") or "").strip().upper()
        status = (check.get("status") or "").strip().upper()
        conclusion = (check.get("conclusion") or "").strip().upper()
        chk_sha = check.get("headSha") or check.get("head_sha")
        if head_sha and isinstance(chk_sha, str) and chk_sha.strip() and chk_sha.strip().lower() != head_sha:
            saw_stale = True
            continue
        if state in _FAILING_CHECK_STATES or conclusion in _FAILING_CHECK_CONCLUSIONS:
            return "failing"
        if state == "STALE" or conclusion == "STALE":
            saw_stale = True
            continue
        if state in _PENDING_CHECK_STATES or status in _PENDING_CHECK_STATUSES:
            saw_pending = True
            continue
        if state and state not in _PASSING_CHECK_STATES:
            saw_unknown = True
            continue
        if status and status != "COMPLETED":
            saw_unknown = True
            continue
        if conclusion and conclusion not in (_PASSING_CHECK_CONCLUSIONS | _SKIPPED_CHECK_CONCLUSIONS):
            saw_unknown = True
            continue
        if state in _PASSING_CHECK_STATES or conclusion in _PASSING_CHECK_CONCLUSIONS:
            saw_positive = True
            continue
        if conclusion in _SKIPPED_CHECK_CONCLUSIONS:
            continue
        saw_unknown = True
    if saw_stale:
        return "stale"
    if saw_unknown:
        return "unknown"
    if saw_pending:
        return "pending"
    return "passing" if saw_positive else "none"


def _rollup_evidence_ts(status_check_rollup, ci, head_sha=None):
    stamped = [((_parse_iso_epoch(ts) or float("-inf"), str(ts)), _rollup_ci([c], head_sha=head_sha), ts)
               for c in (status_check_rollup or []) if isinstance(c, dict) for ts in (c.get("completedAt") or c.get("startedAt"),) if ts]
    matching = [item for item in stamped if item[1] == ci] or stamped
    return max(matching, key=lambda x: x[0])[2] if matching else None


def _blocker(ci, mergeable, is_draft, review_decision, merge_state="", *, has_mergeable=True):
    """Top single blocker for a PR, or None only when positive readiness evidence holds."""
    ms = (merge_state or "").strip().upper()
    mergeable_u = (mergeable or "").strip().upper()
    review_u = (review_decision or "").strip().upper()
    if is_draft or ms == "DRAFT":
        return "Draft \u2014 not ready for review"
    if ci == "failing":
        return "CI failing"
    if mergeable_u == "CONFLICTING" or ms == "DIRTY":
        return "Merge conflict"
    if ci == "stale":
        return "CI checks stale"
    if ci == "pending":
        return "CI pending"
    if ci == "unknown":
        return "CI status unknown"
    if ci == "none":
        return "No checks reported"
    if review_u == "CHANGES_REQUESTED":
        return "Changes requested"
    if review_u == "REVIEW_REQUIRED":
        return "Review required"
    if ms == "UNSTABLE":
        return "Checks unstable"
    if ms == "BEHIND":
        return "Behind base branch"
    if ms == "BLOCKED":
        return "Blocked by branch protection"
    if ms and ms not in _READY_MERGE_STATES:
        return "Merge state unknown"
    if has_mergeable and mergeable_u != "MERGEABLE":
        return "Mergeability unknown"
    return None


def _readiness_state(lifecycle_state, ci, blocker, *, has_pr=True, is_stale=False):
    if not has_pr: return "no_pr"
    if lifecycle_state == "READY_TO_LAND" and blocker is None: return "ready"
    if is_stale or ci == "stale": return "stale"
    mapped = {"DRAFT": "draft", "DIRTY": "conflict", "FIX_R1": "changes_requested", "FIX_R2": "changes_requested", "HELD_MATT": "held", "SUPERSEDED_CANDIDATE": "superseded", "BEHIND": "behind", "BLOCKED": "blocked"}
    if lifecycle_state in mapped: return mapped[lifecycle_state]
    if ci == "failing" or lifecycle_state == "UNSTABLE": return "failing"
    if ci == "pending": return "pending"
    if ci == "none": return "no_checks"
    if lifecycle_state in ("INTAKE", "ACR_SEAT"): return "awaiting_review"
    return "exempt" if (ci == "exempt" and blocker is None) else "unknown"


def _classify_gh_pr(ci, mergeable, merge_state, is_draft, review):
    """Return (lifecycle_state, owner, next_action) truthfully reflecting GitHub PR state."""
    mergeable_u = (mergeable or "").strip().upper()
    ms = (merge_state or "").strip().upper() or "UNKNOWN"
    review_u = (review or "").strip().upper()

    if is_draft or ms == "DRAFT":
        return "DRAFT", "worker", "mark ready"
    if mergeable_u == "CONFLICTING" or ms == "DIRTY":
        return "DIRTY", "worker", "resolve conflicts"
    if review_u == "CHANGES_REQUESTED":
        return "FIX_R1", "worker", "fix r1"
    if ci == "passing" and mergeable_u == "MERGEABLE" and review_u == "APPROVED" and ms in _READY_MERGE_STATES:
        return "READY_TO_LAND", "orchestrator", "land"
    if ms == "UNSTABLE" or ci == "failing":
        return "UNSTABLE", "worker", "fix checks"
    if ms == "BEHIND":
        return "BEHIND", "worker", "update branch"
    if ms == "BLOCKED":
        if review_u == "REVIEW_REQUIRED":
            return "INTAKE", "orchestrator", "seat"
        return "BLOCKED", "orchestrator", "unblock"
    if ci != "passing" or ms not in _READY_MERGE_STATES or mergeable_u != "MERGEABLE":
        if review_u != "APPROVED":
            return "INTAKE", "orchestrator", "seat"
        return "UNKNOWN", "orchestrator", "recheck"
    return "INTAKE", "orchestrator", "seat"


def _collect_prs(repo_slug=""):
    """Return (available, error, prs). Never raises."""
    cmd = _gh_cmd("pr", "list", "--state", "open", "--limit", "100", "--json", _GH_FIELDS) + (["--repo", repo_slug] if repo_slug else [])
    ok, out, err = _run(cmd)
    if not ok:
        low = (err or "").lower()
        if "command not found" in low:
            return False, (f"{repo_slug}: GitHub CLI (gh) is not installed." if repo_slug else "GitHub CLI (gh) is not installed."), []
        if "auth" in low or "not logged" in low or "gh auth login" in low:
            return False, (f"{repo_slug}: GitHub CLI is not authenticated (run: gh auth login)." if repo_slug else "GitHub CLI is not authenticated (run: gh auth login)."), []
        if "not a git" in low or "no git repository" in low:
            return False, (f"{repo_slug}: Not a GitHub repository." if repo_slug else "Not a GitHub repository."), []
        # Any other failure: surface a trimmed reason, degrade to empty.
        reason = (err or "gh pr list failed").strip().splitlines()
        msg = reason[0] if reason else "gh pr list failed"
        return False, (f"{repo_slug}: {msg}" if repo_slug else msg), []

    try:
        raw = json.loads(out) if out.strip() else []
    except (ValueError, TypeError):
        return False, (f"{repo_slug}: Could not parse gh output." if repo_slug else "Could not parse gh output."), []

    if not isinstance(raw, list):
        return False, (f"{repo_slug}: Could not parse gh output." if repo_slug else "Could not parse gh output."), []

    prs = []
    for item in raw:
        if not isinstance(item, dict):
            return False, (f"{repo_slug}: Could not parse gh output." if repo_slug else "Could not parse gh output."), []
        rollup = item.get("statusCheckRollup")
        if "statusCheckRollup" in item and not _is_valid_status_check_rollup(rollup):
            return False, (f"{repo_slug}: Could not parse gh output." if repo_slug else "Could not parse gh output."), []
        head_sha = (item.get("headRefOid") or "").strip().lower() or None
        ci = _rollup_ci(rollup, head_sha=head_sha)
        mergeable = item.get("mergeable") or "UNKNOWN"
        raw_ms = item.get("mergeStateStatus")
        merge_state = raw_ms.strip().upper() if isinstance(raw_ms, str) and raw_ms.strip() else "UNKNOWN"
        is_draft = bool(item.get("isDraft"))
        review = item.get("reviewDecision") or ""
        pr_url = item.get("url") or ""
        pr_repo = repo_slug or _parse_github_repo_slug(pr_url)
        state, owner, next_action = _classify_gh_pr(ci, mergeable, merge_state, is_draft, review)
        blocker = _blocker(ci, mergeable, is_draft, review, merge_state=merge_state, has_mergeable=True)
        if blocker is None and state == "INTAKE":
            blocker = "Awaiting review seat"
        now_ep = time.time()
        chk_ts = _rollup_evidence_ts(rollup, ci, head_sha=head_sha)
        ev_at, ev_age = _evidence_stamp(chk_ts, now_ep, now_ep)
        prs.append({
            "repo": pr_repo, "number": item.get("number"), "title": item.get("title") or "(untitled)",
            "branch": item.get("headRefName") or "", "head_sha": head_sha, "url": pr_url,
            "ci": ci, "mergeable": mergeable, "merge_state_status": merge_state, "is_draft": is_draft, "review_decision": review,
            "created_at": item.get("createdAt") or "", "lifecycle_state": state,
            "owner": owner,
            "next_action": next_action,
            "acr_verdict": None,
            "blocker": blocker, "readiness_state": _readiness_state(state, ci, blocker, has_pr=True),
            "evidence_at": ev_at, "evidence_age_seconds": ev_age, "has_pr": True,
        })
    return True, None, prs


def _is_review_verdict_key(key):
    if not isinstance(key, str):
        return False
    low = key.lower()
    return key in _REVIEW_VERDICT_KEYS or low.endswith("_verdict") or low.endswith("verdict")


def _downgrade_unready_board_row(
    ci, ci_failing, ci_pending, ci_ready,
    mergeable_u, merge_state, merge_ready, merge_state_ok,
    is_draft, has_positive_review, adverse_review_values, explicit_blocker,
):
    if is_draft or merge_state == "DRAFT":
        return "DRAFT", "worker", "mark ready", "Draft \u2014 not ready for review"
    if mergeable_u == "CONFLICTING" or merge_state == "DIRTY":
        return "DIRTY", "worker", "resolve conflicts", "Merge conflict"
    if "CHANGES_REQUESTED" in adverse_review_values:
        return "FIX_R1", "worker", "fix r1", "Changes requested"
    if any(v in _HELD_VERDICT_VALUES for v in adverse_review_values):
        return "HELD_MATT", "orchestrator", "escalate", "Held for Matt"
    if merge_state == "UNSTABLE" or ci == "failing" or ci_failing:
        return "UNSTABLE", "worker", "fix checks", ("CI failing" if (ci == "failing" or ci_failing) else "Checks unstable")
    if merge_state == "BEHIND":
        return "BEHIND", "worker", "update branch", "Behind base branch"
    if merge_state == "BLOCKED":
        if "REVIEW_REQUIRED" in adverse_review_values:
            return "INTAKE", "orchestrator", "seat", "Review required"
        return "BLOCKED", "orchestrator", "unblock", "Blocked by branch protection"
    if ci == "pending" or ci_pending:
        return "UNKNOWN", "orchestrator", "recheck", "CI pending"
    if ci == "stale":
        return "UNKNOWN", "orchestrator", "recheck", "CI checks stale"
    if ci == "none":
        return "UNKNOWN", "orchestrator", "recheck", "No checks reported"
    if not ci_ready:
        return "UNKNOWN", "orchestrator", "recheck", "CI status unknown"
    if any(v in _PENDING_VERDICT_VALUES for v in adverse_review_values):
        return "ACR_SEAT", "reviewer", "review", "ACR review in progress"
    if "REVIEW_REQUIRED" in adverse_review_values:
        return "INTAKE", "orchestrator", "seat", "Review required"
    if adverse_review_values:
        return "UNKNOWN", "orchestrator", "recheck", "Review verdict unknown"
    if not has_positive_review:
        return "INTAKE", "orchestrator", "seat", "Awaiting review seat"
    if not merge_ready:
        return "UNKNOWN", "orchestrator", "recheck", ("Merge state unknown" if not merge_state_ok else "Mergeability unknown")
    return "UNKNOWN", "orchestrator", "recheck", explicit_blocker or "Merge readiness unknown"


def _read_pr_board(board_path):
    try:
        board_mtime = board_path.stat().st_mtime
        doc = json.loads(board_path.read_bytes().decode("utf-8-sig"))
    except (OSError, UnicodeDecodeError, ValueError) as exc: return False, f"Invalid fleet pr-board.json: {exc}", []
    if not isinstance(doc, list): return False, "Invalid fleet pr-board.json: expected list", []
    now_ep = time.time()
    seen, prs = set(), []
    for row in doc:
        if not isinstance(row, dict): return False, "Invalid fleet pr-board.json: row is not an object", []
        repo, pr, state, owner, action, raw_sha = row.get("repo"), row.get("pr"), row.get("lifecycle_state"), row.get("owner"), row.get("next_action"), row.get("head_sha")
        if not config.is_valid_repo_slug(repo) or isinstance(pr, bool) or not isinstance(pr, int) or pr < 1 or (repo.lower(), pr) in seen or "head_sha" not in row:
            return False, f"Invalid fleet pr-board.json row: {repo!r}#{pr!r}", []
        seen.add((repo.lower(), pr))
        if raw_sha is not None and (not isinstance(raw_sha, str) or not _SHA_RE.fullmatch(raw_sha.strip())): return False, f"Invalid head_sha in pr-board.json for {repo}#{pr}", []
        head_sha = raw_sha.strip().lower() if isinstance(raw_sha, str) else None
        if state not in _LIFECYCLE_STATES or (head_sha is None and state in _HEAD_BOUND_STATES) or not isinstance(owner, str) or not owner.strip() or not isinstance(action, str) or not action.strip() or (action.strip().lower() == "land" and state != "READY_TO_LAND"):
            return False, f"Invalid lifecycle fields in pr-board.json for {repo}#{pr}", []
        raw_ci = str(row.get("ci") or row.get("ci_state") or "").strip().lower()
        exempt_flags = [row[k] for k in ("checks_exempt", "ci_exempt") if k in row]
        is_exempt = (bool(exempt_flags) and all(v is True for v in exempt_flags)) or (not exempt_flags and raw_ci == "exempt")
        rollup = row.get("statusCheckRollup")
        if "statusCheckRollup" in row:
            if not _is_valid_status_check_rollup(rollup):
                return False, f"Invalid statusCheckRollup in pr-board.json for {repo}#{pr}", []
            ci = _rollup_ci(rollup, head_sha=head_sha)
            if ci == "none" and is_exempt:
                ci = "exempt"
        elif raw_ci in _PASSING_CI_STRINGS:
            ci = "passing"
        elif raw_ci in _FAILING_CI_STRINGS:
            ci = "failing"
        elif raw_ci in _PENDING_CI_STRINGS:
            ci = "pending"
        elif raw_ci == "stale":
            ci = "stale"
        elif raw_ci == "unknown":
            ci = "unknown"
        elif is_exempt:
            ci = "exempt"
        else:
            ci = "none"
        ci_failing = ci == "failing"
        ci_pending = ci == "pending"
        ci_ready = ci in ("passing", "exempt")
        for ci_key in ("ci", "ci_state"):
            raw_val = row.get(ci_key)
            if raw_val is None or (isinstance(raw_val, str) and not raw_val.strip()):
                continue
            if not isinstance(raw_val, str):
                ci_ready = False
                continue
            norm_ci = raw_val.strip().lower()
            if norm_ci in _FAILING_CI_STRINGS:
                ci_failing = True
                ci_ready = False
            elif norm_ci in _PENDING_CI_STRINGS:
                ci_pending = True
                ci_ready = False
            elif norm_ci in ("none", "no_checks") and is_exempt:
                continue
            elif norm_ci not in (_PASSING_CI_STRINGS | {"exempt"}):
                ci_ready = False
        is_draft = bool(row.get("is_draft") or row.get("isDraft"))
        raw_mergeable = row.get("mergeable")
        has_mergeable = raw_mergeable is not None and not (isinstance(raw_mergeable, str) and not raw_mergeable.strip())
        mergeable = raw_mergeable.strip() if isinstance(raw_mergeable, str) and raw_mergeable.strip() else ("UNKNOWN" if not has_mergeable else str(raw_mergeable))
        mergeable_u = raw_mergeable.strip().upper() if isinstance(raw_mergeable, str) and raw_mergeable.strip() else ("" if not has_mergeable else "__INVALID__")
        mergeable_ok = (not has_mergeable) or (mergeable_u == "MERGEABLE")
        merge_states_present = []
        merge_state_invalid = False
        for ms_key in ("merge_state_status", "mergeStateStatus"):
            raw_ms = row.get(ms_key)
            if raw_ms is None or (isinstance(raw_ms, str) and not raw_ms.strip()):
                continue
            if isinstance(raw_ms, str):
                merge_states_present.append(raw_ms.strip().upper())
            else:
                merge_state_invalid = True
        non_ready_ms = [ms for ms in merge_states_present if ms not in _READY_MERGE_STATES]
        merge_state = non_ready_ms[0] if non_ready_ms else (merge_states_present[0] if merge_states_present else "")
        merge_state_ok = (not merge_state_invalid) and (not non_ready_ms)
        merge_ready = mergeable_ok and merge_state_ok
        review_values = []
        for r_key in ("review_decision", "reviewDecision"):
            r_val = row.get(r_key)
            if isinstance(r_val, str) and r_val.strip():
                review_values.append(r_val.strip())
        non_approved_reviews = [v for v in review_values if v.upper() not in _POSITIVE_REVIEW_VALUES]
        review = non_approved_reviews[0] if non_approved_reviews else (review_values[0] if review_values else "")
        has_positive_review = False
        adverse_review_values = []
        for key, val in row.items():
            if not _is_review_verdict_key(key):
                continue
            if val is None or (isinstance(val, str) and not val.strip()):
                continue
            if isinstance(val, str):
                norm = val.strip().upper()
                if norm in _POSITIVE_REVIEW_VALUES:
                    if key in _POSITIVE_REVIEW_KEYS:
                        has_positive_review = True
                else:
                    adverse_review_values.append(norm)
            else:
                adverse_review_values.append("__INVALID__")
        review_ready = has_positive_review and not adverse_review_values
        raw_row_blocker = row.get("blocker")
        if isinstance(raw_row_blocker, str):
            row_blocker = raw_row_blocker.strip() or None
        elif raw_row_blocker in (None, False):
            row_blocker = None
        else:
            row_blocker = str(raw_row_blocker)
        is_stale = bool(row.get("stale")) or ci == "stale"
        hv_blocker = None
        for sha_key in ("evidence_head_sha", "verdict_head_sha", "checked_head_sha"):
            ev_sha = row.get(sha_key)
            if isinstance(ev_sha, str) and ev_sha.strip() and head_sha and ev_sha.strip().lower() != head_sha:
                is_stale = True
                hv_blocker = "Stale evidence for previous head"
        hv = row.get("head_verdict")
        if hv is not None and not isinstance(hv, (dict, str)):
            return False, f"Invalid head_verdict in pr-board.json for {repo}#{pr}", []
        if isinstance(hv, dict):
            raw_parts = hv.get("failing_parts")
            if raw_parts is not None and (not isinstance(raw_parts, list) or any(not isinstance(x, str) or not x.strip() for x in raw_parts)):
                return False, f"Invalid head_verdict.failing_parts in pr-board.json for {repo}#{pr}", []
            parts_fail = [x.strip() for x in (raw_parts or [])]
            hv_sha = hv.get("head_sha")
            if hv_sha is not None and not isinstance(hv_sha, str):
                return False, f"Invalid head_verdict.head_sha in pr-board.json for {repo}#{pr}", []
            if isinstance(hv_sha, str) and hv_sha.strip() and head_sha and hv_sha.strip().lower() != head_sha:
                is_stale = True
                hv_blocker = "Stale head verdict for previous commit"
            elif parts_fail or str(hv.get("overall") or "").strip().upper() != "MERGEABLE":
                hv_blocker = f"Head verdict not mergeable ({', '.join(parts_fail)})" if parts_fail else "Head verdict not mergeable"
        elif isinstance(hv, str) and hv.strip() and hv.strip().upper() != "MERGEABLE":
            hv_blocker = "Head verdict not mergeable"
        if "eligible_to_land" in row and not isinstance(row.get("eligible_to_land"), bool):
            return False, f"Invalid eligible_to_land in pr-board.json for {repo}#{pr}", []
        elig_veto = row.get("eligible_to_land") is False
        specific_blocker = hv_blocker or _blocker(ci, mergeable, is_draft, review, merge_state=merge_state, has_mergeable=has_mergeable) or row_blocker
        explicit_blocker = specific_blocker or ("Not eligible to land" if elig_veto else None)
        ready_allowed = ci_ready and review_ready and explicit_blocker is None and merge_ready and not is_draft and not is_stale
        state_out, owner_out, action_out = state, owner.strip(), action.strip()
        downgrade_blocker = None
        if (state_out == "READY_TO_LAND" or action_out.lower() == "land") and not ready_allowed:
            if is_stale or hv_blocker:
                state_out, owner_out, action_out, downgrade_blocker = "UNKNOWN", "orchestrator", "recheck", (hv_blocker or "Evidence stale")
            else:
                state_out, owner_out, action_out, downgrade_blocker = _downgrade_unready_board_row(
                    ci, ci_failing, ci_pending, ci_ready,
                    mergeable_u, merge_state, merge_ready, merge_state_ok,
                    is_draft, has_positive_review, adverse_review_values, explicit_blocker,
                )
        blocker = explicit_blocker or downgrade_blocker or {
            "READY_TO_LAND": None,
            "ACR_SEAT": "ACR review in progress",
            "FIX_R1": "Changes requested (fix r1)",
            "FIX_R2": "Changes requested (fix r2)",
            "HELD_MATT": "Held for Matt",
            "SUPERSEDED_CANDIDATE": "Superseded candidate",
            "INTAKE": "Awaiting review seat",
            "UNKNOWN": "CI status unknown" if not ci_ready else "Merge readiness unknown",
        }.get(state_out)
        raw_verdict = row.get("acr_verdict")
        verdict = raw_verdict if (isinstance(raw_verdict, str) and raw_verdict.strip()) else ("APPROVED" if state_out == "READY_TO_LAND" else "CHANGES_REQUESTED" if state_out in ("FIX_R1", "FIX_R2") else "PENDING" if state_out == "ACR_SEAT" else None)
        ev_at, ev_age = _evidence_stamp(row.get("evidence_at") or row.get("verified_at") or row.get("updated_at"), board_mtime, now_ep)
        prs.append({"repo": repo, "number": pr, "title": str(row.get("title") or f"{repo}#{pr}"), "branch": str(row.get("branch") or row.get("headRefName") or (head_sha[:8] if head_sha else "")), "head_sha": head_sha, "url": str(row.get("url") or f"https://github.com/{repo}/pull/{pr}"), "ci": ci, "mergeable": mergeable, "merge_state_status": merge_state or None, "is_draft": is_draft, "review_decision": review, "created_at": str(row.get("created_at") or row.get("createdAt") or ""), "lifecycle_state": state_out, "owner": owner_out, "next_action": action_out, "acr_verdict": verdict, "blocker": blocker, "readiness_state": _readiness_state(state_out, ci, blocker, has_pr=True, is_stale=is_stale), "evidence_at": ev_at, "evidence_age_seconds": ev_age, "has_pr": True})
    prs.sort(key=lambda p: (p["repo"].lower(), -(p["number"] or 0)))
    return True, None, prs


def _parse_github_repo_slug(text):
    if not isinstance(text, str):
        return ""
    raw = text.strip()
    if not raw:
        return ""
    if "://" in raw:
        try:
            parsed = urlsplit(raw)
            hostname = (parsed.hostname or "").lower()
            _ = parsed.port
        except ValueError:
            return ""
        if parsed.scheme.lower() not in ("http", "https", "ssh", "git", "git+ssh") or hostname != "github.com":
            return ""
        parts = parsed.path.strip("/").split("/")
        if len(parts) < 2 or (len(parts) > 2 and parts[2] != "pull"):
            return ""
        owner, name = parts[0], parts[1]
        if len(parts) == 2 and name.endswith(".git"):
            name = name[:-4]
    else:
        match = _SCP_GITHUB_RE.match(raw)
        if not match:
            return ""
        owner, name = match.group(1), match.group(2)
        if name.endswith(".git"):
            name = name[:-4]
    slug = f"{owner}/{name}"
    return slug if config.is_valid_repo_slug(slug) else ""


def _resolve_local_repo_slug():
    for cmd in (["git", "remote", "get-url", "origin"], ["git", "config", "--get", "remote.origin.url"]):
        ok, out, _err = _run(cmd)
        if ok:
            slug = _parse_github_repo_slug(out)
            if slug:
                return slug
    return ""


def _project_wave_prs(snapshot, repo):
    source = snapshot["source"]
    all_prs = snapshot["prs"]
    repo_errors = snapshot.get("repo_errors") or {}
    all_repos = snapshot["repos"]
    generated_at = snapshot["generated_at"]
    ev_at, ev_age = _evidence_stamp(snapshot.get("evidence_at"), snapshot.get("evidence_epoch") or time.time(), time.time())
    meta = {"source": source, "generated_at": generated_at, "evidence_at": ev_at, "evidence_age_seconds": ev_age, "repo_errors": dict(repo_errors)}
    if repo:
        repo_key = repo.lower()
        if source == "gh-repos":
            repo_err = repo_errors.get(repo_key)
            if repo_err:
                return {"available": False, "error": repo_err, **meta, "repos": all_repos, "prs": []}
            return {"available": True, "error": None, **meta, "repos": all_repos, "prs": [p for p in all_prs if (p.get("repo") or "").lower() == repo_key]}
        if not snapshot["available"]:
            return {"available": False, "error": snapshot["error"], **meta, "repos": all_repos, "prs": []}
        return {"available": True, "error": None, **meta, "repos": all_repos, "prs": [p for p in all_prs if (p.get("repo") or "").lower() == repo_key]}
    if not snapshot["available"]:
        if source == "gh-repos":
            return {"available": False, "error": snapshot["error"], **meta, "repos": all_repos, "prs": all_prs}
        return {"available": False, "error": snapshot["error"], **meta, "repos": [], "prs": []}
    return {"available": True, "error": None, **meta, "repos": all_repos, "prs": all_prs}


def _collect_branch_only(pr_branches, repo_slug=""):
    """feat/* branches (local + remote) that have no open PR yet.

    Best-effort: a git failure just yields nothing extra (PRs still render).
    """
    ok, out, _err = _run([
        "git", "for-each-ref", "--format=%(refname:short)",
        "refs/heads/feat/", "refs/remotes/origin/feat/",
    ])
    if not ok:
        return []
    seen = set()
    rows = []
    for line in out.splitlines():
        name = line.strip()
        if not name:
            continue
        # Normalize origin/feat/x -> feat/x so local+remote of one branch dedupe.
        branch = name[len("origin/"):] if name.startswith("origin/") else name
        if branch in seen or branch in pr_branches:
            continue
        seen.add(branch)
        rows.append({
            "repo": repo_slug,
            "number": None,
            "title": branch,
            "branch": branch,
            "url": "",
            "ci": "none",
            "mergeable": "UNKNOWN",
            "is_draft": False,
            "review_decision": "",
            "created_at": "",
            "blocker": "No PR opened yet",
            "readiness_state": "no_pr",
            "evidence_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "evidence_age_seconds": 0,
            "has_pr": False,
        })
    return rows


def get_wave_prs(force=False, repo=None):
    """Snapshot of open PRs + PR-less feat/* branches for the PR board.

    Shape:
        {
          "available": bool,      # False when gh is missing/unauthed
          "error": str | None,    # human reason when available is False
          "generated_at": str,    # ISO 8601 UTC
          "prs": [ {number, title, branch, url, ci, mergeable, is_draft,
                    review_decision, created_at, blocker, has_pr}, ... ]
        }

    Cached for _CACHE_TTL_SECONDS so rapid polls don't re-run gh. Never raises.
    """
    if repo is not None and not config.is_valid_repo_slug(repo):
        return {"available": False, "error": "Invalid repo parameter (expected owner/repo).", "source": "invalid", "repos": [], "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "prs": []}
    # Zero-key demo mode: gh is never invoked; serve the fabricated PR board
    # (now-relative timestamps) so strangers see a populated board. No-op in
    # default mode.
    import demo
    if demo.enabled():
        data = demo.get_demo_wave_prs()
        return {**data, "prs": [p for p in data["prs"] if (p.get("repo") or "").lower() == repo.lower()]} if repo else data

    now, board_path = time.time(), config.resolve_pr_board_file()
    try: st = board_path.stat() if board_path.exists() else None; board_sig = (st.st_mtime_ns, st.st_size) if st else None
    except OSError: board_sig = "err"
    sig = (str(config.AESOP_ROOT), str(board_path), board_sig, tuple(config.FLEET_REPOS), _gh_bin())
    if not force and _cache["payload"] is not None and _cache.get("sig") == sig and now < _cache["expires"]:
        return _project_wave_prs(_cache["payload"], repo)

    repo_errors = {}
    if board_path.exists():
        source, (available, error, prs) = "pr-board", _read_pr_board(board_path)
    elif config.FLEET_REPOS:
        source, prs = "gh-repos", []
        for slug in config.FLEET_REPOS:
            ok, err_msg, repo_prs = _collect_prs(slug)
            if ok:
                prs.extend(repo_prs)
            else:
                repo_errors[slug.lower()] = err_msg or f"{slug}: gh pr list failed"
        prs.sort(key=lambda p: (p["repo"].lower(), -(p["number"] or 0)))
        available = not repo_errors
        error = "; ".join(repo_errors.values()) if repo_errors else None
    else:
        source, (available, error, prs) = "gh-local", _collect_prs("")
        if available:
            origin_slug = _resolve_local_repo_slug()
            pr_branches = {p["branch"] for p in prs if p.get("branch")}
            prs = prs + _collect_branch_only(pr_branches, repo_slug=origin_slug)
            # Sort: PRs first (by number desc), then branch-only rows by name.
            prs.sort(key=lambda p: (p["number"] is None, -(p["number"] or 0), p["branch"]))

    finished_at = time.time()
    ev_epoch = (st.st_mtime if (source == "pr-board" and st) else finished_at)
    snapshot = {
        "available": available,
        "error": error,
        "source": source,
        "repos": sorted({p["repo"] for p in prs if p.get("repo")}, key=str.lower),
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(finished_at)),
        "evidence_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ev_epoch)),
        "evidence_epoch": ev_epoch,
        "prs": prs,
        "repo_errors": repo_errors,
    }
    _cache.update({"payload": snapshot, "sig": sig, "expires": finished_at + _CACHE_TTL_SECONDS})
    return _project_wave_prs(snapshot, repo)
