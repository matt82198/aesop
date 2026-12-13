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
import json
import os
import re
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
_FAILING_CHECK_STATES = frozenset({"FAILURE", "ERROR"})
_FAILING_CHECK_CONCLUSIONS = frozenset({
    "FAILURE", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED", "STARTUP_FAILURE", "STALE",
})
_PENDING_CHECK_STATES = frozenset({"PENDING", "EXPECTED"})
_PENDING_CHECK_STATUSES = frozenset({"QUEUED", "IN_PROGRESS", "PENDING", "WAITING", "REQUESTED"})
_PASSING_CHECK_STATES = frozenset({"SUCCESS"})
_PASSING_CHECK_CONCLUSIONS = frozenset({"SUCCESS", "NEUTRAL", "SKIPPED"})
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


def _gh_cmd(*args):
    gh = _gh_bin()
    return ([sys.executable, gh] if gh.lower().endswith(".py") else [gh]) + list(args)


def _run(cmd):
    """Run a subprocess, return (ok, stdout, stderr).

    ok is False on a missing binary, a non-zero exit, or a timeout. Text is
    decoded utf-8 with errors='replace' so undecodable bytes never raise.
    """
    try:
        env = None
        if cmd and os.path.basename(str(cmd[0])).lower() in ("git", "git.exe"):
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


def _rollup_ci(status_check_rollup):
    """Reduce gh's statusCheckRollup list to one state.

    Returns one of: 'passing', 'failing', 'pending', 'unknown', 'none'.
    Color-independent label; the frontend pairs it with an icon + text so
    status never rides on color alone.
    """
    if not status_check_rollup:
        return "none"
    saw_pending = False
    saw_unknown = False
    for check in status_check_rollup:
        # CheckRun uses `status`/`conclusion`; StatusContext uses `state`.
        state = (check.get("state") or "").strip().upper()
        status = (check.get("status") or "").strip().upper()
        conclusion = (check.get("conclusion") or "").strip().upper()

        if state in _FAILING_CHECK_STATES or conclusion in _FAILING_CHECK_CONCLUSIONS:
            return "failing"
        if state in _PENDING_CHECK_STATES or status in _PENDING_CHECK_STATUSES:
            saw_pending = True
            continue
        if state and state not in _PASSING_CHECK_STATES:
            saw_unknown = True
            continue
        if status and status != "COMPLETED":
            saw_unknown = True
            continue
        if conclusion and conclusion not in _PASSING_CHECK_CONCLUSIONS:
            saw_unknown = True
            continue
        if state in _PASSING_CHECK_STATES or conclusion in _PASSING_CHECK_CONCLUSIONS:
            continue
        saw_unknown = True
    if saw_unknown:
        return "unknown"
    if saw_pending:
        return "pending"
    return "passing"


def _blocker(ci, mergeable, is_draft, review_decision, merge_state=""):
    """Top single blocker for a PR, or None when it looks ready to merge."""
    ms = (merge_state or "").strip().upper()
    if is_draft or ms == "DRAFT":
        return "Draft — not ready for review"
    if ci == "failing":
        return "CI failing"
    if (mergeable or "").upper() == "CONFLICTING" or ms == "DIRTY":
        return "Merge conflict"
    if ci == "pending":
        return "CI pending"
    if ci == "unknown":
        return "CI status unknown"
    if (review_decision or "").upper() == "CHANGES_REQUESTED":
        return "Changes requested"
    if (review_decision or "").upper() == "REVIEW_REQUIRED":
        return "Review required"
    if ms == "UNSTABLE":
        return "Checks unstable"
    if ms == "BEHIND":
        return "Behind base branch"
    if ms == "BLOCKED":
        return "Blocked by branch protection"
    if ms and ms not in _READY_MERGE_STATES:
        return "Merge state unknown"
    if (mergeable or "").upper() == "UNKNOWN" and ms in _READY_MERGE_STATES:
        return "Mergeability unknown"
    return None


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
        if rollup is not None and not _is_valid_status_check_rollup(rollup):
            return False, (f"{repo_slug}: Could not parse gh output." if repo_slug else "Could not parse gh output."), []
        ci = _rollup_ci(rollup)
        mergeable = item.get("mergeable") or "UNKNOWN"
        raw_ms = item.get("mergeStateStatus")
        merge_state = raw_ms.strip().upper() if isinstance(raw_ms, str) and raw_ms.strip() else "UNKNOWN"
        is_draft = bool(item.get("isDraft"))
        review = item.get("reviewDecision") or ""
        head_sha = (item.get("headRefOid") or "").strip().lower() or None
        pr_url = item.get("url") or ""
        pr_repo = repo_slug or _parse_github_repo_slug(pr_url)
        state, owner, next_action = _classify_gh_pr(ci, mergeable, merge_state, is_draft, review)
        prs.append({
            "repo": pr_repo, "number": item.get("number"), "title": item.get("title") or "(untitled)",
            "branch": item.get("headRefName") or "", "head_sha": head_sha, "url": pr_url,
            "ci": ci, "mergeable": mergeable, "merge_state_status": merge_state, "is_draft": is_draft, "review_decision": review,
            "created_at": item.get("createdAt") or "", "lifecycle_state": state,
            "owner": owner,
            "next_action": next_action,
            "acr_verdict": None,
            "blocker": _blocker(ci, mergeable, is_draft, review, merge_state=merge_state), "has_pr": True,
        })
    return True, None, prs


