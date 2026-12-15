#!/usr/bin/env python3
"""PR sweep: session-independent nudger for armed-but-stuck PRs.
INDEX: Session-independent PR sweep (closes STATE.md item 9 residual, PR #871 gap): per open non-draft PR, arms missing GitHub native auto-merge only on a CURRENT head with an APPROVED ACR verdict in the review ledger (`gh pr merge <N> --auto --squash --match-head-commit <head>`, never an admin-override merge), disarms an armed PR whose current head has no verdict, never arms a `hold`-labelled PR, reports BEHIND branches capped at 2/run oldest-first (skips PRs touched in the last 20 min; never server-updated, lanes merge main locally), and signals stuck-red (required check failing, head older than 30 min) or DIRTY PRs as `pr.red`/`pr.dirty` events to the conductor signal-hub queue, deduped per (pr, head, type); retriggers CI (`gh workflow run ci.yml`) for armed PRs whose head has zero check runs 20+ min after push, and disarms + labels `needs-ci-trigger` if still zero 24 h later; `--dry-run` prints the plan only, `--json` adds a machine summary; exit 2 if `gh auth` is missing; never rebases, pushes code, or merges.

Gap this closes: a PR that goes RED (or falls BEHIND, or loses its auto-merge
arming) after auto-merge is armed previously had no session-independent actor --
only a live orchestrator session's Monitor tool noticed. This tool is the
actor: it is meant to be invoked on a schedule (daemons/run-watchdog.sh, see
daemons/CLAUDE.md) rather than from an interactive session, exactly like
tools/merge_queue.py is the scheduled actor for merging.

What it does, per open non-draft PR of the target repo:
  (a) review-verdict gate (arm-only-reviewed). Each open non-draft PR is first
      read fresh (`gh pr view`: head, auto-merge, labels). Its CURRENT head must
      have a recorded APPROVED ACR verdict in the review ledger
      (<aesop root>/.aesop-review/ledger.jsonl, or $AESOP_REVIEW_LEDGER): the latest
      `review_run` row for that repo, PR number and head sha decides.
      - autoMergeRequest is null AND approved AND no `hold` label -> arm native
        auto-merge, pinned: `gh pr merge <N> --auto --squash --match-head-commit <head>`.
      - autoMergeRequest is null and not approved -> `HOLD #N (no review verdict for
        head <sha12>)`, never armed. A `hold` label -> `HOLD #N (label hold: never
        armed)`. A failed state read -> `HOLD #N (gh read failed: ...)`.
      - auto-merge armed and the current head is NOT approved -> disarm:
        `gh pr merge <N> --disable-auto`, logged `DISARM #N (armed on a head with no
        review verdict)`. An unreadable or missing ledger counts as no verdict.
      - A held-matt label in the listing or fresh state holds the PR and disarms
        any current auto-merge request, even on an approved head.
      Arms use the literal PR number and never an admin-override merge.
      A stacked base (not the default branch) is refused on the list AND on the
      fresh read, so a PR armed in the list cannot be armed as a stack after its
      auto-merge is disabled. Immediately before each real arm the PR (state, head,
      draft, labels, base, auto-merge) and the ledger verdict for that head are
      re-read; any change or read failure is a logged HOLD, and the arm is pinned
      to the re-read head. A missing or unreadable ledger arms nothing, still
      disarms armed PRs with no verdict, and logs one line naming the ledger path
      and AESOP_REVIEW_LEDGER.
  (b) mergeStateStatus == BEHIND -> REPORTED, never server-updated. A server-side
      branch update creates a merge head no box ran the gates on, so no receipt
      can exist for it; the lane merges origin/main locally instead. At most 2
      reported per run, oldest PR (by createdAt) first, skipping any PR whose
      `updatedAt` is under 20 minutes old.
  (c) a REQUIRED check (gh's own `--required` filter, i.e. whatever branch
      protection marks required) is failing on the current head AND that
      check's own startedAt/completedAt timestamp is older than 30 minutes
      (the closest cheap proxy this tool has for "how long has the head been
      red", without an extra per-PR commit-timestamp API call) -> append ONE
      `pr.red` event to the signal-hub queue, deduped on (pr, head).
  (d) mergeStateStatus == DIRTY -> append ONE `pr.dirty` event the same way,
      deduped on (pr, head).
  (e) ZERO-CHECK (verified class, PR #932/#934 2026-10-14): auto-merge is armed
      but the head has NO check rollup entries (`statusCheckRollup` empty) and
      the head commit is >= 20 minutes old. First sighting -> `gh workflow run
      ci.yml --ref <head-branch>` (ci.yml has workflow_dispatch) plus a
      marker comment carrying `sha=<head>`. Still zero check runs 24 h after
      that marker -> `gh pr merge <N> --disable-auto` (disarm, never merge)
      and label the PR `needs-ci-trigger` so it cannot merge silently. Both
      steps are idempotent on the marker comments, so a repeat sweep never
      re-dispatches or re-disarms the same head.

Never rebases, never pushes code, never merges -- purely observe + arm + nudge
+ signal + (e) retrigger/disarm. A human or a dispatched fix lane (never the
orchestrator's own main thread, per the merge-train dispatch rule) consumes
the signal-hub queue.

Fail closed: every gh read that decides an action runs BEFORE any write; a
failed read exits 3 having acted on nothing. A failed write is isolated to its
PR: it is logged with the PR number and reason, counted, and the sweep moves on
to the next PR; the sweep exits 1 at the END if any PR action failed. Every real action is appended to the sweep log
(`<conductor_root>/state/pr-sweep.log`, override --log-path or
AESOP_PR_SWEEP_LOG) with the PR number, reason, and outcome. --dry-run prints
the plan and touches neither GitHub nor the log.

The signal-hub queue path defaults to
`<conductor_root>/state/signal-hub-queue.jsonl` (tools/common.py::
get_conductor_root(), the same CONDUCTOR_ROOT resolution daemons/run-watchdog.sh
uses -- no hardcoded personal path); override with --queue-path or the
AESOP_SIGNAL_QUEUE env var.

Usage:
    python tools/pr_sweep.py [--dry-run] [--json] [--repo OWNER/NAME]
                              [--queue-path FILE] [--behind-cap N] [--log-path FILE]

Exit codes: 0 = swept (incl. no-op), 1 = one or more PR actions failed (all PRs
still attempted; failures listed on stderr), 2 = gh auth missing, PR listing failed,
or the listing hit the PR_LIST_LIMIT cap (partial sweep refused), 3 = a read that
decides an action failed (required-checks or zero-check state; nothing was acted on).
"""
import argparse
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

_TOOLS_DIR = Path(__file__).resolve().parent
# Sanctioned sibling-import guard (same unconditional top-level form as
# auto_merge.py / merge_queue.py); tools/sibling_import_check.py recognizes
# only this form, not a conditional "if ... not in sys.path" variant.
sys.path.insert(0, str(_TOOLS_DIR))

from common import ConductorRootUnresolved, get_conductor_root  # noqa: E402
from record_acr_verdict import evaluate_review_run_verdict  # noqa: E402

DEFAULT_BEHIND_CAP = 2


def _flush_receipts_if_possible():
    """Try to flush spooled receipts. This is best-effort; errors are logged but
    do not block the sweep."""
    try:
        import receipt_flush as rf  # noqa: F401, E402
        # Flush for the repo this sweep runs from. The old hardcoded ~/aesop was a
        # stale non-git copy on the dev box, so the spool (which lives in the
        # pushing repo's git common dir) was never found and nothing was posted.
        aesop_root = Path(__file__).resolve().parent.parent
        if (aesop_root / "tools" / "receipt_flush.py").exists():
            rf.main(["--repo", str(aesop_root)])
    except Exception:
        # Flush errors are best-effort; do not block the sweep
        pass
BEHIND_THROTTLE_MIN = 20
RED_MIN_AGE_MIN = 30
GH_TIMEOUT = 60
# Zero-check retrigger (plan step e).
ZERO_CHECK_MIN_AGE_MIN = 20
ZERO_CHECK_DISARM_AFTER_MIN = 24 * 60
ZERO_CHECK_LABEL = "needs-ci-trigger"
CI_WORKFLOW_FILE = "ci.yml"  # has workflow_dispatch (ci.yml `on:`)
RETRY_MARK = "<!-- pr-sweep:zero-check-retry sha=%s -->"
DISARM_MARK = "<!-- pr-sweep:zero-check-disarm sha=%s -->"
REBASE_MARK = "<!-- pr-sweep:needs-rebase sha=%s -->"
LABEL_NEEDS_REBASE = "needs-rebase"
# Review-verdict gate. The verdict source is the ACR outcome ledger that
# `aesop-code-review pr-check` appends to (<repo>/.aesop-review/ledger.jsonl). It is the
# only verdict record in this repo, and auto_merge.py decides mergeability from CI and
# head state alone, so no second source is invented here.
REVIEW_LEDGER_REL = Path(".aesop-review") / "ledger.jsonl"
REVIEW_LEDGER_ENV = "AESOP_REVIEW_LEDGER"
APPROVING_VERDICT = "APPROVED"
HOLD_LABEL = "hold"
PR_STATE_FIELDS = "state,isDraft,headRefOid,autoMergeRequest,labels,baseRefName"


