#!/usr/bin/env python3
"""Wave PR failure drill-down collector — CI job logs and failure details.

Provides structured access to GitHub CI job logs and failure details for a given
PR number. When the Wave PR Board shows a red PR row, the UI can drill down via
this endpoint to see which checks failed, their logs, and stderr excerpts.

Backend:
  - Shells `gh run view --json jobs` to list jobs for the latest run on a PR branch
  - For failing jobs, shells `gh api repos/{owner}/{repo}/actions/jobs/{id}/logs`
    to fetch the full log, extracts ~100-line tail excerpt
  - 5-second cache per PR to avoid hammering GitHub API
  - Degrades to {available:false, error:...} when gh is missing/unauthed (never 500)
  - Honors AESOP_GH_BIN override; all text uses encoding='utf-8', errors='replace'

Response shape when available:
  {
    "available": true,
    "error": null,
    "pr_number": <int>,
    "branch": "<str>",
    "latest_run": {
      "id": "<str>",
      "name": "<str>",
      "status": "completed" | "in_progress" | "queued",
      "conclusion": "success" | "failure" | "cancelled" | "timed_out" | null,
      "url": "<str>"
    },
    "jobs": [
      {
        "id": <int>,
        "name": "<str>",
        "status": "completed" | "in_progress" | "queued",
        "conclusion": "success" | "failure" | "cancelled" | "timed_out" | null,
        "url": "<str>",
        "log_excerpt": "<str>" | null  # ~100 lines, tail-truncated; null if fetch fails
      },
      ...
    ]
  }

When gh is missing/unauthed:
  {
    "available": false,
    "error": "<human reason>",
    "pr_number": <int>,
    "branch": "",
    "latest_run": null,
    "jobs": []
  }
"""
import json
import os
import subprocess
import sys
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

import config
import wave_prs

_CACHE_TTL_SECONDS = 5.0
_CACHE_MAX_ENTRIES = 128
_SUBPROCESS_TIMEOUT_SECONDS = 12
_LOG_EXCERPT_LINES = 100
_GIT_REPO_ENV_VARS = wave_prs._GIT_REPO_ENV_VARS

# Module-level cache: {(root, repo, pr_number, gh): (expires_at_epoch, payload_dict)}
_cache: Dict[Any, Tuple[float, Dict[str, Any]]] = {}
_cache_lock = threading.Lock()


def _gh_bin() -> str:
    """Path to the GitHub CLI binary.

    Defaults to `gh` (resolved on PATH). Override with AESOP_GH_BIN to point at
    a specific install or a wrapper — read at call time so it stays live.
    """
    return os.environ.get("AESOP_GH_BIN", "gh")


def _gh_cmd(*args: str) -> List[str]:
    gh = _gh_bin()
    return ([sys.executable, wave_prs._resolve_gh_script(gh)] if gh.lower().endswith(".py") else [gh]) + list(args)


def _run(cmd: List[str]) -> Tuple[bool, str, str]:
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


def _get_pr_head(pr_number: int, repo: Optional[str] = None) -> Tuple[Optional[str], Optional[str]]:
    """Get (headRefName, headRefOid) for a PR number via gh pr view.

    Returns (branch, head_sha) or (None, None) if lookup fails or lacks head SHA.
    """
    ok, out, _err = _run(
        _gh_cmd("pr", "view", str(pr_number), "--json", "headRefName,headRefOid")
        + (["--repo", repo] if repo else [])
    )
    if not ok or not out.strip():
        return None, None
    try:
        data = json.loads(out)
    except (ValueError, TypeError):
        return None, None
    if not isinstance(data, dict):
        return None, None
    raw_branch = data.get("headRefName")
    raw_sha = data.get("headRefOid")
    branch = raw_branch.strip() if isinstance(raw_branch, str) and raw_branch.strip() else None
    head_sha = raw_sha.strip().lower() if isinstance(raw_sha, str) and raw_sha.strip() else None
    if not branch or not head_sha:
        return None, None
    return branch, head_sha


def _get_branch_for_pr(pr_number: int, repo: Optional[str] = None) -> Optional[str]:
    """Get the branch name for a PR number via gh pr view.

    Returns the headRefName (branch) for the PR, or None if lookup fails.
    """
    branch, _head_sha = _get_pr_head(pr_number, repo=repo)
    return branch


def _first_err_line(err: str, fallback: str) -> str:
    lines = [line.strip() for line in (err or "").splitlines() if line.strip()]
    return lines[0] if lines else fallback