def _read_pr_board(board_path):
    try: doc = json.loads(board_path.read_bytes().decode("utf-8-sig"))
    except (OSError, UnicodeDecodeError, ValueError) as exc: return False, f"Invalid fleet pr-board.json: {exc}", []
    if not isinstance(doc, list): return False, "Invalid fleet pr-board.json: expected list", []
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
        rollup = row.get("statusCheckRollup")
        has_explicit_ci = rollup is not None or bool(raw_ci)
        if rollup is not None:
            if not _is_valid_status_check_rollup(rollup):
                return False, f"Invalid statusCheckRollup in pr-board.json for {repo}#{pr}", []
            ci = _rollup_ci(rollup)
        elif raw_ci in ("passing", "success", "pass", "green"):
            ci = "passing"
        elif raw_ci in ("failing", "failure", "error", "red"):
            ci = "failing"
        elif raw_ci in ("pending", "queued", "in_progress", "waiting"):
            ci = "pending"
        else:
            ci = "none"
        mergeable, is_draft, review = str(row.get("mergeable") or "UNKNOWN"), bool(row.get("is_draft") or row.get("isDraft")), str(row.get("review_decision") or row.get("reviewDecision") or "")
        raw_ms = row.get("merge_state_status")
        if not (isinstance(raw_ms, str) and raw_ms.strip()):
            raw_ms = row.get("mergeStateStatus")
        merge_state = raw_ms.strip().upper() if isinstance(raw_ms, str) and raw_ms.strip() else ""
        explicit_blocker = _blocker(ci, mergeable, is_draft, review, merge_state=merge_state)
        state_out, owner_out, action_out = state, owner.strip(), action.strip()
        if state_out == "READY_TO_LAND" and (explicit_blocker is not None or (has_explicit_ci and ci != "passing")):
            state_out, owner_out, action_out = _classify_gh_pr(ci, mergeable, merge_state, is_draft, review)
            if state_out == "READY_TO_LAND" or action_out.lower() == "land":
                state_out, owner_out, action_out = "UNKNOWN", "orchestrator", "recheck"
        blocker = explicit_blocker or {
            "READY_TO_LAND": None,
            "ACR_SEAT": "ACR review in progress",
            "FIX_R1": "Changes requested (fix r1)",
            "FIX_R2": "Changes requested (fix r2)",
            "HELD_MATT": "Held for Matt",
            "SUPERSEDED_CANDIDATE": "Superseded candidate",
            "INTAKE": "Awaiting review seat",
            "UNKNOWN": "CI status unknown" if has_explicit_ci and ci != "passing" else "Merge readiness unknown",
        }.get(state_out)
        verdict = row.get("acr_verdict") or ("APPROVED" if state_out == "READY_TO_LAND" else "CHANGES_REQUESTED" if state_out in ("FIX_R1", "FIX_R2") else "PENDING" if state_out == "ACR_SEAT" else None)
        prs.append({"repo": repo, "number": pr, "title": str(row.get("title") or f"{repo}#{pr}"), "branch": str(row.get("branch") or row.get("headRefName") or (head_sha[:8] if head_sha else "")), "head_sha": head_sha, "url": str(row.get("url") or f"https://github.com/{repo}/pull/{pr}"), "ci": ci, "mergeable": mergeable, "merge_state_status": merge_state or None, "is_draft": is_draft, "review_decision": review, "created_at": str(row.get("created_at") or row.get("createdAt") or ""), "lifecycle_state": state_out, "owner": owner_out, "next_action": action_out, "acr_verdict": verdict, "blocker": blocker, "has_pr": True})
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
    if repo:
        repo_key = repo.lower()
        if source == "gh-repos":
            repo_err = repo_errors.get(repo_key)
            if repo_err:
                return {"available": False, "error": repo_err, "source": source, "repos": all_repos, "generated_at": generated_at, "prs": []}
            return {"available": True, "error": None, "source": source, "repos": all_repos, "generated_at": generated_at, "prs": [p for p in all_prs if (p.get("repo") or "").lower() == repo_key]}
        if not snapshot["available"]:
            return {"available": False, "error": snapshot["error"], "source": source, "repos": all_repos, "generated_at": generated_at, "prs": []}
        return {"available": True, "error": None, "source": source, "repos": all_repos, "generated_at": generated_at, "prs": [p for p in all_prs if (p.get("repo") or "").lower() == repo_key]}
    if not snapshot["available"]:
        return {"available": False, "error": snapshot["error"], "source": source, "repos": [], "generated_at": generated_at, "prs": []}
    return {"available": True, "error": None, "source": source, "repos": all_repos, "generated_at": generated_at, "prs": all_prs}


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
    snapshot = {
        "available": available,
        "error": error,
        "source": source,
        "repos": sorted({p["repo"] for p in prs if p.get("repo")}, key=str.lower),
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(finished_at)),
        "prs": prs,
        "repo_errors": repo_errors,
    }
    _cache.update({"payload": snapshot, "sig": sig, "expires": finished_at + _CACHE_TTL_SECONDS})
    return _project_wave_prs(snapshot, repo)