class GhError(Exception):
    """A gh call failed in a way the caller must not silently swallow."""


def gh(*args):
    """Run one `gh` call. Module global so tests can monkeypatch it directly
    (same pattern as merge_train.gh / merge_queue's imported gh).

    Tries to parse stdout as JSON regardless of exit code first: `gh pr
    checks --json` uses non-zero exit codes (1 = some failed, 8 = some
    pending) as STATUS, not failure, so gating on returncode alone would
    misreport a successful, well-formed query as an error. Only when stdout
    is not valid JSON and the process also exited non-zero is this reported
    as an error.
    """
    cmd = ["gh"] + list(args)
    try:
        # stdin=DEVNULL: the watchdog runs this hidden (CREATE_NO_WINDOW), where
        # the inherited STD_INPUT_HANDLE is invalid and subprocess.run() raises
        # OSError [WinError 6] before gh starts. gh never reads stdin here.
        result = subprocess.run(
            cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=GH_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        return {"error": "gh call timed out: %s" % " ".join(args), "rc": -1}
    except FileNotFoundError:
        return {"error": "gh executable not found", "rc": -1}
    out = (result.stdout or "").strip()
    if out:
        try:
            return json.loads(out)
        except (json.JSONDecodeError, ValueError):
            pass
    if result.returncode != 0:
        return {"error": (result.stderr or out or "").strip(), "rc": result.returncode}
    return out


def gh_auth_ok():
    result = gh("auth", "status")
    return not (isinstance(result, dict) and "error" in result)


def resolve_repo(repo_override):
    if repo_override:
        return repo_override
    result = gh("repo", "view", "--json", "nameWithOwner")
    if isinstance(result, dict) and "nameWithOwner" in result:
        return result["nameWithOwner"]
    return None


def default_queue_path():
    env = os.environ.get("AESOP_SIGNAL_QUEUE")
    if env:
        return Path(env)
    return get_conductor_root() / "state" / "signal-hub-queue.jsonl"


PR_LIST_FIELDS = (
    "number,title,isDraft,autoMergeRequest,mergeStateStatus,updatedAt,"
    "createdAt,headRefOid,headRefName,baseRefName,url,mergeable,labels"
)


# `gh pr list` returns at most --limit rows with no pagination, so the cap is
# set well above any real open-PR count. A listing that reaches the cap is
# refused (exit 2) rather than swept partially: the oldest PRs past the cap
# would otherwise be silently never armed or nudged.
PR_LIST_LIMIT = 1000
# gh's answer when a branch has no required checks configured. It is an
# empty set, not a read failure.
NO_REQUIRED_CHECKS_MARK = "no required checks"
NO_CHECKS_MARK = "no checks reported"
HELD_MATT_LABELS = frozenset({"held-matt", "held_matt"})
_REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_OWNER_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
_MANIFEST_STATUSES = frozenset({"ACTIVE", "ARCHIVED", "REMOVED", "RETIRED", "HELD_MATT"})


class ManifestError(Exception):
    """Raised when --repos-manifest is missing, unreadable, malformed, or contradictory."""


def _norm_repo_key(repo):
    return repo.strip().lower() if isinstance(repo, str) else ""


def _valid_repo_slug(slug):
    if not isinstance(slug, str) or slug != slug.strip() or not _REPO_SLUG_RE.fullmatch(slug):
        return False
    return all(part not in (".", "..") for part in slug.split("/", 1))


def _unique_json_pairs(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ManifestError("duplicate JSON object key")
    return obj


def _parse_pos_int(val, field):
    if not isinstance(val, int) or isinstance(val, bool) or val < 1:
        raise ManifestError("invalid %s: %r" % (field, val))
    return val


def _bool_group(entry, *keys):
    vals = set()
    for key in keys:
        if key in entry:
            val = entry[key]
            if not isinstance(val, bool):
                raise ManifestError("%s must be a boolean, got %r" % (key, val))
            vals.add(val)
    if len(vals) > 1:
        raise ManifestError("conflicting boolean fields %r" % (keys,))
    return next(iter(vals), None)


def load_repos_manifest(path):
    """Load and strictly validate a --repos-manifest JSON file (fail closed)."""
    if not isinstance(path, (str, os.PathLike)) or not str(path).strip():
        raise ManifestError("empty manifest path")
    p = Path(path)
    if not p.is_file():
        raise ManifestError("manifest file not found or not a regular file: %s" % p)
    try:
        raw = p.read_bytes().decode("utf-8-sig")
        doc = json.loads(raw, object_pairs_hook=_unique_json_pairs,
                         parse_constant=lambda tok: (_ for _ in ()).throw(
                             ManifestError("non-finite JSON constant: %s" % tok)))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        if isinstance(exc, ManifestError):
            raise
        raise ManifestError("invalid JSON in %s: %s" % (p, exc)) from exc
    default_owner = None
    if isinstance(doc, dict):
        if "default_owner" in doc and doc["default_owner"] is not None:
            owner_v = doc["default_owner"]
            if not isinstance(owner_v, str) or not _OWNER_RE.fullmatch(owner_v) or owner_v in (".", ".."):
                raise ManifestError("invalid default_owner: %r" % (owner_v,))
            default_owner = owner_v
        rows = doc.get("repos")
        if not isinstance(rows, list):
            raise ManifestError("manifest object must contain a 'repos' list")
    elif isinstance(doc, list):
        rows = doc
    else:
        raise ManifestError("manifest root must be a list or an object with 'repos'")
    if not rows:
        raise ManifestError("manifest must contain at least one repository")
    active, excluded, held_repos, seen = [], [], [], set()
    for idx, entry in enumerate(rows):
        if not isinstance(entry, dict):
            raise ManifestError("manifest entry %d is not an object" % idx)
        raw_repo, raw_owner, raw_name = entry.get("repo"), entry.get("owner"), entry.get("name")
        if raw_owner is not None and (not isinstance(raw_owner, str) or not _OWNER_RE.fullmatch(raw_owner) or raw_owner in (".", "..")):
            raise ManifestError("manifest entry %d invalid owner: %r" % (idx, raw_owner))
        if raw_name is not None and (not isinstance(raw_name, str) or not raw_name.strip() or raw_name != raw_name.strip()):
            raise ManifestError("manifest entry %d invalid name: %r" % (idx, raw_name))
        owner = raw_owner if raw_owner is not None else default_owner
        name_slug = (raw_name if "/" in raw_name else ("%s/%s" % (owner, raw_name) if owner else None)) if raw_name else None
        slug = raw_repo if raw_repo is not None else name_slug
        if not _valid_repo_slug(slug):
            raise ManifestError("manifest entry %d missing or invalid repo slug: %r" % (idx, slug))
        s_owner, s_name = slug.split("/", 1)
        if (name_slug and name_slug.lower() != slug.lower()) or (raw_name and "/" not in raw_name and raw_name.lower() != s_name.lower()):
            raise ManifestError("manifest entry %d conflicting repo/name: %r vs %r" % (idx, slug, raw_name))
        if raw_owner is not None and raw_owner.lower() != s_owner.lower():
            raise ManifestError("manifest entry %d conflicting owner: %r vs %r" % (idx, slug, raw_owner))
        key = slug.lower()
        if key in seen:
            raise ManifestError("duplicate repo in manifest: %s" % slug)
        seen.add(key)
        arch_b = _bool_group(entry, "archived", "isArchived")
        rem_b = _bool_group(entry, "removed", "retired")
        held_b = _bool_group(entry, "held_matt")
        statuses = set()
        for sf in ("status", "lifecycle_state", "state"):
            sv = entry.get(sf)
            if sv is not None:
                if not isinstance(sv, str) or sv.strip().upper() not in _MANIFEST_STATUSES:
                    raise ManifestError("manifest entry %s invalid %s: %r" % (slug, sf, sv))
                statuses.add(sv.strip().upper())
        if len(statuses) > 1:
            raise ManifestError("manifest entry %s conflicting statuses: %r" % (slug, sorted(statuses)))
        st_norm = "REMOVED" if statuses == {"RETIRED"} else next(iter(statuses), None)
        modes = {m for m, flag in ((st_norm, bool(st_norm)), ("ARCHIVED", arch_b is True),
                                   ("REMOVED", rem_b is True), ("HELD_MATT", held_b is True)) if flag}
        if len(modes) > 1 or (arch_b is False and st_norm == "ARCHIVED") or (rem_b is False and st_norm == "REMOVED") or (held_b is False and st_norm == "HELD_MATT"):
            raise ManifestError("manifest entry %s has contradictory lifecycle state" % slug)
        mode = next(iter(modes), "ACTIVE")
        held_prs = set()
        for fld in ("held_matt_prs", "held_prs"):
            if fld in entry:
                if not isinstance(entry[fld], list):
                    raise ManifestError("manifest entry %s %s must be a list" % (slug, fld))
                for n in entry[fld]:
                    held_prs.add(_parse_pos_int(n, fld))
        if "prs" in entry:
            if not isinstance(entry["prs"], list):
                raise ManifestError("manifest entry %s prs must be a list" % slug)
            for row in entry["prs"]:
                if not isinstance(row, dict):
                    raise ManifestError("manifest entry %s prs item is not an object" % slug)
                ids = [_parse_pos_int(row[k], k) for k in ("pr", "number") if row.get(k) is not None]
                if not ids or len(set(ids)) > 1:
                    raise ManifestError("manifest entry %s prs item missing or conflicting pr/number" % slug)
                p_held = _bool_group(row, "held_matt")
                p_sts = set()
                for sf in ("status", "lifecycle_state", "state"):
                    if row.get(sf) is not None:
                        if not isinstance(row[sf], str) or row[sf].strip().upper() not in _MANIFEST_STATUSES:
                            raise ManifestError("manifest entry %s pr #%d invalid %s" % (slug, ids[0], sf))
                        p_sts.add(row[sf].strip().upper())
                if len(p_sts) > 1 or (p_held is True and p_sts - {"HELD_MATT"}) or (p_held is False and "HELD_MATT" in p_sts):
                    raise ManifestError("manifest entry %s pr #%d conflicting hold state" % (slug, ids[0]))
                if p_held is True or "HELD_MATT" in p_sts:
                    held_prs.add(ids[0])
        if mode in ("ARCHIVED", "REMOVED"):
            excluded.append({"repo": slug, "reason": mode.lower()})
        elif mode == "HELD_MATT":
            held_repos.append(slug)
        else:
            active.append({"repo": slug, "held_matt_prs": frozenset(held_prs)})
    return active, excluded, held_repos


def list_open_prs(repo=None):
    args = ["pr", "list", "--state", "open", "--limit", str(PR_LIST_LIMIT),
            "--json", PR_LIST_FIELDS]
    if repo:
        args += ["--repo", repo]
    result = gh(*args)
    if isinstance(result, dict) and "error" in result:
        raise GhError(result["error"])
    if not isinstance(result, list) or not all(
            isinstance(r, dict) and isinstance(r.get("number"), int) and not isinstance(r.get("number"), bool)
            for r in result):
        raise GhError("pr list returned unexpected output: %r" % (result,))
    if len(result) >= PR_LIST_LIMIT:
        raise GhError("PR listing reached the %d-row cap; refusing a partial sweep"
                      % PR_LIST_LIMIT)
    for row in result:
        labels = row.get("labels")
        if not isinstance(labels, list) or not all(
                isinstance(label, dict) and isinstance(label.get("name"), str)
                for label in labels):
            raise GhError("pr list #%s has malformed labels" % row["number"])
        merge_state = row.get("mergeStateStatus")
        if not isinstance(merge_state, str) or not merge_state.strip():
            raise GhError("pr list #%s has missing or malformed mergeStateStatus" % row["number"])
        if "autoMergeRequest" not in row or not isinstance(row["autoMergeRequest"], (dict, type(None))):
            raise GhError("pr list #%s has missing or malformed autoMergeRequest" % row["number"])
    return result


def default_branch(repo=None, *, reject_archived=False):
    """The repo's default branch name, the only base a lane PR may be armed
    against. Any read failure raises GhError: an unknown default must never
    let a stacked PR through, so the caller stops before any write."""
    fields = "defaultBranchRef,isArchived" if reject_archived else "defaultBranchRef"
    args = ["repo", "view", "--json", fields]
    if repo:
        args.insert(2, repo)
    result = gh(*args)
    if isinstance(result, dict) and "error" in result:
        raise GhError("repo view failed: %s" % result["error"])
    if not isinstance(result, dict):
        raise GhError("repo view returned non-object: %r" % (result,))
    if reject_archived:
        is_arch = result.get("isArchived")
        if not isinstance(is_arch, bool):
            raise GhError("repo view returned missing or non-boolean isArchived: %r" % (is_arch,))
        if is_arch:
            raise GhError("repo %s is archived on GitHub" % (repo or "(current)"))
    ref = result.get("defaultBranchRef")
    name = ref.get("name") if isinstance(ref, dict) else None
    if not name:
        raise GhError("repo view returned no defaultBranchRef.name: %r" % (result,))
    return name


def classify_required_checks(pr_number, repo=None):
    """Return (checks_list, status) where status is 'ok', 'exempt' (verified no
    required checks), or 'no_checks' (branch has zero checks reported). Any
    systemic gh error (timeout, auth, 5xx, unexpected output) raises GhError."""
    args = ["pr", "checks", str(pr_number), "--required", "--json",
            "name,bucket,completedAt,startedAt"]
    if repo:
        args += ["--repo", repo]
    result = gh(*args)
    if isinstance(result, list):
        return result, ("ok" if result else "exempt")
    if isinstance(result, dict) and "error" in result:
        low = str(result["error"]).lower()
        if NO_REQUIRED_CHECKS_MARK in low:
            return [], "exempt"
        if NO_CHECKS_MARK in low:
            return [], "no_checks"
        raise GhError("pr checks #%s failed: %s" % (pr_number, result["error"]))
    if isinstance(result, str):
        low = result.lower()
        if NO_REQUIRED_CHECKS_MARK in low:
            return [], "exempt"
        if NO_CHECKS_MARK in low:
            return [], "no_checks"
    raise GhError("pr checks #%s returned unexpected output: %r" % (pr_number, result))


def get_required_checks(pr_number, repo=None):
    """Return the REQUIRED checks for pr_number (verified exemption yields [])."""
    checks, status = classify_required_checks(pr_number, repo=repo)
    if status == "no_checks":
        raise GhError("pr checks #%s failed: no checks reported" % pr_number)
    return checks


_GIT_SCRUB_ENV_VARS = ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE")


class ReviewLedgerLookupError(Exception):
    """Raised when resolving checkout/worktree review ledger paths fails."""


def _scrubbed_git_env():
    return {k: v for k, v in os.environ.items() if k not in _GIT_SCRUB_ENV_VARS}


def default_review_ledger_path(checkout_root=None):
    """The ACR outcome ledger: $AESOP_REVIEW_LEDGER, else this checkout's
    .aesop-review/ledger.jsonl, else (for a linked worktree) the primary
    checkout's .aesop-review/ledger.jsonl via git-common-dir. The file is
    untracked, so a checkout without it holds every PR (fail closed)."""
    env = os.environ.get(REVIEW_LEDGER_ENV)
    if env:
        return Path(env)
    root = (Path(checkout_root).resolve()
            if checkout_root is not None
            else Path(__file__).resolve().parent.parent)
    local = root / REVIEW_LEDGER_REL
    try:
        local_exists = local.exists()
    except OSError:
        return local
    if local_exists:
        return local
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--git-common-dir"],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
            env=_scrubbed_git_env(),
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
                primary_ledger = common_dir.parent / REVIEW_LEDGER_REL
                try:
                    primary_exists = primary_ledger.exists()
                except OSError:
                    return primary_ledger
                if primary_exists:
                    return primary_ledger
    return local


def _lexical_path_key(path):
    return os.path.normcase(os.path.abspath(str(path)))


def default_review_ledger_paths(checkout_root=None, home_dir=None):
    """Ordered ACR outcome ledgers: explicit $AESOP_REVIEW_LEDGER (isolated; no fallback),
    else lexically deduplicated [local checkout ledger, linked-worktree primary checkout
    ledger, ~/.aesop-review/ledger.jsonl]. Candidates are classified before symlink
    resolution so dangling symlinks cannot be deduplicated away. Fails closed by raising
    ReviewLedgerLookupError if the scrubbed git common-dir lookup fails."""
    env = os.environ.get(REVIEW_LEDGER_ENV)
    if env:
        return [Path(env)]
    root = (Path(checkout_root).resolve()
            if checkout_root is not None
            else Path(__file__).resolve().parent.parent)
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--git-common-dir"],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
            env=_scrubbed_git_env(),
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ReviewLedgerLookupError(
            "git common-dir lookup failed for %s: %s" % (root, exc)
        ) from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise ReviewLedgerLookupError(
            "git common-dir lookup exited %d for %s%s"
            % (proc.returncode, root, (": " + detail) if detail else "")
        )
    raw = (proc.stdout or "").strip()
    if not raw:
        raise ReviewLedgerLookupError("git common-dir lookup returned empty output for %s" % root)
    raw_path = Path(raw)
    common_dir = raw_path.resolve() if raw_path.is_absolute() else (root / raw_path).resolve()
    candidates = [root / REVIEW_LEDGER_REL]
    if common_dir.name == ".git" and common_dir.parent != root:
        candidates.append(common_dir.parent / REVIEW_LEDGER_REL)
    home_base = Path(home_dir).resolve() if home_dir is not None else Path.home().resolve()
    candidates.append(home_base / REVIEW_LEDGER_REL)
    paths = []
    seen = set()
    for cand in candidates:
        key = _lexical_path_key(cand)
        if key not in seen:
            seen.add(key)
            paths.append(cand)
    return paths


def _load_review_rows_classified(path):
    """Parse one ACR ledger. Returns (rows, error, is_missing).

    Only a path confirmed absent by os.lstat raising FileNotFoundError after
    read_text raises FileNotFoundError has is_missing=True. Any unreadable existing
    file or symlink race (PermissionError, directory, dangling symlink, lstat
    succeeding or failing non-ENOENT, invalid UTF-8, malformed JSON, non-object JSON)
    returns is_missing=False so callers fail closed.
    """
    if path is None:
        return [], "no review ledger path configured", True
    p = Path(path)
    try:
        text = p.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        try:
            os.lstat(p)
        except FileNotFoundError:
            return [], "review ledger unreadable (%s): %s" % (path, exc), True
        except OSError:
            return [], "review ledger unreadable (%s): %s" % (path, exc), False
        return [], "review ledger unreadable (%s): %s" % (path, exc), False
    except (OSError, UnicodeDecodeError) as exc:
        return [], "review ledger unreadable (%s): %s" % (path, exc), False
    rows = []
    for lineno, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except (ValueError, RecursionError):
            return [], "review ledger line %d is not JSON" % lineno, False
        if not isinstance(row, dict):
            return [], "review ledger line %d is not an object" % lineno, False
        rows.append(row)
    return rows, None, False


def load_review_rows(path):
    """Parse the ACR ledger. Returns (rows, error). A missing, unreadable, non-UTF-8
    or malformed file gives ([], reason): every head then has no verdict, exactly as
    a missing ledger does. A damaged ledger is unreadable as a whole: if ANY line is
    not a JSON object, the good lines before or after it do NOT count (fail closed).
    Decode and parse errors are caught here so no ledger problem aborts planning."""
    rows, err, _is_missing = _load_review_rows_classified(path)
    return rows, err


def _load_review_ledgers_with_paths(review_ledger):
    """Classify every candidate ledger first, deduplicate readable targets by
    resolved path afterward, and return (ledger_row_lists, error, examined_paths)."""
    if callable(review_ledger):
        try:
            review_ledger = review_ledger()
        except ReviewLedgerLookupError as exc:
            return [], str(exc), None
    if review_ledger is None:
        return [], "no review ledger path configured", None
    paths = (list(review_ledger)
             if isinstance(review_ledger, (list, tuple))
             else [review_ledger])
    if not paths:
        return [], "no review ledger path configured", paths
    loaded = []
    missing_errors = []
    for path in paths:
        rows, err, is_missing = _load_review_rows_classified(path)
        if err is None:
            loaded.append((path, rows))
        elif not is_missing:
            return [], err, paths
        else:
            missing_errors.append(err)
    if not loaded:
        return [], missing_errors[0], paths
    loaded_lists = []
    seen_targets = set()
    for path, rows in loaded:
        try:
            key = os.path.normcase(str(Path(path).resolve()))
        except OSError:
            key = _lexical_path_key(path)
        if key not in seen_targets:
            seen_targets.add(key)
            loaded_lists.append(rows)
    return loaded_lists, None, paths


def load_review_ledgers(review_ledger):
    """Load one ledger path, a sequence of paths, or a resolver callable.

    Resolver LookupErrors fail closed. Missing confirmed-absent ledgers do not block
    reading later fallback ledgers unless every ledger is missing (fail closed). Any
    unreadable or corrupt existing ledger fails closed immediately across all ledgers.
    Returns (ledger_row_lists, error).
    """
    loaded_lists, err, _paths = _load_review_ledgers_with_paths(review_ledger)
    return loaded_lists, err


def _latest_verdict_for_head(rows, repo, number, head):
    """Return (found, latest_verdict) for exact 40-hex (repo, number, head) in `rows`."""
    if (
        not isinstance(repo, str) or not repo.strip()
        or isinstance(number, bool) or not isinstance(number, int) or number <= 0
        or not isinstance(head, str) or not re.fullmatch(r"[0-9a-f]{40}", head.strip().lower())
    ):
        return False, None
    target = (repo.strip().lower(), number, head.strip().lower())
    found = False
    verdict = None
    for row in rows:
        key, eff = evaluate_review_run_verdict(row)
        if key == target:
            found = True
            verdict = eff
    return found, verdict


def head_has_approving_verdict(rows, repo, number, head):
    """True only when the LATEST review_run row for this repo, PR number and head sha
    says APPROVED. A missing repo or head never matches; a record for any other head
    is not a verdict for this one."""
    found, verdict = _latest_verdict_for_head(rows, repo, number, head)
    return found and verdict == APPROVING_VERDICT


def head_has_approving_verdict_in_ledgers(ledger_row_lists, repo, number, head):
    """Evaluate all loaded ledgers for exact (repo, number, head). Any ledger whose
    latest matching review_run row is non-approving blocks approval (fail closed on
    ledger disagreement). True only when at least one ledger approves and none
    disagree."""
    any_approved = False
    for rows in ledger_row_lists:
        found, verdict = _latest_verdict_for_head(rows, repo, number, head)
        if found:
            if verdict != APPROVING_VERDICT:
                return False
            any_approved = True
    return any_approved


def read_pr_state(pr_number, repo=None):
    """Fresh per-PR state read: head sha, auto-merge request and labels. Any gh
    error, or a response missing one of those fields, raises GhError. The caller
    then holds that PR, so an unreadable PR is never armed or treated as unlabelled."""
    args = ["pr", "view", str(pr_number), "--json", PR_STATE_FIELDS]
    if repo:
        args += ["--repo", repo]
    result = gh(*args)
    if not isinstance(result, dict):
        raise GhError("pr view #%s returned no JSON: %r" % (pr_number, result))
    if "error" in result:
        raise GhError("pr view #%s failed: %s" % (pr_number, result["error"]))
    head = result.get("headRefOid")
    if not isinstance(head, str) or not head:
        raise GhError("pr view #%s has no headRefOid" % pr_number)
    if "autoMergeRequest" not in result:
        raise GhError("pr view #%s has no autoMergeRequest field" % pr_number)
    if not isinstance(result.get("labels"), list):
        raise GhError("pr view #%s has no labels list" % pr_number)
    base = result.get("baseRefName")
    if not isinstance(base, str) or not base:
        raise GhError("pr view #%s has no baseRefName" % pr_number)
    return result


def has_hold_label(state):
    return any(isinstance(label, dict) and str(label.get("name", "")).lower() == HOLD_LABEL
               for label in state.get("labels") or [])


def has_held_matt_label(state):
    return any(isinstance(label, dict) and str(label.get("name", "")).strip().lower() in HELD_MATT_LABELS
               for label in state.get("labels") or [])


def arm_auto_merge(pr_number, head, repo=None):
    """Arm native squash auto-merge pinned to `head`: GitHub refuses the arm if the
    PR head has moved since the sweep read it."""
    args = ["pr", "merge", str(pr_number), "--auto", "--squash", "--match-head-commit", head]
    if repo:
        args += ["--repo", repo]
    result = gh(*args)
    if isinstance(result, dict) and "error" in result:
        return False, result["error"]
    return True, ""


def _manifest_hold_reason(path, repo, number):
    try:
        active, _, _ = load_repos_manifest(path)
    except ManifestError as exc:
        return "repos manifest invalid: %s" % exc
    for entry in active:
        if entry["repo"].lower() == _norm_repo_key(repo):
            return "HELD_MATT" if number in entry["held_matt_prs"] else None
    return "repo %s not active in manifest" % repo


def recheck_before_arm(pr_number, planned_head, *, repo, trunk, ledger_path,
                       held_matt_prs=None, manifest_path=None):
    """Re-read everything an arm depends on, immediately before that arm (rule b).

    Returns (ok, head, reason). ok is True only when the PR is still OPEN, not a
    draft, unlabelled `hold`, not yet armed, based on `trunk`, still on
    `planned_head`, and the ledger still holds an APPROVED verdict for that head.
    Any change or read failure returns ok=False with the reason, so the caller
    logs a HOLD and arms nothing. The returned head is the re-read head the arm
    is pinned to.
    """
    try:
        state = read_pr_state(pr_number, repo)
    except GhError as exc:
        return False, "", "gh read failed: %s" % exc
    head = state["headRefOid"]
    changes = []
    if pr_number in (held_matt_prs or ()) or has_held_matt_label(state):
        changes.append("HELD_MATT")
    if state.get("state") != "OPEN":
        changes.append("PR is %s" % state.get("state"))
    if state.get("isDraft"):
        changes.append("PR became a draft")
    if head != planned_head:
        changes.append("head moved %s -> %s" % (planned_head[:12], head[:12]))
    if has_hold_label(state):
        changes.append("label %s added" % HOLD_LABEL)
    if state["baseRefName"] != trunk:
        changes.append("base is %r, not %r" % (state["baseRefName"], trunk))
    if state["autoMergeRequest"] is not None:
        changes.append("auto-merge already armed")
    try:
        _checks, check_state = classify_required_checks(pr_number, repo)
    except GhError as exc:
        return False, head, "gh read failed: %s" % exc
    if check_state == "no_checks":
        changes.append("no checks reported")
    ledger_row_lists, ledger_error = load_review_ledgers(ledger_path)
    if ledger_error:
        changes.append("review ledger unreadable: %s" % ledger_error)
    elif not head_has_approving_verdict_in_ledgers(ledger_row_lists, repo, pr_number, head):
        changes.append("no APPROVED verdict for head %s in the ledger" % head[:12])
    if manifest_path is not None:
        try:
            live_trunk = default_branch(repo, reject_archived=True)
            if live_trunk != trunk:
                changes.append("default branch changed to %r" % live_trunk)
            # A hold may have arrived during any of the preceding remote reads.
            reason = _manifest_hold_reason(manifest_path, repo, pr_number)
            if reason and reason not in changes:
                changes.append(reason)
        except GhError as exc:
            changes.append("repo read failed: %s" % exc)
    if changes:
        return False, head, "; ".join(changes)
    return True, head, ""


def make_arm_recheck(repo, trunk, ledger_path, held_matt_prs=None, manifest_path=None):
    """Bind recheck_before_arm to one sweep's repo, trunk and ledger path, in the
    (pr_number, planned_head) shape execute_plan expects."""
    def arm_recheck(pr_number, planned_head):
        return recheck_before_arm(pr_number, planned_head, repo=repo, trunk=trunk,
                                  ledger_path=ledger_path, held_matt_prs=held_matt_prs,
                                  manifest_path=manifest_path)
    return arm_recheck


BEHIND_REFUSAL = ("server-side branch update refused: server-authored merge heads are banned "
                  "(no box ran the gates); merge origin/main locally and push")


def behind_refusal(pr_number):
    """Refuse a BEHIND PR without any GitHub call. Returns (False, reason) so the caller
    records a refusal row; a server-side update is never issued by this tool."""
    return False, "#%s: %s" % (pr_number, BEHIND_REFUSAL)


def read_zero_check_state(pr_number, repo=None):
    """Fail-closed read for the zero-check decision. Any gh error, or a
    response without a statusCheckRollup list, raises GhError: an unreadable
    PR must never be treated as "zero checks" (that would dispatch or disarm
    on a guess).
    """
    args = ["pr", "view", str(pr_number), "--json", "statusCheckRollup,commits,comments"]
    if repo:
        args += ["--repo", repo]
    result = gh(*args)
    if not isinstance(result, dict):
        raise GhError("pr view #%s returned no JSON: %r" % (pr_number, result))
    if "error" in result:
        raise GhError("pr view #%s failed: %s" % (pr_number, result["error"]))
    if not isinstance(result.get("statusCheckRollup"), list):
        raise GhError("pr view #%s has no statusCheckRollup list" % pr_number)
    return result


def head_commit_time(state, head):
    for commit in state.get("commits") or []:
        if commit.get("oid") == head:
            return commit.get("committedDate")
    return None


def is_conflicted(pr):
    return pr.get("mergeStateStatus") == "DIRTY" or pr.get("mergeable") == "CONFLICTING"


def decide_zero_check(pr, state, now):
    """Pure decision for one armed PR. Returns ("retrigger", reason),
    ("disarm", reason), or None (leave the PR alone).
    """
    if state.get("statusCheckRollup"):
        return None
    head = pr.get("headRefOid") or ""
    if not head:
        return None
    age = minutes_since(head_commit_time(state, head), now)
    if age is None or age < ZERO_CHECK_MIN_AGE_MIN:
        return None
    # A conflicted PR gets no CI run because GitHub cannot build the merge
    # commit. Dispatching cannot fix that, and a 24h disarm would hide a
    # merge conflict as a CI problem, so it takes its own path: label
    # needs-rebase once, keep auto-merge armed (a rebase triggers runs).
    if is_conflicted(pr):
        for comment in state.get("comments") or []:
            if REBASE_MARK % head in (comment.get("body") or ""):
                return None
        return ("needs-rebase", "head %s conflicts with the base (merge state %s, mergeable %s); "
                "no CI run is expected until it is rebased"
                % (head[:12], pr.get("mergeStateStatus"), pr.get("mergeable")))
    retry_at = None
    for comment in state.get("comments") or []:
        body = comment.get("body") or ""
        if DISARM_MARK % head in body:
            return None
        if retry_at is None and RETRY_MARK % head in body:
            retry_at = comment.get("createdAt")
    if retry_at is None:
        return ("retrigger", "head %s has zero check runs %dm after push" % (head[:12], int(age)))
    since = minutes_since(retry_at, now)
    if since is None:
        return None
    if since >= ZERO_CHECK_DISARM_AFTER_MIN:
        return ("disarm", "still zero check runs %dm after CI dispatch on head %s"
                % (int(since), head[:12]))
    return None


def post_pr_comment(pr_number, repo, body):
    args = ["pr", "comment", str(pr_number), "--body", body]
    if repo:
        args += ["--repo", repo]
    result = gh(*args)
    if isinstance(result, dict) and "error" in result:
        raise GhError("pr comment #%s failed: %s" % (pr_number, result["error"]))


def gh_write(*args):
    result = gh(*args)
    if isinstance(result, dict) and "error" in result:
        raise GhError("gh %s failed: %s" % (" ".join(args[:2]), result["error"]))
    return result


def default_sweep_log_path():
    env = os.environ.get("AESOP_PR_SWEEP_LOG")
    if env:
        return Path(env)
    return get_conductor_root() / "state" / "pr-sweep.log"


def append_sweep_log(log_path, pr_number, action, reason, outcome):
    if log_path is None:
        return
    log_path.parent.mkdir(parents=True, exist_ok=True)
    entry = {"ts": iso_now(), "pr": pr_number, "action": action,
             "reason": reason, "outcome": outcome}
    with open(log_path, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, sort_keys=False) + "\n")


def iso_now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def minutes_since(iso_ts, now):
    if not iso_ts:
        return None
    try:
        ts = datetime.fromisoformat(str(iso_ts).replace("Z", "+00:00"))
    except ValueError:
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return (now - ts).total_seconds() / 60.0


def read_existing_keys(queue_path, event_type, repo=None):
    """(pr, head) pairs already recorded for (repo, event_type) -- the dedupe key."""
    keys = set()
    if not queue_path.exists():
        return keys
    try:
        text = queue_path.read_text(encoding="utf-8", errors="replace").lstrip("\ufeff")
    except OSError:
        return keys
    target_repo = _norm_repo_key(repo)
    for lineno, raw_line in enumerate(text.splitlines(), 1):
        line = raw_line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        if not isinstance(obj, dict) or obj.get("type") != event_type:
            continue
        row_repo = obj.get("repo")
        if row_repo is not None and not isinstance(row_repo, str):
            print("WARN: ignoring malformed repo field in %s line %d: %r"
                  % (queue_path, lineno, row_repo), file=sys.stderr)
            continue
        if _norm_repo_key(row_repo) == target_repo:
            keys.add((obj.get("pr"), obj.get("head")))
    return keys


def append_signal_event(queue_path, event):
    queue_path.parent.mkdir(parents=True, exist_ok=True)
    with open(queue_path, "a", encoding="utf-8") as f:
        f.write(json.dumps(event, sort_keys=False) + "\n")


def stacked_action(p, base, trunk, open_by_head):
    """The "stacked" action for PR `p` whose base is `base` (not the default branch).
    `open_by_head` maps open head branch names to PR numbers, so the parent is named."""
    num = p["number"]
    parent = open_by_head.get(base)
    if parent is not None:
        reason = ("stacked on #%d; retarget to %s after #%d merges"
                  % (parent, trunk, parent))
    else:
        reason = ("base %r is not the default branch %r; retarget to %s before arming"
                  % (base, trunk, trunk))
    return {"kind": "stacked", "pr": num, "url": p.get("url", ""),
            "parent": parent, "reason": reason}


def _format_review_ledger_label(examined_paths):
    if isinstance(examined_paths, (list, tuple)):
        return (", ".join(" ".join(str(p).split()) for p in examined_paths)
                or "(no path configured)")
    return os.environ.get(REVIEW_LEDGER_ENV) or "(checkout review ledgers)"


def build_plan(open_prs, repo, now, queue_path, behind_cap=DEFAULT_BEHIND_CAP,
               review_ledger=None, *, held_matt_prs=None, trunk=None, fail_closed_reads=False):
    """Pure(ish) planning pass: gh reads only, no mutation. Returns a list of action
    dicts consumed by execute_plan(). `review_ledger` is the ACR ledger path (None
    means no verdict can be found, so nothing is armed).
    """
    actions = []

    # (a) review-verdict gate and arm/disarm. Every open non-draft PR gets the fresh
    # state read (head, auto-merge, base, labels) BEFORE any decision, stacked or
    # not, armed in the list or not: the list can be stale. A stacked PR (base =
    # another PR's branch) is never armed: GitHub would merge it into that parent,
    # which has no protection and no CI, and `gh pr view` would then report MERGED
    # for content that never reached the trunk. A stacked PR found armed at the
    # fresh read with no approving verdict for its head is disarmed like any other.
    trunk = default_branch(repo) if trunk is None else trunk
    open_by_head = {p.get("headRefName"): p["number"] for p in open_prs
                    if p.get("headRefName")}
    ledger_row_lists, verdict_error, examined_paths = _load_review_ledgers_with_paths(review_ledger)
    if verdict_error:
        if fail_closed_reads:
            raise GhError("review ledger unreadable for %s: %s" % (repo, verdict_error))
        if examined_paths is None:
            ledger_text = (os.environ.get(REVIEW_LEDGER_ENV)
                           or ("(no path configured)" if review_ledger is None else "(checkout review ledgers)"))
        else:
            ledger_text = _format_review_ledger_label(examined_paths)
        print("WARN: review ledger missing or unreadable at %s (%s); set %s to a readable "
              "ledger path. No head has a verdict: nothing is armed and armed PRs are "
              "disarmed." % (ledger_text, " ".join(verdict_error.split()),
                             REVIEW_LEDGER_ENV), file=sys.stderr)
    disarm_nums = set()
    held_matt_nums = set(held_matt_prs or ())
    for p in open_prs:
        num = p["number"]
        # Manifest exclusions are hands-off. GitHub labels still require the
        # fresh-state disarm check introduced by the single-repo sweep.
        if num in held_matt_nums:
            actions.append({"kind": "hold", "pr": num, "url": p.get("url", ""),
                            "head": p.get("headRefOid", ""), "reason": "HELD_MATT: manifest"})
            continue
        if has_held_matt_label(p):
            held_matt_nums.add(num)
        try:
            state = read_pr_state(num, repo)
        except GhError as exc:
            if fail_closed_reads:
                raise
            actions.append({"kind": "hold", "pr": num, "url": p.get("url", ""), "head": "",
                            "reason": "gh read failed: %s" % exc})
            continue
        head = state["headRefOid"]
        if num in held_matt_nums or has_held_matt_label(state):
            held_matt_nums.add(num)
            actions.append({"kind": "hold", "pr": num, "url": p.get("url", ""), "head": head,
                            "reason": "HELD_MATT: label held-matt"})
        approved = head_has_approving_verdict_in_ledgers(ledger_row_lists, repo, num, head)
        if state["autoMergeRequest"] is not None:
            if num in held_matt_nums or not approved:
                reason = ("HELD_MATT: label held-matt" if num in held_matt_nums
                          else "armed on a head with no review verdict")
                disarm_nums.add(num)
                actions.append({"kind": "disarm", "pr": num, "url": p.get("url", ""),
                                "head": head, "reason": reason})
            continue
        if num in held_matt_nums:
            continue
        fresh_base = state["baseRefName"]
        if fresh_base != trunk:
            actions.append(stacked_action(p, fresh_base, trunk, open_by_head))
            continue
        if has_hold_label(state):
            actions.append({"kind": "hold", "pr": num, "url": p.get("url", ""), "head": head,
                            "reason": "label %s: never armed" % HOLD_LABEL})
            continue
        if approved:
            actions.append({"kind": "arm", "pr": num, "url": p.get("url", ""), "head": head})
        else:
            actions.append({"kind": "hold", "pr": num, "url": p.get("url", ""), "head": head,
                            "reason": "no review verdict for head %s" % head[:12]})

    # (c) stuck red, (d) DIRTY -- classified before (b) BEHIND so held PRs
    # (including no-checks holds) never consume behind_cap slots.
    red_keys = read_existing_keys(queue_path, "pr.red", repo=repo)
    dirty_keys = read_existing_keys(queue_path, "pr.dirty", repo=repo)
    signal_actions = []
    no_checks_nums = set()
    for p in open_prs:
        num = p["number"]
        if num in held_matt_nums:
            continue
        head = p.get("headRefOid", "") or ""

        if p.get("mergeStateStatus") == "DIRTY" and (num, head) not in dirty_keys:
            signal_actions.append({"kind": "signal", "type": "pr.dirty", "pr": num,
                                   "head": head, "url": p.get("url", ""), "checks": []})

        checks, check_state = classify_required_checks(num, repo)
        if check_state == "no_checks":
            no_checks_nums.add(num)
            handled = False
            for idx, act in enumerate(actions):
                if act.get("pr") != num:
                    continue
                if act["kind"] == "arm":
                    actions[idx] = {"kind": "hold", "pr": num, "url": p.get("url", ""),
                                    "head": head, "reason": "no checks reported"}
                    handled = True
                    break
                if act["kind"] == "hold":
                    if "no checks reported" not in act.get("reason", ""):
                        act["reason"] = act["reason"] + "; no checks reported"
                    handled = True
                    break
                if act["kind"] in ("disarm", "stacked"):
                    handled = True
                    break
            if not handled:
                actions.append({"kind": "hold", "pr": num, "url": p.get("url", ""),
                                "head": head, "reason": "no checks reported"})
            continue
        failing = [c for c in checks if c.get("bucket") == "fail"]
        if not failing:
            continue
        ages = [a for a in (minutes_since(c.get("startedAt") or c.get("completedAt"), now)
                             for c in failing) if a is not None]
        if not ages or min(ages) < RED_MIN_AGE_MIN:
            continue
        if (num, head) in red_keys:
            continue
        signal_actions.append({"kind": "signal", "type": "pr.red", "pr": num, "head": head,
                               "url": p.get("url", ""), "checks": [c.get("name", "") for c in failing]})

    # (b) BEHIND, cap behind_cap, oldest (by createdAt) first, 20-min throttle
    held_nums = no_checks_nums | {a["pr"] for a in actions if a["kind"] == "hold"}
    behind_eligible = []
    for p in open_prs:
        if p["number"] in held_nums or p.get("mergeStateStatus") != "BEHIND":
            continue
        age = minutes_since(p.get("updatedAt"), now)
        if age is not None and age < BEHIND_THROTTLE_MIN:
            continue
        behind_eligible.append(p)
    behind_eligible.sort(key=lambda p: p.get("createdAt") or "")
    for p in behind_eligible[:behind_cap]:
        actions.append({"kind": "behind", "pr": p["number"], "url": p.get("url", "")})
    actions.extend(signal_actions)

    # (e) zero-check armed PRs: reads only here, writes happen in execute_plan.
    # A PR being disarmed by the review gate is not also zero-check handled.
    for p in open_prs:
        if p["number"] in held_matt_nums or p["autoMergeRequest"] is None or p["number"] in disarm_nums:
            continue
        state = read_zero_check_state(p["number"], repo)
        decision = decide_zero_check(p, state, now)
        if decision is None:
            continue
        kind, reason = decision
        actions.append({
            "kind": "zero-" + kind, "pr": p["number"], "url": p.get("url", ""),
            "head": p.get("headRefOid", "") or "", "branch": p.get("headRefName", "") or "",
            "reason": reason,
        })

    return actions


def record_pr_failure(results, lines, log_path, pr_number, kind, reason, err):
    """Per-PR write failure: logged with PR number + reason, counted, and the
    sweep continues with the next PR. main() exits non-zero after the summary."""
    message = "#%s %s failed: %s" % (pr_number, kind, err)
    results["errors"].append(message)
    lines.append("FAILED " + message)
    append_sweep_log(log_path, pr_number, kind, reason, "failed: %s" % err)


def execute_plan(actions, repo, dry_run, queue_path, log_path=None, arm_recheck=None, manifest_path=None):
    """Carry out the plan. `arm_recheck(pr_number, planned_head) -> (ok, head, reason)`
    runs immediately before every real arm and the arm is pinned to the head it
    returns. None (no re-check wired) holds every arm, so the default fails closed.
    A dry run prints the plan only and performs no re-check."""
    lines = []
    results = {"armed": 0, "stacked_refused": 0, "behind_refused": 0, "signaled": 0,
               "retriggered": 0, "disarmed": 0, "held": 0, "errors": []}

    def held(number):
        if dry_run or manifest_path is None:
            return False
        reason = _manifest_hold_reason(manifest_path, repo, number)
        if not reason:
            return False
        lines.append("HOLD #%s (%s)" % (number, reason))
        results["held"] += 1
        return True

    for a in actions:
        if a["kind"] not in ("arm", "hold") and held(a["pr"]):
            continue
        if a["kind"] == "arm":
            if dry_run:
                lines.append("ARM #%s (auto-merge missing) %s" % (a["pr"], a.get("url", "")))
                continue
            if arm_recheck is None:
                ok, head, reason = False, "", "no arm re-check configured"
            else:
                ok, head, reason = arm_recheck(a["pr"], a["head"])
            if not ok:
                lines.append("HOLD #%s (re-check before arm: %s)" % (a["pr"], reason))
                results["held"] += 1
                append_sweep_log(log_path, a["pr"], "hold", "re-check before arm",
                                 "held: %s" % reason)
                continue
            lines.append("ARM #%s (auto-merge missing) %s" % (a["pr"], a.get("url", "")))
            ok, err = arm_auto_merge(a["pr"], head, repo)
            if ok:
                results["armed"] += 1
            else:
                record_pr_failure(results, lines, log_path, a["pr"], "arm",
                                  "auto-merge missing", err)
        elif a["kind"] == "hold":
            # No action taken: the line is the log. Holds are not appended to the sweep
            # log, which records actions only, so a standing hold does not grow it per run.
            lines.append("HOLD #%s (%s)" % (a["pr"], a["reason"]))
            results["held"] += 1
        elif a["kind"] == "disarm":
            reason = a["reason"]
            lines.append("DISARM #%s (%s)" % (a["pr"], reason))
            if not dry_run:
                disarm_args = ["pr", "merge", str(a["pr"]), "--disable-auto"]
                if repo:
                    disarm_args += ["--repo", repo]
                try:
                    gh_write(*disarm_args)
                except GhError as exc:
                    record_pr_failure(results, lines, log_path, a["pr"], "disarm", reason, exc)
                    continue
                results["disarmed"] += 1
                append_sweep_log(log_path, a["pr"], "disarm", reason,
                                 "auto-merge disarmed; head %s" % (a.get("head") or "")[:12])
        elif a["kind"] == "stacked":
            lines.append("STACKED #%s (not armed: %s) %s" % (a["pr"], a["reason"], a.get("url", "")))
            if not dry_run:
                results["stacked_refused"] += 1
                append_sweep_log(log_path, a["pr"], "stacked", a["reason"], "refused: not armed")
        elif a["kind"] == "behind":
            lines.append("BEHIND #%s (refused: lane merges main locally) %s" % (a["pr"], a.get("url", "")))
            if not dry_run:
                _ok, reason = behind_refusal(a["pr"])
                results["behind_refused"] += 1
                append_sweep_log(log_path, a["pr"], "behind", "branch behind base", "refused: " + reason)
        elif a["kind"] == "signal":
            checks_str = ",".join(a.get("checks") or [])
            lines.append("SIGNAL %s #%s head=%s checks=[%s] %s" % (
                a["type"], a["pr"], (a.get("head") or "")[:12], checks_str, a.get("url", "")))
            if not dry_run:
                event = {
                    "ts": iso_now(), "type": a["type"], "repo": repo, "pr": a["pr"],
                    "head": a.get("head", ""), "checks": a.get("checks") or [],
                    "url": a.get("url", ""),
                }
                append_signal_event(queue_path, event)
                results["signaled"] += 1
        elif a["kind"] in ("zero-retrigger", "zero-disarm", "zero-needs-rebase"):
            prefix_word = {"zero-retrigger": "ZERO-RETRIGGER", "zero-disarm": "ZERO-DISARM",
                           "zero-needs-rebase": "NEEDS-REBASE"}[a["kind"]]
            lines.append("%s #%s (%s) %s" % (prefix_word, a["pr"], a["reason"], a.get("url", "")))
            if dry_run:
                continue
            try:
                if a["kind"] == "zero-retrigger":
                    gh_write_args = ["workflow", "run", CI_WORKFLOW_FILE, "--ref", a["branch"]]
                    if repo:
                        gh_write_args += ["--repo", repo]
                    gh_write(*gh_write_args)
                    if held(a["pr"]):
                        continue
                    body = (RETRY_MARK % a["head"]) + "\n" + (
                        "pr-sweep: head `%s` had zero check runs after %d+ min; dispatched "
                        "`%s` on `%s`. If still no check runs 24h from now, auto-merge is "
                        "disarmed and this PR is labelled `%s`." % (
                            a["head"][:12], ZERO_CHECK_MIN_AGE_MIN, CI_WORKFLOW_FILE,
                            a["branch"], ZERO_CHECK_LABEL))
                    post_pr_comment(a["pr"], repo, body)
                    results["retriggered"] += 1
                    outcome = "dispatched %s on %s; marker comment posted" % (
                        CI_WORKFLOW_FILE, a["branch"])
                elif a["kind"] == "zero-needs-rebase":
                    label_args = ["label", "create", LABEL_NEEDS_REBASE, "--force",
                                  "--color", "D93F0B",
                                  "--description", "PR conflicts with main; rebase needed"]
                    if repo:
                        label_args += ["--repo", repo]
                    gh_write(*label_args)
                    if held(a["pr"]):
                        continue
                    edit_args = ["pr", "edit", str(a["pr"]), "--add-label", LABEL_NEEDS_REBASE]
                    if repo:
                        edit_args += ["--repo", repo]
                    gh_write(*edit_args)
                    if held(a["pr"]):
                        continue
                    body = (REBASE_MARK % a["head"]) + "\n" + (
                        "pr-sweep: head `%s` conflicts with the base branch, so GitHub creates no "
                        "CI run for it. Labelled `%s`; rebase onto main to resolve the conflict. "
                        "Auto-merge stays armed and will proceed once the rebase produces runs."
                        % (a["head"][:12], LABEL_NEEDS_REBASE))
                    post_pr_comment(a["pr"], repo, body)
                    results["rebase_flagged"] = results.get("rebase_flagged", 0) + 1
                    outcome = "labelled %s; conflict comment posted; auto-merge left armed" % (
                        LABEL_NEEDS_REBASE)
                else:
                    disarm_args = ["pr", "merge", str(a["pr"]), "--disable-auto"]
                    if repo:
                        disarm_args += ["--repo", repo]
                    gh_write(*disarm_args)
                    if held(a["pr"]):
                        continue
                    label_args = ["label", "create", ZERO_CHECK_LABEL, "--force",
                                  "--color", "FBCA04",
                                  "--description", "PR has zero CI runs; auto-merge disarmed"]
                    if repo:
                        label_args += ["--repo", repo]
                    gh_write(*label_args)
                    if held(a["pr"]):
                        continue
                    edit_args = ["pr", "edit", str(a["pr"]), "--add-label", ZERO_CHECK_LABEL]
                    if repo:
                        edit_args += ["--repo", repo]
                    gh_write(*edit_args)
                    if held(a["pr"]):
                        continue
                    body = (DISARM_MARK % a["head"]) + "\n" + (
                        "pr-sweep: no check runs for head `%s` 24h after CI dispatch; "
                        "auto-merge disarmed and labelled `%s`. Re-arm with "
                        "`gh pr merge <N> --auto --squash` once CI runs are visible." % (
                            a["head"][:12], ZERO_CHECK_LABEL))
                    post_pr_comment(a["pr"], repo, body)
                    results["disarmed"] += 1
                    outcome = "auto-merge disarmed; labelled %s" % ZERO_CHECK_LABEL
            except GhError as exc:
                record_pr_failure(results, lines, log_path, a["pr"], a["kind"],
                                  a["reason"], exc)
                continue
            append_sweep_log(log_path, a["pr"], a["kind"], a["reason"], outcome)
    return lines, results


def _run_multi_repo_manifest(args, parsed_manifest, queue_path, log_path, now, ledger_resolver):
    active_entries, excluded_repos, held_repos = parsed_manifest
    # Phase 1: all reads and planning across every active repo before any write.
    planned = []
    for entry in active_entries:
        repo = entry["repo"]
        try:
            trunk = default_branch(repo, reject_archived=True)
        except GhError as exc:
            print("ERROR: read failed, acted on nothing: %s" % exc, file=sys.stderr)
            return 3
        try:
            prs = list_open_prs(repo)
        except GhError as exc:
            print("ERROR: failed to list PRs for %s: %s" % (repo, exc), file=sys.stderr)
            return 2
        draft_count = sum(1 for p in prs if p.get("isDraft"))
        open_prs = [p for p in prs if not p.get("isDraft")]
        try:
            actions = build_plan(open_prs, repo, now, queue_path, behind_cap=args.behind_cap,
                                 review_ledger=ledger_resolver, held_matt_prs=entry["held_matt_prs"],
                                 trunk=trunk, fail_closed_reads=True)
        except GhError as exc:
            print("ERROR: read failed, acted on nothing: %s" % exc, file=sys.stderr)
            return 3
        planned.append((repo, trunk, entry["held_matt_prs"], open_prs, draft_count, actions))
    # The oldest candidates from each repo suffice to select the oldest fleet-wide.
    created = {(repo, p["number"]): p.get("createdAt") or ""
               for repo, _, _, prs, _, _ in planned for p in prs}
    behind = [(repo, a["pr"]) for repo, *_, actions in planned for a in actions if a["kind"] == "behind"]
    selected = set(sorted(behind, key=created.__getitem__)[:max(0, args.behind_cap)])
    # Phase 2: preflight succeeded across all repos; flush pending receipts then execute.
    if not args.dry_run:
        _flush_receipts_if_possible()
    all_lines, per_repo = [], {}
    totals = {"armed": 0, "stacked_refused": 0, "behind_refused": 0, "signaled": 0,
              "retriggered": 0, "disarmed": 0, "held": 0, "rebase_flagged": 0, "errors": []}
    total_open, total_drafts = 0, 0
    for ex in excluded_repos:
        all_lines.append("SKIP-REPO %s (%s)" % (ex["repo"], ex["reason"]))
    for hrepo in held_repos:
        all_lines.append("HOLD-REPO %s (HELD_MATT)" % hrepo)
    for repo, trunk, held_prs, open_prs, draft_count, actions in planned:
        actions = [a for a in actions if a["kind"] != "behind" or (repo, a["pr"]) in selected]
        total_open += len(open_prs)
        total_drafts += draft_count
        arm_recheck = (None if args.dry_run or not any(a["kind"] == "arm" for a in actions)
                       else make_arm_recheck(repo, trunk, ledger_resolver, held_matt_prs=held_prs,
                                             manifest_path=args.repos_manifest))
        try:
            lines, res = execute_plan(actions, repo, args.dry_run, queue_path, log_path,
                                      arm_recheck=arm_recheck, manifest_path=args.repos_manifest)
        except GhError as exc:
            print("ERROR: write failed, sweep stopped: %s" % exc, file=sys.stderr)
            return 1
        all_lines.extend("[%s] %s" % (repo, ln) for ln in lines)
        per_repo[repo] = {"open_prs": len(open_prs), "draft_skipped": draft_count, "results": res}
        for k in ("armed", "stacked_refused", "behind_refused", "signaled", "retriggered", "disarmed", "held", "rebase_flagged"):
            totals[k] += res.get(k, 0)
        totals["errors"].extend("[%s] %s" % (repo, e) for e in res["errors"])
    prefix = "[DRY-RUN] " if args.dry_run else ""
    for line in all_lines:
        print(prefix + line)
    if args.json:
        print(json.dumps({
            "dry_run": args.dry_run, "repos_swept": [r[0] for r in planned],
            "excluded_repos": excluded_repos, "held_repos": held_repos,
            "open_prs": total_open, "draft_skipped": total_drafts,
            "plan": all_lines, "per_repo": per_repo, "results": totals,
        }, indent=2))
    if totals["errors"]:
        print("ERROR: %d PR action(s) failed:" % len(totals["errors"]), file=sys.stderr)
        for message in totals["errors"]:
            print("ERROR: " + message, file=sys.stderr)
        return 1
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true", help="print the plan, act on nothing")
    parser.add_argument("--json", action="store_true", help="also print a JSON summary")
    parser.add_argument("--repo", help="owner/name (default: resolved via `gh repo view`)")
    parser.add_argument("--repos-manifest", help="JSON manifest of fleet repos (mutually exclusive with --repo)")
    parser.add_argument("--queue-path", help="override signal-hub queue path (testing)")
    parser.add_argument("--behind-cap", type=int, default=DEFAULT_BEHIND_CAP,
                         help="max BEHIND PRs reported per run (default 2; never server-updated)")
    parser.add_argument("--log-path", help="override sweep log path (testing)")
    args = parser.parse_args(argv)

    if args.repo is not None and args.repos_manifest is not None:
        print("ERROR: --repo and --repos-manifest are mutually exclusive", file=sys.stderr)
        return 2

    parsed_manifest = None
    if args.repos_manifest is not None:
        try:
            parsed_manifest = load_repos_manifest(args.repos_manifest)
        except ManifestError as exc:
            print("ERROR: invalid repos manifest: %s" % exc, file=sys.stderr)
            return 2

    if not gh_auth_ok():
        print("ERROR: gh auth missing or invalid -- run `gh auth login` first", file=sys.stderr)
        return 2

    # Flush any spooled receipts from prior pushes. This is the
    # session-independent actor that completes receipt publication.
    # Errors are logged but do not block the sweep. A dry run posts
    # nothing, so it skips the flush (receipts post to GitHub commits).
    if args.repos_manifest is None and not args.dry_run:
        _flush_receipts_if_possible()

    # Fail closed before any write: a default queue/log path needs the conductor root,
    # and an unresolved root must never be guessed (exit 2, nothing acted on).
    try:
        queue_path = Path(args.queue_path) if args.queue_path else default_queue_path()
        default_log = None if args.log_path else default_sweep_log_path()
    except ConductorRootUnresolved as exc:
        print("ERROR: %s" % exc, file=sys.stderr)
        return 2

    if args.repos_manifest is not None:
        return _run_multi_repo_manifest(
            args, parsed_manifest, queue_path,
            Path(args.log_path) if args.log_path else default_log,
            datetime.now(timezone.utc), default_review_ledger_paths)

    repo = resolve_repo(args.repo)

    try:
        prs = list_open_prs(repo)
    except GhError as exc:
        print("ERROR: failed to list PRs: %s" % exc, file=sys.stderr)
        return 2

    now = datetime.now(timezone.utc)
    draft_count = sum(1 for p in prs if p.get("isDraft"))
    open_prs = [p for p in prs if not p.get("isDraft")]

    log_path = Path(args.log_path) if args.log_path else default_log

    # All gh reads happen inside build_plan; a failed read stops here, before
    # any write (fail closed: exit 3, nothing acted on).
    # Pass the resolver callable so recheck_before_arm re-resolves ledger paths right before arming.
    ledger_resolver = default_review_ledger_paths
    try:
        actions = build_plan(open_prs, repo, now, queue_path, behind_cap=args.behind_cap,
                             review_ledger=ledger_resolver)
    except GhError as exc:
        print("ERROR: read failed, acted on nothing: %s" % exc, file=sys.stderr)
        return 3

    # Rule (b): every real arm re-reads the PR and re-resolves the ledgers first. The trunk is
    # read here only when an arm is possible, and a failed read acts on nothing.
    arm_recheck = None
    if not args.dry_run and any(a["kind"] == "arm" for a in actions):
        try:
            trunk = default_branch(repo)
        except GhError as exc:
            print("ERROR: read failed, acted on nothing: %s" % exc, file=sys.stderr)
            return 3
        arm_recheck = make_arm_recheck(repo, trunk, ledger_resolver)
    try:
        lines, results = execute_plan(actions, repo, args.dry_run, queue_path, log_path,
                                      arm_recheck=arm_recheck)
    except GhError as exc:
        print("ERROR: write failed, sweep stopped: %s" % exc, file=sys.stderr)
        return 1

    prefix = "[DRY-RUN] " if args.dry_run else ""
    for line in lines:
        print(prefix + line)
    if not lines:
        print(prefix + "nothing to do (%d open PR(s) checked)" % len(open_prs))
    if draft_count:
        print("%sSKIP %d draft PR(s)" % (prefix, draft_count))

    if args.json:
        print(json.dumps({
            "dry_run": args.dry_run, "repo": repo, "open_prs": len(open_prs),
            "draft_skipped": draft_count, "plan": lines, "results": results,
        }, indent=2))

    # Per-PR failures never stop the loop; the exit code reflects the whole
    # summary, so one refused PR cannot hide later PRs' outcomes and a failure
    # cannot pass silently.
    if results["errors"]:
        print("ERROR: %d PR action(s) failed (every other PR was still processed):"
              % len(results["errors"]), file=sys.stderr)
        for message in results["errors"]:
            print("ERROR: " + message, file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