def _get_latest_run(
    branch: str,
    repo: Optional[str] = None,
    head_sha: Optional[str] = None,
) -> Tuple[bool, Optional[str], Optional[Dict[str, Any]]]:
    """Get the latest workflow run matching a PR's branch and head commit SHA.

    Shells: gh run list --branch <branch> --commit <head_sha> --limit 20 --json databaseId,name,status,conclusion,url,headSha
    Returns (ok, error, run) where run is None when no run matches the PR's head SHA.
    """
    target_sha = head_sha.strip().lower() if isinstance(head_sha, str) and head_sha.strip() else ""
    if not target_sha:
        return False, "Missing PR head commit SHA for workflow run lookup.", None
    ok, out, err = _run(
        _gh_cmd(
            "run", "list",
            "--branch", branch,
            "--commit", target_sha,
            "--limit", "20",
            "--json", "databaseId,name,status,conclusion,url,headSha",
        )
        + (["--repo", repo] if repo else [])
    )
    if not ok:
        return False, _first_err_line(err, "gh run list failed"), None
    if not out.strip():
        return True, None, None
    try:
        data = json.loads(out)
    except (ValueError, TypeError):
        return False, "Could not parse gh run list output.", None
    if not isinstance(data, list):
        return False, "Invalid gh run list output.", None
    if not data:
        return True, None, None
    matched_run = None
    for raw_run in data:
        if not isinstance(raw_run, dict):
            return False, "Invalid gh run list entry.", None
        if matched_run is None:
            raw_sha = raw_run.get("headSha")
            if isinstance(raw_sha, str) and raw_sha.strip().lower() == target_sha:
                matched_run = raw_run
    if matched_run is None:
        return True, None, None
    run = dict(matched_run)
    run_id = run.get("databaseId")
    if run_id is None:
        run_id = run.get("id")
    if run_id is None or isinstance(run_id, bool) or not str(run_id).strip():
        return False, "gh run list returned a run without an identifier.", None
    run["id"] = str(run_id).strip()
    return True, None, run


def _get_jobs_for_run(run_id: Any, repo: Optional[str] = None) -> Tuple[bool, Optional[str], List[Dict[str, Any]]]:
    """Get all jobs in a run.

    Shells: gh run view <run_id> --json jobs
    Returns (ok, error, jobs) with each job's identifier normalized into `id`.
    """
    ok, out, err = _run(_gh_cmd("run", "view", str(run_id), "--json", "jobs") + (["--repo", repo] if repo else []))
    if not ok:
        return False, _first_err_line(err, "gh run view failed"), []
    if not out.strip():
        return True, None, []
    try:
        data = json.loads(out)
    except (ValueError, TypeError):
        return False, "Could not parse gh run view output.", []
    raw_jobs = data.get("jobs", []) if isinstance(data, dict) else data if isinstance(data, list) else None
    if not isinstance(raw_jobs, list):
        return False, "Invalid gh run view jobs payload.", []
    jobs: List[Dict[str, Any]] = []
    for raw_job in raw_jobs:
        if not isinstance(raw_job, dict):
            continue
        job = dict(raw_job)
        job_id = job.get("databaseId")
        if job_id is None:
            job_id = job.get("id")
        if job_id is not None and not isinstance(job_id, bool):
            if isinstance(job_id, str) and job_id.strip().isdigit():
                job_id = int(job_id.strip())
            job["id"] = job_id
        jobs.append(job)
    return True, None, jobs


def _get_job_log_excerpt(job_id: int, repo_slug: Optional[str] = None) -> Optional[str]:
    """Fetch the full log for a job and extract ~100-line tail excerpt.

    Shells: gh api repos/{owner}/{repo}/actions/jobs/{job_id}/logs
    (Note: gh api auto-fills {owner}/{repo} when run inside a repo.)
    Extracts the last _LOG_EXCERPT_LINES lines as a tail, decompresses if gzipped.

    Returns the tail excerpt (plain text, utf-8 with errors='replace'), or None if fetch fails.
    """
    if repo_slug:
        owner, repo = repo_slug.split("/", 1)
    else:
        ok, repo_info, _err = _run(["git", "remote", "get-url", "origin"])
        slug = wave_prs._parse_github_repo_slug(repo_info) if ok else ""
        if not slug:
            return None
        owner, repo = slug.split("/", 1)

    # Fetch log via gh api
    api_path = f"repos/{owner}/{repo}/actions/jobs/{job_id}/logs"
    ok, out, _err = _run(_gh_cmd("api", api_path))
    if not ok or not out.strip():
        return None

    # Split into lines and take the tail
    lines = out.splitlines()
    tail_lines = lines[-_LOG_EXCERPT_LINES:] if lines else []
    return "\n".join(tail_lines) if tail_lines else None


def _get_failure_details(pr_number: int, repo: Optional[str] = None) -> Tuple[bool, Optional[str], Optional[Dict[str, Any]], List[Dict[str, Any]]]:
    """Collect failure details for a PR.

    Returns: (available, error, latest_run, jobs)
      - available: bool — gh is working and authenticated
      - error: str | None — human reason if available is False
      - latest_run: run object or None
      - jobs: list of job objects with log_excerpt fields
    """
    # Get the branch and current head SHA for the PR
    branch, head_sha = _get_pr_head(pr_number, repo=repo)
    if not branch or not head_sha:
        return False, f"Could not find head commit for PR #{pr_number}", None, []

    # Get the latest run matching the PR's head commit SHA
    run_ok, run_err, run = _get_latest_run(branch, repo=repo, head_sha=head_sha)
    if not run_ok:
        return False, run_err or "gh run list failed", None, []
    if not run:
        return True, None, None, []

    # Get all jobs in the run
    jobs_ok, jobs_err, jobs = _get_jobs_for_run(run["id"], repo=repo)
    if not jobs_ok:
        return False, jobs_err or "gh run view failed", None, []

    # For each job, fetch log excerpt if it failed
    for job in jobs:
        job_id = job.get("id")
        if job_id is None:
            job_id = job.get("databaseId")
        if job_id is not None and not isinstance(job_id, bool) and (job.get("conclusion") or "").lower() == "failure":
            excerpt = _get_job_log_excerpt(job_id, repo_slug=repo)
            job["log_excerpt"] = excerpt
        else:
            job["log_excerpt"] = None

    return True, None, run, jobs


def get_wave_failure(pr_number: int, force: bool = False, repo: Optional[str] = None) -> Dict[str, Any]:
    """Get consolidated failure drill-down data for a PR.

    Shape:
        {
          "available": bool,
          "error": str | None,
          "pr_number": int,
          "branch": str,
          "latest_run": {...} | null,
          "jobs": [{id, name, status, conclusion, url, log_excerpt}, ...]
        }

    Cached for _CACHE_TTL_SECONDS so rapid polls don't re-run gh. Never raises.
    """
    if repo is not None and not config.is_valid_repo_slug(repo):
        return {"available": False, "error": "Invalid repo parameter (expected owner/repo).", "repo": repo, "pr_number": pr_number, "branch": "", "latest_run": None, "jobs": []}
    now = time.time()
    cache_key = (str(config.AESOP_ROOT), (repo or "").lower(), pr_number, _gh_bin())
    with _cache_lock:
        for k in [k for k, (exp, _) in list(_cache.items()) if now >= exp]:
            _cache.pop(k, None)
        cached = None if force else _cache.get(cache_key)
    if cached is not None and now < cached[0]:
        return cached[1]

    try:
        available, error, run, jobs = _get_failure_details(pr_number, repo=repo)

        # Get branch name for the response
        branch = ""
        if run:
            # Try to infer branch from run or PR
            branch_name = _get_branch_for_pr(pr_number, repo=repo)
            branch = branch_name or ""

        payload = {
            "available": available,
            "error": error,
            "repo": repo,
            "pr_number": pr_number,
            "branch": branch,
            "latest_run": run,
            "jobs": jobs,
        }
    except Exception as e:
        print(f"[wave_failure] Uncaught error: {e}", file=sys.stderr)
        payload = {
            "available": False,
            "error": f"Internal error: {e}",
            "repo": repo,
            "pr_number": pr_number,
            "branch": "",
            "latest_run": None,
            "jobs": [],
        }

    finished = time.time()
    with _cache_lock:
        for k in [k for k, (exp, _) in list(_cache.items()) if finished >= exp]:
            _cache.pop(k, None)
        while len(_cache) >= _CACHE_MAX_ENTRIES and cache_key not in _cache:
            _cache.pop(min(_cache, key=lambda k: _cache[k][0]), None)
        _cache[cache_key] = (finished + _CACHE_TTL_SECONDS, payload)
    return payload
