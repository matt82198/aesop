#!/usr/bin/env python3
"""Wave scheduler: single-cycle orchestration of backlog intake, manifest build, and wave dispatch.

WS3a pilot: deterministic one-cycle loop with CRITICAL GUARDRAILS:
  1. Intakes up to N file-disjoint todo items from tracker.json (respects ownsFiles)
  2. Validates required fields + path normalization (platform-independent, no symlink TOCTOU)
  3. Builds a run_wave manifest via wave_templates conventions
  4. Invokes driver.wave_loop.run_wave with recovery journal + git ship config
  5. STOPS before merge: emits Report JSON for human/orchestrator review
  6. Double-dispatch prevention: write "in_progress" status to tracker.json (atomic, conflict-detecting)
  7. Bounded by: HALT file check (final gate before dispatch) + cost ceiling check

HS-2 BLOCK GATE (live orchestrator seat only; default Report shape unchanged):
  - Items the seat BLOCKS get the TERMINAL tracker status "blocked" in the same
    atomic write as shipped items' "in_progress" -> never re-selected/rebuilt
    (the tracker state is the durable block record, not the journal entry).
  - Report gains "blocked": [{slug, reason, quarantine}] (empty list when the
    seat ran and blocked nothing). quarantine is "clean" | "errors" (+
    quarantine_errors: the per-file error records -- refused code may still
    be in the tree) | "skipped" (+ quarantine_skipped_reason) | "unknown"
    (no build record). Also "orchestrator_gate": {seat, model, decisions,
    verdict_counts{merge,block,escalate,undetermined,decision_failed},
    blocked[], decision_failed[], seat_tokens_spent, status}. status is
    "degraded" when the gate made zero successful decisions (all
    DECISION_FAILED -> items still ship crash-only, but the outage is LOUD),
    "no_decisions" when nothing was verified to review, else "active".
  - success is False whenever any item was blocked (never silently True).

SINGLE-WRITER ASSUMPTION: This pilot assumes tracker.json is NOT edited concurrently by other
processes. Concurrent-writer safety checks detect conflicts and abort; full lock/StateAPI
integration is filed for next wave. Do NOT run multiple schedulers against the same tracker.

CLI: python driver/wave_scheduler.py --tracker <path> --max-items N --dry-run|--execute

stdlib-only, ASCII-only, Windows + Linux safe.
"""

import argparse
import hashlib
import json
import os
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Any, Optional, Set, Tuple

# Add driver/ and tools/ to path
REPO = Path(__file__).resolve().parent.parent
DRIVER_DIR = REPO / "driver"
TOOLS_DIR = REPO / "tools"
if str(DRIVER_DIR) not in sys.path:
    sys.path.insert(0, str(DRIVER_DIR))
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

# Import core modules
from wave_loop import run_wave, _PUSHED_STATES
from agent_driver import AgentDriver

# Tracker writes go through the event-sourced WriteAPI (F-01); repo root must be importable.
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
from state_store import EventStore
from state_store.ingest import ingest_tracker_json
from state_store.projections import project_tracker
from state_store.write_api import WriteAPI, WriteConflict

# Import safety gates (P1-3: fail-closed if unavailable)
try:
    import halt
except ImportError:
    halt = None

try:
    import cost_ceiling
except ImportError:
    cost_ceiling = None

try:
    from common import get_state_dir
except ImportError:
    from tools.common import get_state_dir


# ========================================================================
# Path Normalization (P1-2: PLATFORM-INDEPENDENT)
# ========================================================================

def _normalize_path(path: str) -> str:
    """Normalize a path for comparison: posixify, strip ./, casefold ALWAYS (P1-2).

    CRITICAL: Casefolding ALWAYS (not just on Windows) ensures platform-independent
    ownership semantics — same tracker selects identically on all OS.

    Args:
        path: file path (potentially with backslashes, ./ prefix)

    Returns:
        normalized path (forward slashes, no leading ./, lowercased)
    """
    # Replace backslashes with forward slashes (posixify)
    normalized = path.replace("\\", "/")

    # Strip leading ./
    if normalized.startswith("./"):
        normalized = normalized[2:]

    # Casefold ALWAYS for platform-independent semantics (P1-2)
    normalized = normalized.lower()

    return normalized


def _is_valid_owned_path(path: str) -> bool:
    """Validate an ownsFiles entry: reject absolute paths and traversal attacks (P5).

    Args:
        path: normalized file path

    Returns:
        True iff path is relative, has no .. traversal, and is safe to dispatch
    """
    # Reject absolute paths (starting with /)
    if path.startswith("/"):
        return False

    # Reject traversal attacks (.. after normalization)
    if ".." in path:
        return False

    return True


# ========================================================================
# Tracker & Manifest Loading
# ========================================================================

def load_tracker_items(tracker_path: str) -> List[Dict[str, Any]]:
    """Load tracker.json items.

    Args:
        tracker_path: absolute path to tracker.json

    Returns:
        list of item dicts, or [] if file missing/invalid
    """
    p = Path(tracker_path)
    if not p.exists():
        return []
    try:
        with open(p, "r", encoding="utf-8") as f:
            data = json.load(f)
        # Handle both {"items": [...]} and [...]
        if isinstance(data, dict):
            return data.get("items", [])
        return data if isinstance(data, list) else []
    except (json.JSONDecodeError, IOError):
        return []


def _read_tracker_with_hash(tracker_path: str) -> Tuple[List[Dict], Optional[str]]:
    """Load tracker.json and compute content hash for conflict detection (P6).

    Returns:
        (items_list, content_hash)
    """
    items = load_tracker_items(tracker_path)
    p = Path(tracker_path)

    if p.exists():
        try:
            with open(p, "rb") as f:
                content_hash = hashlib.sha256(f.read()).hexdigest()
        except IOError:
            content_hash = None
    else:
        content_hash = None

    return items, content_hash


def _validate_item(item: Dict[str, Any]) -> Tuple[bool, Optional[str]]:
    """Validate required fields and ownsFiles for an item (P1-6, P5).

    Args:
        item: tracker item dict

    Returns:
        (is_valid: bool, error_reason: str|None)
    """
    # Check ownsFiles first (P1-1: special handling for empty)
    owns = item.get("ownsFiles")
    if not owns or (isinstance(owns, list) and len(owns) == 0):
        return False, "no_file_ownership"

    # Ensure all entries in ownsFiles are non-empty strings and valid paths (P5)
    if isinstance(owns, list):
        for entry in owns:
            if not isinstance(entry, str) or not entry:
                return False, "invalid_ownsFiles_entries"
            # Normalize and validate (reject absolute paths, traversal)
            normalized = _normalize_path(entry)
            if not _is_valid_owned_path(normalized):
                return False, "invalid_path"

    # Check other required fields
    required = ["slug", "prompt", "testCmd"]
    for field in required:
        if field not in item or not item[field]:
            return False, f"missing_or_empty_{field}"

    return True, None


def filter_todo_items(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Filter items to only status=todo, sorted by priority then creation date.

    Priority order: P1 > P2 > P3
    Within same priority: oldest first
    """
    todo = [item for item in items if item.get("status") == "todo"]

    # Sort by priority (P1=0, P2=1, P3=2), then by createdAt
    def priority_rank(item):
        prio = item.get("priority", "P3")
        rank = {"P1": 0, "P2": 1, "P3": 2}.get(prio, 2)
        created = item.get("createdAt", "2999-01-01")
        return (rank, created)

    return sorted(todo, key=priority_rank)


def select_disjoint_items(
    items: List[Dict[str, Any]], max_count: int
) -> Tuple[List[Dict[str, Any]], List[str]]:
    """Greedily select up to max_count items with no file overlap (P1-1, P1-2).

    Greedy algorithm: sort by (file_count, priority), pick items that don't
    overlap ownsFiles (after normalization) with already-selected items.

    Returns:
        (selected_items, skipped_item_ids) — skipped due to overlap
    """
    selected = []
    used_files: Set[str] = set()
    skipped = []

    # Sort by file count (ascending) to pack smaller items first
    def item_sort_key(item):
        files = item.get("ownsFiles", [])
        prio = item.get("priority", "P3")
        rank = {"P1": 0, "P2": 1, "P3": 2}.get(prio, 2)
        return (len(files), rank)

    items_to_process = sorted(items, key=item_sort_key)

    for item in items_to_process:
        if len(selected) >= max_count:
            break

        owns = [_normalize_path(f) for f in item.get("ownsFiles", [])]
        owns_set = set(owns)

        # Check for overlap
        if owns_set & used_files:
            skipped.append(item.get("id", "unknown"))
            continue

        # No overlap, select it
        selected.append(item)
        used_files.update(owns_set)

    return selected, skipped


def _check_halt_file(state_dir: Optional[Path] = None) -> Tuple[bool, Optional[str]]:
    """Check if .HALT file exists (P1-3, P1-4).

    Returns:
        (is_halted: bool, reason: str|None)

    Raises:
        RuntimeError if halt module is unavailable or check fails
    """
    if halt is None:
        raise RuntimeError("halt module unavailable (import failed)")

    try:
        if halt.is_halted(state_dir):
            info = halt.get_halt_info(state_dir)
            reason = info.get("reason", "Unknown halt") if info else "Unknown halt"
            return True, reason
    except Exception as e:
        # P1-4: gate check error = halt, not pass
        raise RuntimeError(f"halt file check failed: {e}")

    return False, None


def _check_cost_ceiling(state_dir: Optional[Path] = None) -> Tuple[bool, Optional[str]]:
    """Check cost ceiling (P1-3, P1-4, P2a).

    Returns:
        (ceiling_exceeded: bool, reason: str|None)

    Raises:
        RuntimeError if cost_ceiling module is unavailable or check fails
    """
    if cost_ceiling is None:
        raise RuntimeError("cost_ceiling module unavailable (import failed)")

    try:
        # P2a: use trip=False to enforce (fail-closed on exceeded)
        result = cost_ceiling.check(spent=None, period="wave", state_dir=state_dir, trip=False)
        if result.get("exceeded"):
            return True, f"Cost ceiling exceeded: {result.get('spent', 0)}/{result.get('ceiling', 0)} tokens"
    except Exception as e:
        # P1-4: gate check error = halt, not pass
        raise RuntimeError(f"cost ceiling check failed: {e}")

    return False, None


def _verify_gate_availability() -> Tuple[bool, Optional[str]]:
    """Pre-flight gate availability check (P1-3).

    Returns:
        (gates_available: bool, error_reason: str|None)
    """
    if halt is None:
        return False, "halt module unavailable"
    if cost_ceiling is None:
        return False, "cost_ceiling module unavailable"
    return True, None


# ========================================================================
# Manifest Building
# ========================================================================

OUTCOME_SUCCESS, OUTCOME_PARTIAL, OUTCOME_FAILED, OUTCOME_BLOCKED, OUTCOME_NO_WORK = ("SUCCESS", "PARTIAL", "FAILED", "BLOCKED", "NO_WORK")
WAVE_OUTCOMES = (OUTCOME_SUCCESS, OUTCOME_PARTIAL, OUTCOME_FAILED, OUTCOME_BLOCKED, OUTCOME_NO_WORK)


def build_wave_manifest(
    selected_items: List[Dict[str, Any]], driver: AgentDriver,
    failed_reasons: Optional[Dict[str, str]] = None,
) -> Tuple[Dict[str, Any], List[str]]:
    """Build a wave manifest from selected tracker items (P1-6).

    Returns:
        (manifest_dict, items_failed_build_ids)

    Items that fail to build are excluded from manifest and reported separately.
    """
    try:
        from wave_bridge import build_manifest_item
    except ImportError:
        from driver.wave_bridge import build_manifest_item

    manifest_items = []
    failed_ids = []

    for item in selected_items:
        try:
            m_item = build_manifest_item(driver, item)
            manifest_items.append(m_item)
        except Exception as e:
            # P1-6: failed builds are recorded, not selected
            failed_ids.append(item.get("id", "unknown"))
            if failed_reasons is not None:
                failed_reasons[item.get("id", "unknown")] = f"manifest_build_failed: {e}"
            print(f"[wave_scheduler] Failed to build manifest for {item.get('id')}: {e}", file=sys.stderr)
            continue

    wave_id = str(uuid.uuid4())
    return (
        {
            "wave_id": wave_id,
            "items": manifest_items,
            "wave_description": f"WS3a pilot wave {wave_id[:8]}",
        },
        failed_ids,
    )


# ========================================================================
# Tracker Update (P1-5, P6: ATOMIC WITH CONFLICT DETECTION)
# ========================================================================

def _write_tracker_status_atomic(
    tracker_path: str, items_to_update: List[str], new_status: str, wave_id: str,
    expected_hash: Optional[str] = None,
    status_by_id: Optional[Dict[str, str]] = None,
) -> Tuple[bool, Optional[str]]:
    """Write item status updates to tracker.json atomically (P1-5, P6, HIGH).

    Uses tempfile.NamedTemporaryFile + os.replace for atomicity and TOCTOU safety.
    Detects concurrent writes via content-hash comparison.

    Args:
        tracker_path: path to tracker.json
        items_to_update: list of item IDs to mark "in_progress"
        new_status: new status (should be "in_progress" for pilot)
        wave_id: wave ID to record in notes
        expected_hash: content hash from intake; if current content differs, abort with conflict
        status_by_id: optional ADDITIONAL per-id statuses written in the same
            atomic replace (HS-2 block gate: blocked items get the TERMINAL
            "blocked" status alongside shipped items' "in_progress"). Entries
            here override items_to_update on collision (terminal state wins).

    Returns:
        (success: bool, error_reason: str|None)
    """
    try:
        # Load current tracker
        p = Path(tracker_path)
        if not p.exists():
            return True, None  # No tracker to update (dry-run or first pass)

        # P6: Detect concurrent writes (conflict detection)
        if expected_hash:
            try:
                with open(p, "rb") as f:
                    current_content = f.read()
                    current_hash = hashlib.sha256(current_content).hexdigest()
                if current_hash != expected_hash:
                    return False, "tracker_conflict"
            except IOError:
                return False, "tracker_conflict"

        # Load tracker for reading the current item set and notes
        with open(p, "r", encoding="utf-8") as f:
            data = json.load(f)

        # Normalize to items list
        if isinstance(data, dict):
            items = data.get("items", [])
        elif isinstance(data, list):
            items = data
        else:
            return False, "invalid_tracker_format"

        # Update items: base list gets new_status; status_by_id entries
        # override (terminal states like "blocked" win over "in_progress").
        status_map = {item_id: new_status for item_id in items_to_update}
        if status_by_id:
            status_map.update(status_by_id)
        updates = []
        for item in items:
            if item.get("id") in status_map:
                notes = item.get("notes") or ""
                updates.append((
                    item["id"],
                    {
                        "status": status_map[item["id"]],
                        "notes": f"{notes} [wave {wave_id[:8]}]".strip(),
                    },
                ))

        # F-01: tracker.json is a materialized view of the event log. Writing it
        # directly reverts any mark on the next WriteAPI write (the projection is
        # re-rendered from the log), so every mark goes through WriteAPI as an
        # item_updated event. Fail-closed on drift: a tracker.json item absent from
        # the log would be dropped by the re-render, so refuse instead.
        if not updates:
            return True, None
        return _apply_status_via_writeapi(p, updates)

    except Exception as e:
        return False, f"Failed to update tracker: {e}"


def _apply_status_via_writeapi(
    tracker_file: Path, updates: List[Tuple[str, Dict[str, Any]]],
) -> Tuple[bool, Optional[str]]:
    """Journal per-item status patches through WriteAPI (F-01).

    Args:
        tracker_file: tracker.json whose sibling event store is the source of truth
        updates: (item_id, patch) pairs

    Returns:
        (success, error_reason). error_reason is "tracker_event_log_drift" when the
        event log and tracker.json disagree on the item set (nothing is written).
    """
    state_dir = tracker_file.parent
    api = WriteAPI(state_dir)
    store = EventStore(str(state_dir / "tracker_events.db"))
    try:
        logged_ids = {it.get("id") for it in project_tracker(store.read("tracker")).get("items", [])}
        if not logged_ids:
            # Pre-event-sourcing tracker: backfill one item_created per item first.
            ingest_tracker_json(store, str(tracker_file), actor="wave_scheduler")
            api.rebuild_projection()  # render the canonical view from the backfilled log
        else:
            with open(tracker_file, "r", encoding="utf-8") as f:
                on_disk = json.load(f)
            disk_items = on_disk.get("items", []) if isinstance(on_disk, dict) else on_disk
            disk_ids = {it.get("id") for it in disk_items}
            if disk_ids != logged_ids:
                return False, "tracker_event_log_drift"
        for item_id, patch in updates:
            api.tracker_update_item(item_id, patch, actor="wave_scheduler")
        return True, None
    except WriteConflict as e:
        return False, f"tracker_write_conflict: {e}"
    finally:
        store.close()
        api.close()


# ========================================================================
# Reporting
# ========================================================================

def emit_report(
    phase: str,
    wave_id: str,
    items_selected: List[str],
    items_shipped: Optional[List[Dict[str, Any]]] = None,
    items_failed_build: Optional[List[str]] = None,
    items_skipped: Optional[List[Dict[str, str]]] = None,
    branch: Optional[str] = None,
    sha: Optional[str] = None,
    halt_reason: Optional[str] = None,
    ceiling_reason: Optional[str] = None,
    error: Optional[str] = None,
    tracker_update_error: Optional[str] = None,
    tracker_update_attempted: bool = False,
    tracker_unmapped_slugs: Optional[List[str]] = None,
    success: bool = False,
    merged: bool = False,
    blocked: Optional[List[Dict[str, Any]]] = None,
    orchestrator_gate: Optional[Dict[str, Any]] = None,
    outcome: Optional[str] = None,
    item_outcomes: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Emit a Report JSON structure (GATE-1 HANDOFF KIT).

    Per-item observability: items_shipped includes full details {slug, backend, tier, verified, testExit}.

    HS-2 block-gate fields (present ONLY when a live orchestrator seat ran;
    the default no-seat Report shape is unchanged):
      blocked: list of {slug, reason, quarantine} for items the seat refused
               to ship (empty list when the seat ran and blocked nothing).
               quarantine: "clean" | "errors" (+ quarantine_errors per-file
               records: refused code may still be in the tree) | "skipped"
               (+ quarantine_skipped_reason) | "unknown" (no build record).
      orchestrator_gate: seat activity summary {seat, model, decisions,
               verdict_counts {merge, block, escalate, undetermined,
               decision_failed}, blocked [slugs], decision_failed [slugs],
               seat_tokens_spent, status "active"|"degraded"|"no_decisions"}.
               status "degraded" = the gate made ZERO successful decisions
               (every one DECISION_FAILED): items still ship (crash-only),
               but the outage is loud instead of invisible.

    Returns:
        report dict (ready to serialize)
    """
    if outcome is None:
        outcome = OUTCOME_NO_WORK if (not items_selected and success) else (
            OUTCOME_BLOCKED if (halt_reason or ceiling_reason) else (OUTCOME_SUCCESS if success else OUTCOME_FAILED)
        )
    report = {
        "phase": phase,
        "wave_id": wave_id,
        "items_selected": items_selected,
        "items_shipped": items_shipped or [],
        "merged": merged,  # P2c: explicit merged=false in pilot
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "success": success,
        "outcome": outcome,
        "item_outcomes": list(item_outcomes) if item_outcomes is not None else [],
    }

    if items_failed_build:
        report["items_failed_build"] = items_failed_build
    if items_skipped:
        report["items_skipped"] = items_skipped
    if branch:
        report["branch"] = branch
    if sha:
        report["sha"] = sha
    if halt_reason:
        report["halt_reason"] = halt_reason
    if ceiling_reason:
        report["ceiling_reason"] = ceiling_reason
    if error:
        report["error"] = error
    if tracker_update_error:
        report["tracker_update_error"] = tracker_update_error
    if tracker_update_attempted:
        report["tracker_update_attempted"] = True
    if tracker_unmapped_slugs:
        report["tracker_unmapped_slugs"] = tracker_unmapped_slugs
    # HS-2 block gate: include the seat-observability lanes whenever a live
    # seat ran (blocked may be an EMPTY list -- deterministic live-seat
    # shape); both stay absent on the default no-seat path (no-op invariant).
    if blocked is not None:
        report["blocked"] = blocked
    if orchestrator_gate is not None:
        report["orchestrator_gate"] = orchestrator_gate

    return report


# ========================================================================
# Phase Functions (extracted from run_wave_scheduler)
# ========================================================================

def _phase_intake_and_validate(
    tracker_path: str,
    max_items: int,
) -> Tuple[bool, Dict[str, Any]]:
    """Phase 2-3: Load tracker, validate items, select disjoint subset.

    Returns:
        (success: bool, result_dict). If success=False, result_dict contains
        report fields (phase, items_selected, items_skipped, success). If
        success=True, result_dict contains phase-result fields (selected_items,
        selected_ids, all_items, intake_hash).
    """
    # P6: Read tracker with hash for conflict detection
    all_items, intake_hash = _read_tracker_with_hash(tracker_path)
    todo_items = filter_todo_items(all_items)

    # Separate valid from invalid items
    valid_items = []
    items_skipped = []
    for item in todo_items:
        is_valid, error_reason = _validate_item(item)
        if is_valid:
            valid_items.append(item)
        else:
            items_skipped.append({"id": item.get("id", "unknown"), "reason": error_reason})

    if not todo_items:
        return False, {"phase": "intake", "items_selected": [], "items_skipped": None, "outcome": OUTCOME_NO_WORK, "success": True}
    if not valid_items:
        return False, {
            "phase": "intake",
            "items_selected": [],
            "items_skipped": items_skipped if items_skipped else None,
            "outcome": OUTCOME_FAILED,
            "success": False,
        }

    # ====== PHASE 3: DISJOINT SELECTION ======
    selected_items, skipped_ids = select_disjoint_items(valid_items, max_items)

    if not selected_items:
        skip_out = (items_skipped or []) + [{"id": s, "reason": "disjoint_selection_excluded"} for s in (skipped_ids or [])]
        return False, {
            "phase": "intake",
            "items_selected": [],
            "items_skipped": skip_out if skip_out else None,
            "outcome": OUTCOME_BLOCKED,
            "error": "empty_disjoint_selection",
            "success": False,
        }

    selected_ids = [item.get("id", "unknown") for item in selected_items]
    return True, {
        "selected_items": selected_items,
        "selected_ids": selected_ids,
        "all_items": all_items,
        "intake_hash": intake_hash,
    }


def _early_outcomes(
    selected_items: List[Dict[str, Any]], outcome: str, stage: str,
    reason: Optional[str], failed_reasons: Optional[Dict[str, str]] = None,
) -> List[Dict[str, Any]]:
    fmap = failed_reasons or {}
    return [{"id": it.get("id", "unknown"), "slug": it.get("slug", "unknown"), "outcome": OUTCOME_FAILED if it.get("id", "unknown") in fmap else outcome, "stage": "manifest_build" if it.get("id", "unknown") in fmap else stage, "reason": fmap.get(it.get("id", "unknown"), reason), "verified": False, "testExit": None, "shipped": False, "tracker_status": "todo"} for it in selected_items]


def _phase_build_manifest(
    selected_items: List[Dict[str, Any]],
    selected_ids: List[str],
    driver: AgentDriver,
) -> Tuple[bool, Dict[str, Any]]:
    """Phase 4: Build wave manifest from selected items.

    Returns:
        (success: bool, result_dict). If success=False, result_dict contains
        report fields (phase, items_selected, error, success). If success=True,
        result_dict contains phase-result fields (manifest, failed_build_ids, selected_ids).
    """
    failed_build_reasons: Dict[str, str] = {}
    try:
        manifest, failed_build_ids = build_wave_manifest(selected_items, driver, failed_reasons=failed_build_reasons)
    except Exception as e:
        return False, {
            "phase": "manifest",
            "items_selected": selected_ids,
            "error": str(e),
            "outcome": OUTCOME_FAILED,
            "item_outcomes": _early_outcomes(selected_items, OUTCOME_FAILED, "manifest_build", str(e)),
            "success": False,
        }

    return True, {
        "manifest": manifest,
        "failed_build_ids": failed_build_ids,
        "failed_build_reasons": failed_build_reasons,
        "selected_ids": list(selected_ids),
    }


def _norm_repo_keys(raw_repo: Any) -> Tuple[Optional[Set[str]], Optional[str]]:
    raw = str(raw_repo or "").strip()
    if not raw or "\0" in raw: return None, "invalid_repo_path"
    if raw == ".": return {".", str(REPO), str(REPO.resolve())}, None
    try:
        p = Path(raw)
        return {raw, str(p.resolve() if p.is_absolute() else (REPO / p).resolve())}, None
    except (OSError, ValueError, RuntimeError) as exc: return None, f"invalid_repo_path:{exc}"


def _sha_in_field(rec: Dict[str, Any], field: str, sha: str) -> bool:
    vals = rec.get(field)
    return isinstance(vals, (list, tuple, set)) and sha in vals


def _repo_ship_confirmed(repo: Dict[str, Any]) -> bool:
    return repo.get("pushed") is True or (
        "pushed" not in repo
        and repo.get("committed") is False
        and repo.get("no_changes") is True
    )


def _match_item_repo_ship(
    item: Optional[Dict[str, Any]], built: Dict[str, Any], wave_result: Dict[str, Any],
) -> Tuple[bool, Optional[str]]:
    if built.get("ship_error") or built.get("ship_warning"): return False, str(built.get("ship_error") or built.get("ship_warning"))
    repos = [r for r in (wave_result.get("shipped_repos") or []) if isinstance(r, dict) and r.get("repo")]
    if not repos: return False, "missing_shipped_repo_result"
    raw_repo = item.get("repo") if isinstance(item, dict) else None
    target_keys, kerr = _norm_repo_keys(raw_repo) if raw_repo not in (None, "", ".") else ({".", str(REPO), str(REPO.resolve())}, None)
    if kerr or not target_keys: return False, kerr or "invalid_repo_path"
    matches = [rec for rec in repos if (rkeys := _norm_repo_keys(rec.get("repo"))[0]) and (rkeys & target_keys)]
    if not matches: return False, "missing_shipped_repo_result"
    slug = built.get("slug")
    shipped_slugs = {(s.get("slug") if isinstance(s, dict) else s) for s in (wave_result.get("shipped") or [])}
    is_pushed = built.get("delivery_state") in _PUSHED_STATES
    is_committed = built.get("delivery_state") == "COMMITTED"
    commit_sha = built.get("commit_sha")
    can_verify_sha = (
        (is_pushed or is_committed)
        and isinstance(commit_sha, str) and bool(commit_sha)
        and isinstance(slug, str) and bool(slug) and slug in shipped_slugs
        and not wave_result.get("aborted")
    )
    sha_rejected = can_verify_sha and any(
        _sha_in_field(rec, "failed_shas", commit_sha) or _sha_in_field(rec, "deferred_shas", commit_sha)
        for rec in matches
    )
    has_verified_sha = (
        can_verify_sha
        and not sha_rejected
        and any(_sha_in_field(rec, "verified_shas", commit_sha) for rec in matches)
    )
    err = next((str(rec["error"]) for rec in matches if rec.get("error")), None)
    has_unpushed = any(rec.get("pushed") is False for rec in matches)
    if err or has_unpushed:
        if is_pushed and has_verified_sha:
            return True, None
        return (False, err) if err else (False, "repository_not_pushed")
    if is_committed:
        return (True, None) if has_verified_sha else (False, "committed_not_verified")
    if is_pushed:
        has_non_error_sha = has_verified_sha or (
            can_verify_sha
            and not sha_rejected
            and any(
                "verified_shas" not in rec
                and rec.get("pushed") is True
                and isinstance(rec.get("sha"), str)
                and rec.get("sha") == commit_sha
                for rec in matches
            )
        )
        return (True, None) if has_non_error_sha else (False, "resumed_pushed_not_verified")
    if any(rec.get("committed") is not True and rec.get("no_changes") is not True for rec in matches):
        return False, "repo_not_committed"
    if not all(_repo_ship_confirmed(rec) for rec in matches):
        return False, "repository_not_pushed"
    return True, None


def _is_verified_build(b: Any) -> bool:
    """Shared verification predicate: exact gate pass only.

    An explicit gate failure (gate_exception, fake_green, or a nonzero gate_test_exit)
    overrides any worker-claimed verified/testExit=0 and is never shipped.
    """
    if not (isinstance(b, dict) and b.get("verified") is True and type(b.get("testExit")) is int and b.get("testExit") == 0):
        return False
    if b.get("gate_exception"):
        return False
    gate = b.get("gate_test_exit")
    return not b.get("fake_green") and (gate is None or (type(gate) is int and gate == 0))


def _index_builds(wave_result: Dict[str, Any]) -> Dict[str, Optional[Dict[str, Any]]]:
    """Builds identify only their slug. None marks ambiguous evidence."""
    builds: Dict[str, Optional[Dict[str, Any]]] = {}
    for build in wave_result.get("built") or []:
        if not isinstance(build, dict) or not build.get("slug"):
            continue
        slug = build["slug"]
        builds[slug] = None if slug in builds else build
    return builds


def _build_items_shipped(
    wave_result: Dict[str, Any],
    backend_name: str,
    selected_items: Optional[List[Dict[str, Any]]] = None,
    blocked_slugs: Optional[List[str]] = None,
) -> Tuple[List[Dict[str, Any]], List[str]]:
    """Build items_shipped list and shipped_slugs from wave_result.

    Returns:
        (items_shipped, shipped_slugs)
    """
    built_by_slug = _index_builds(wave_result)
    # Keep every item per slug: a shared slug across repos must not let the last selected item
    # decide the repo filter. A slug ships if ANY of its items has confirmed shipment.
    items_by_slug: Dict[Any, List[Optional[Dict[str, Any]]]] = {}
    for it in (selected_items or []):
        if isinstance(it, dict) and it.get("slug"):
            items_by_slug.setdefault(it.get("slug"), []).append(it)
    blocked_set = set(blocked_slugs or [])
    items_shipped = []
    shipped_slugs = []
    for slug in wave_result.get("shipped", []) or []:
        if isinstance(slug, dict):  # tolerate dict-shaped fakes
            slug = slug.get("slug", "unknown")
        b = built_by_slug.get(slug)
        if b is None:
            continue
        slug_items = items_by_slug.get(slug) or [None]
        repo_ok = any(_match_item_repo_ship(it, b, wave_result)[0] for it in slug_items)
        if slug in blocked_set or not _is_verified_build(b) or not repo_ok:
            continue
        shipped_slugs.append(slug)
        items_shipped.append({
            "slug": slug,
            "backend": backend_name,
            "tier": b.get("verificationTier") if b else None,
            "verified": b.get("verified", False),
            "testExit": b.get("testExit"),
            "buildRecord": bool(b),
        })
    return items_shipped, shipped_slugs


def _build_blocked_lane_entry(
    slug: str,
    reason_by_slug: Dict[str, Any],
    built_by_slug: Dict[str, Optional[Dict[str, Any]]],
) -> Dict[str, Any]:
    """Build one blocked lane entry with quarantine status.

    Returns entry dict with slug, reason, and quarantine info.
    """
    entry = {
        "slug": slug,
        "reason": reason_by_slug.get(slug)
        or "orchestrator final_catch verdict: block",
    }
    q = (built_by_slug.get(slug) or {}).get("quarantine")
    if isinstance(q, dict):
        if q.get("errors"):
            entry["quarantine"] = "errors"
            entry["quarantine_errors"] = q["errors"]
        elif q.get("skipped_reason"):
            entry["quarantine"] = "skipped"
            entry["quarantine_skipped_reason"] = q["skipped_reason"]
        else:
            entry["quarantine"] = "clean"
    else:
        entry["quarantine"] = "unknown"
    return entry


def _build_blocked_lane(
    review: Dict[str, Any],
    wave_result: Dict[str, Any],
) -> Tuple[List[str], List[Dict[str, Any]]]:
    """Build blocked_slugs and blocked_lane from orchestrator review.

    Returns:
        (blocked_slugs, blocked_lane)
    """
    blocked_slugs = [s for s in (review.get("blocked") or [])]
    reason_by_slug = {}
    for d in review.get("blocked_detail") or []:
        if isinstance(d, dict) and d.get("slug"):
            reason_by_slug[d["slug"]] = d.get("reason")
    built_by_slug = _index_builds(wave_result)
    blocked_lane = [
        _build_blocked_lane_entry(s, reason_by_slug, built_by_slug)
        for s in blocked_slugs
    ]
    return blocked_slugs, blocked_lane


def _derive_gate_status(
    decisions: int,
    failed_slugs: List[str],
) -> str:
    """Derive gate_status from decision counts.

    Returns: "no_decisions" | "degraded" | "active"
    """
    if decisions == 0:
        return "no_decisions"
    if len(failed_slugs) == decisions:
        return "degraded"
    return "active"


def _build_orchestrator_gate(
    review: Dict[str, Any],
    blocked_slugs: List[str],
) -> Optional[Dict[str, Any]]:
    """Build orchestrator_gate summary from review.

    Returns orchestrator_gate dict or None.
    """
    if not isinstance(review, dict):
        return None

    decisions = int(review.get("decisions") or 0)
    failed_slugs = list(review.get("decision_failed") or [])
    gate_status = review.get("gate_status") or _derive_gate_status(decisions, failed_slugs)

    return {
        "seat": review.get("seat"),
        "model": review.get("model"),
        "decisions": decisions,
        "verdict_counts": review.get("verdict_counts") or {},
        "blocked": blocked_slugs,
        "decision_failed": failed_slugs,
        "seat_tokens_spent": review.get("seat_tokens_spent", 0),
        "status": gate_status,
    }


def _phase_process_wave_result(
    wave_result: Dict[str, Any],
    driver: AgentDriver,
    selected_items: Optional[List[Dict[str, Any]]] = None,
) -> Tuple[List[Dict[str, Any]], List[str], List[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """Process wave_result to extract items_shipped, shipped_slugs, blocked_lane, orchestrator_gate.

    Returns:
        (items_shipped, shipped_slugs, blocked_lane, orchestrator_gate)
    """
    backend_name = driver.probe_capabilities().name

    # HS-2 BLOCK GATE: extract the orchestrator seat's review
    review = wave_result.get("orchestrator_review")
    blocked_slugs = []
    blocked_lane = []
    if isinstance(review, dict):
        blocked_slugs, blocked_lane = _build_blocked_lane(review, wave_result)

    items_shipped, shipped_slugs = _build_items_shipped(wave_result, backend_name, selected_items, blocked_slugs)
    orchestrator_gate = _build_orchestrator_gate(review, blocked_slugs)

    return items_shipped, shipped_slugs, blocked_lane, orchestrator_gate


def _shipping_error(wave_result):
    for repo in wave_result.get("shipped_repos") or []:
        if repo.get("error"):
            return repo["error"]
        if not _repo_ship_confirmed(repo):
            return "repository_not_pushed"
    return None


def _shipped_sha(wave_result, ok_slugs, ok_keys=None):
    if not ok_slugs:
        return None
    # The matcher confirmed these builds by commit, even on partial recovery.
    # A repository's tip may belong to a different item.
    for item in wave_result.get("built") or []:
        if (isinstance(item, dict) and item.get("slug") in ok_slugs and item.get("verified")
                and (item.get("delivery_state") in _PUSHED_STATES or item.get("delivery_state") == "COMMITTED")
                and item.get("commit_sha")):
            return item["commit_sha"]
    for repo in wave_result.get("shipped_repos") or []:
        if not isinstance(repo, dict):
            continue
        if ok_keys is not None and not ((_norm_repo_keys(repo.get("repo"))[0] or set()) & ok_keys):
            continue
        sha = repo.get("sha")
        if (not sha or _sha_in_field(repo, "failed_shas", sha) or _sha_in_field(repo, "deferred_shas", sha)
                or ("verified_shas" in repo and not _sha_in_field(repo, "verified_shas", sha))):
            continue
        # A no-changes result can succeed without proving a repository SHA was pushed.
        if (not repo.get("error") and repo.get("pushed") is True
                and repo.get("delivery_state", "PUSHED") in _PUSHED_STATES):
            return sha
    return None


def _phase_update_tracker_and_derive_success(
    tracker_path: str,
    wave_id: str,
    intake_hash: Optional[str],
    selected_items: List[Dict[str, Any]],
    shipped_slugs: List[str],
    blocked_slugs: List[str],
    items_shipped: List[Dict[str, Any]],
    wave_result: Dict[str, Any],
) -> Tuple[bool, bool, bool, Optional[str], Optional[str]]:
    """Update tracker and derive success metrics.

    Returns:
        (tracker_update_attempted, tracker_update_error, wave_ok, all_verified, success_overall)
    """
    tracker_update_attempted = False
    tracker_write_error = None
    tracker_unmapped = []

    dup_slugs = {s for s in (it.get("slug") for it in selected_items) if s and sum(1 for x in selected_items if x.get("slug") == s) > 1}
    slug_to_id = {it.get("slug"): it.get("id") for it in selected_items if it.get("slug") not in dup_slugs}
    tracker_unmapped = [
        (s.get("slug", "unknown") if isinstance(s, dict) else s)
        for s in (wave_result.get("shipped") or [])
        if (s.get("slug", "unknown") if isinstance(s, dict) else s) not in slug_to_id
    ]
    if shipped_slugs or blocked_slugs or tracker_unmapped:
        tracker_update_attempted = True
        try:
            shipped_item_ids = []
            for s_ in shipped_slugs:
                id_ = slug_to_id.get(s_)
                if id_:
                    shipped_item_ids.append(id_)
                elif s_ not in tracker_unmapped:
                    tracker_unmapped.append(s_)
            blocked_status_by_id = {}
            for s_ in blocked_slugs:
                id_ = slug_to_id.get(s_)
                if id_:
                    blocked_status_by_id[id_] = "blocked"
                elif s_ not in tracker_unmapped:
                    tracker_unmapped.append(s_)
            if shipped_item_ids or blocked_status_by_id:
                success_update, update_error = _write_tracker_status_atomic(
                    tracker_path,
                    shipped_item_ids,
                    "in_progress",
                    wave_id,
                    expected_hash=intake_hash,
                    status_by_id=blocked_status_by_id,
                )
                if not success_update:
                    tracker_write_error = update_error
        except Exception as te:
            tracker_write_error = f"tracker_update_exception: {te}"

    tracker_update_error = tracker_write_error or ("ambiguous_duplicate_slug" if dup_slugs else ("unmapped_slugs" if tracker_unmapped else None))
    wave_ok = (bool(wave_result.get("preflight_ok")) and not wave_result.get("aborted")
               and not _shipping_error(wave_result))
    all_verified = bool(items_shipped) and all(i.get("verified") for i in items_shipped)

    return tracker_update_attempted, tracker_update_error, wave_ok, all_verified, tracker_unmapped, tracker_write_error


def _reconcile_selected_items(selected_items: List[Dict[str, Any]], failed_reasons: Dict[str, str], wave_result: Dict[str, Any], shipped_slugs: List[str], blocked_lane: List[Dict[str, Any]], tracker_write_error: Optional[str], tracker_unmapped: List[str], wave_ok: bool) -> List[Dict[str, Any]]:
    built_map = _index_builds(wave_result)
    raw_shipped = {(s.get("slug", "unknown") if isinstance(s, dict) else s) for s in (wave_result.get("shipped") or [])}
    dup_slugs = {s for s in (it.get("slug") for it in selected_items) if s and sum(1 for x in selected_items if x.get("slug") == s) > 1}
    shipped_set, unmapped_set = set(shipped_slugs), set(tracker_unmapped or [])
    blocked_map = {e["slug"]: e.get("reason") or "orchestrator final_catch verdict: block" for e in blocked_lane if isinstance(e, dict) and e.get("slug")}
    out = []
    for it in selected_items:
        item_id, slug = it.get("id", "unknown"), it.get("slug", "unknown")
        is_unmapped = (not it.get("id")) or (slug in unmapped_set)
        if item_id in failed_reasons:
            rec = (OUTCOME_FAILED, "manifest_build", failed_reasons[item_id], False, None, False, "todo")
        elif slug in dup_slugs:
            rec = (OUTCOME_FAILED, "tracker", "ambiguous_duplicate_slug", False, None, False, "unmapped")
        elif slug in built_map and built_map[slug] is None:
            rec = (OUTCOME_FAILED, "verify", "ambiguous_build_records", False, None, False, "todo")
        else:
            b = built_map.get(slug)
            gate = b.get("gate_test_exit") if b else None
            gate_failed = type(gate) is int and gate != 0
            te = gate if gate_failed else (b.get("testExit") if b else None)
            ver = _is_verified_build(b)
            if slug in blocked_map:
                rec = (OUTCOME_FAILED, "tracker", "unmapped_slug" if is_unmapped else tracker_write_error, ver, te, False, "unmapped" if is_unmapped else "update_failed") if (is_unmapped or tracker_write_error is not None) else (OUTCOME_BLOCKED, "orchestrator_gate", blocked_map[slug], ver, te, False, "blocked")
            elif not ver:
                stg = ("wave_abort" if wave_result.get("aborted") else "preflight") if (not wave_ok and not b) else "verify"
                rsn = None
                if b:
                    if b.get("gate_exception"):
                        rsn = "exact_gate_exception"
                    elif b.get("fake_green"):
                        rsn = f"fake_green_gate_exit_{gate}"
                    elif gate_failed:
                        rsn = f"exact_gate_exit_{gate}"
                    else:
                        rsn = b.get("error") or b.get("review_error")
                if not rsn and te is not None and te != 0:
                    rsn = f"test_exit_{te}"
                if not rsn and not wave_ok:
                    rsn = wave_result.get("abort_reason")
                if not rsn:
                    rsn = "unverified_build" if b else ("unbuilt_shipped_slug" if slug in raw_shipped else "missing_build_record")
                rec = (OUTCOME_FAILED, stg, rsn, False, te, False, "todo")
            else:
                ok_ship, gerr = _match_item_repo_ship(it, b, wave_result)
                if not ok_ship or slug not in shipped_set:
                    pre_abort = bool(wave_result.get("aborted")) and not (wave_result.get("shipped_repos") or []) and not (b.get("ship_error") or b.get("ship_warning"))
                    rec = (OUTCOME_FAILED, "wave_abort" if pre_abort else "git_ship", (wave_result.get("abort_reason") or "wave_aborted_before_ship") if pre_abort else (gerr or "verified_item_not_shipped"), True, te, False, "todo")
                elif is_unmapped or tracker_write_error is not None:
                    rec = (OUTCOME_FAILED, "tracker", "unmapped_slug" if is_unmapped else tracker_write_error, True, te, True, "unmapped" if is_unmapped else "update_failed")
                else:
                    rec = (OUTCOME_SUCCESS, "shipped", None, True, te, True, "in_progress")
        out.append({"id": item_id, "slug": slug, "outcome": rec[0], "stage": rec[1], "reason": rec[2], "verified": rec[3], "testExit": rec[4], "shipped": rec[5], "tracker_status": rec[6]})
    return out


def _derive_wave_outcome(item_outcomes: List[Dict[str, Any]], wave_ok: bool, tracker_update_error: Optional[str], tracker_unmapped: List[str]) -> str:
    fault = (not wave_ok) or (tracker_update_error is not None) or bool(tracker_unmapped)
    n = len(item_outcomes)
    if n == 0:
        return OUTCOME_FAILED if fault else OUTCOME_NO_WORK
    n_ok = sum(1 for r in item_outcomes if r["outcome"] == OUTCOME_SUCCESS)
    n_blk = sum(1 for r in item_outcomes if r["outcome"] == OUTCOME_BLOCKED)
    if not fault and n_ok == n:
        return OUTCOME_SUCCESS
    return OUTCOME_BLOCKED if (not fault and n_blk == n) else (OUTCOME_PARTIAL if n_ok > 0 else OUTCOME_FAILED)


def _phase_run_wave_and_process(
    driver: AgentDriver,
    manifest: Dict[str, Any],
    state_dir: Path,
    selected_items: List[Dict[str, Any]],
    selected_ids: List[str],
    intake_hash: Optional[str],
    tracker_path: str,
    wave_id: str,
    failed_build_ids: List[str],
    orchestrator_backend: Optional[Any],
    failed_build_reasons: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """Phase 8: Run wave, process results, update tracker, emit report.

    Returns report dict (or error report dict on exception).
    """
    # Initialize tracker outcome tracking for exception envelope (HIGH: must survive crashes)
    tracker_update_attempted, tracker_update_error, tracker_unmapped = False, None, []
    items_shipped, sha, blocked_lane, orchestrator_gate, item_outcomes = None, None, None, None, None
    fail_reasons = failed_build_reasons or {fid: "manifest_build_failed" for fid in failed_build_ids}

    try:
        state_dir.mkdir(parents=True, exist_ok=True)

        wave_result = run_wave(
            driver=driver,
            manifest=manifest,
            state_dir=state_dir,
            git={"expectTopLevel": str(REPO)},
            resume_journal=True,
            orchestrator_backend=orchestrator_backend,
        )

        # Process wave result
        items_shipped, shipped_slugs, blocked_lane, orchestrator_gate = (
            _phase_process_wave_result(wave_result, driver, selected_items)
        )

        # Update tracker and derive success
        (
            tracker_update_attempted,
            tracker_update_error,
            wave_ok,
            all_verified,
            tracker_unmapped,
            tracker_write_error,
        ) = _phase_update_tracker_and_derive_success(
            tracker_path,
            wave_id,
            intake_hash,
            selected_items,
            shipped_slugs,
            [s for s in (orchestrator_gate["blocked"] if orchestrator_gate else [])],
            items_shipped,
            wave_result,
        )

        item_outcomes = _reconcile_selected_items(selected_items, fail_reasons, wave_result, shipped_slugs, blocked_lane, tracker_write_error, tracker_unmapped, wave_ok)
        wave_outcome = _derive_wave_outcome(item_outcomes, wave_ok, tracker_update_error, tracker_unmapped)
        ok_slugs = {o["slug"] for o in item_outcomes if o.get("shipped") is True}
        # A single verified build can establish a wave SHA without identifying an item.
        ok_slugs.update(o["slug"] for o in item_outcomes
                        if o["reason"] == "ambiguous_duplicate_slug" and o["slug"] in shipped_slugs)
        ok_keys: Set[str] = set().union(*[(_norm_repo_keys(it.get("repo"))[0] or set()) if it.get("repo") not in (None, "", ".") else {".", str(REPO), str(REPO.resolve())} for it in selected_items if it.get("slug") in ok_slugs])
        sha = _shipped_sha(wave_result, ok_slugs, ok_keys)
        branch = None  # run_wave ships on the current branch; scheduler does not switch branches

        return emit_report(
            phase="dispatch",
            wave_id=wave_id,
            items_selected=selected_ids,
            items_shipped=items_shipped,
            items_failed_build=failed_build_ids if failed_build_ids else None,
            branch=branch,
            sha=sha,
            error=_shipping_error(wave_result),
            tracker_update_attempted=tracker_update_attempted,
            tracker_update_error=tracker_update_error,
            tracker_unmapped_slugs=tracker_unmapped if tracker_unmapped else None,
            success=(wave_outcome == OUTCOME_SUCCESS),
            merged=False,  # P2c: pilot stops before merge
            blocked=blocked_lane if orchestrator_gate else None,
            orchestrator_gate=orchestrator_gate,
            outcome=wave_outcome,
            item_outcomes=item_outcomes,
        )

    except Exception as e:
        eff_outcomes = item_outcomes if item_outcomes is not None else _early_outcomes(selected_items, OUTCOME_FAILED, "dispatch_exception", str(e), fail_reasons)
        eff_wave = _derive_wave_outcome(eff_outcomes, False, tracker_update_error, tracker_unmapped) if item_outcomes is not None else OUTCOME_FAILED
        return emit_report(
            phase="dispatch",
            wave_id=wave_id,
            items_selected=selected_ids,
            items_shipped=items_shipped,
            items_failed_build=failed_build_ids if failed_build_ids else None,
            sha=sha,
            error=str(e),
            tracker_update_attempted=tracker_update_attempted,
            tracker_update_error=tracker_update_error,
            tracker_unmapped_slugs=tracker_unmapped if tracker_unmapped else None,
            success=False,
            merged=False,
            blocked=blocked_lane if orchestrator_gate else None,
            orchestrator_gate=orchestrator_gate,
            outcome=eff_wave,
            item_outcomes=eff_outcomes,
        )


# ========================================================================
# Main Orchestrator
# ========================================================================

def run_wave_scheduler(
    tracker_path: str,
    max_items: int = 5,
    dry_run: bool = False,
    driver: Optional[AgentDriver] = None,
    state_dir: Optional[Path] = None,
    orchestrator_backend: Optional[Any] = None,
) -> Dict[str, Any]:
    """Run one complete wave cycle (intake -> manifest -> dispatch -> report).

    Args:
        tracker_path: path to tracker.json
        max_items: max items to select
        dry_run: if True, print manifest without dispatch
        driver: AgentDriver instance (defaults to FakeDriver for testing)
        state_dir: state directory (defaults to ./state)
        orchestrator_backend: optional OrchestratorBackend for the decision
            seat (HS-2). None (default) keeps the live harness as the
            orchestrator -- byte-identical to pre-HS-2, no key required.
            A live backend (see resolve_orchestrator_backend) routes the
            final_catch decision per verified item through run_wave's
            Phase 6; verdict 'block' stops that item from shipping. The
            Report JSON shape is IDENTICAL either way (swap transparency).

    Returns:
        Report dict (phase, wave_id, items_selected, items_shipped, etc.)
    """
    if state_dir is None:
        try:
            state_dir = get_state_dir()
        except Exception:
            state_dir = Path("./state")

    state_dir = Path(state_dir)
    wave_id = str(uuid.uuid4())

    # ====== PHASE 0: GATE AVAILABILITY CHECK (P1-3) ======
    gates_ok, gate_error = _verify_gate_availability()
    if not gates_ok:
        return emit_report(
            phase="gate_unavailable",
            wave_id=wave_id,
            items_selected=[],
            error=gate_error,
            success=False,
        )

    # ====== PHASE 1: HALT CHECK ======
    try:
        is_halted, halt_reason = _check_halt_file(state_dir)
    except RuntimeError as e:
        return emit_report(
            phase="halt",
            wave_id=wave_id,
            items_selected=[],
            error=str(e),
            success=False,
        )

    if is_halted:
        return emit_report(
            phase="halt",
            wave_id=wave_id,
            items_selected=[],
            halt_reason=halt_reason,
            success=False,
        )

    # ====== PHASE 2-3: INTAKE + VALIDATION + DISJOINT SELECTION ======
    intake_ok, intake_result = _phase_intake_and_validate(tracker_path, max_items)
    if not intake_ok:
        return emit_report(
            phase=intake_result["phase"],
            wave_id=wave_id,
            items_selected=intake_result.get("items_selected", []),
            items_skipped=intake_result.get("items_skipped"),
            error=intake_result.get("error"),
            success=intake_result.get("success", False),
            outcome=intake_result.get("outcome"),
        )

    selected_items = intake_result["selected_items"]
    selected_ids = intake_result["selected_ids"]
    intake_hash = intake_result["intake_hash"]

    # ====== PHASE 4: MANIFEST BUILD (P1-6) ======
    if driver is None:
        from tests.test_wave_loop import FakeDriver
        driver = FakeDriver()

    build_ok, build_result = _phase_build_manifest(selected_items, selected_ids, driver)
    if not build_ok:
        return emit_report(
            phase=build_result["phase"],
            wave_id=wave_id,
            items_selected=build_result.get("items_selected", []),
            error=build_result.get("error"),
            success=build_result.get("success", False),
            outcome=OUTCOME_FAILED,
            item_outcomes=build_result.get("item_outcomes"),
        )

    manifest = build_result["manifest"]
    failed_build_ids = build_result["failed_build_ids"]
    failed_build_reasons = build_result.get("failed_build_reasons") or {}
    selected_ids = build_result["selected_ids"]

    # ====== PHASE 5: DRY-RUN / EMPTY MANIFEST CHECK ======
    if dry_run or not manifest.get("items"):
        phase_out = OUTCOME_FAILED if not manifest.get("items") else (OUTCOME_PARTIAL if failed_build_ids else OUTCOME_SUCCESS)
        return emit_report(
            phase="manifest",
            wave_id=wave_id,
            items_selected=selected_ids,
            items_failed_build=failed_build_ids if failed_build_ids else None,
            success=(dry_run and phase_out == OUTCOME_SUCCESS),
            outcome=phase_out,
            item_outcomes=_early_outcomes(selected_items, OUTCOME_SUCCESS if dry_run else OUTCOME_FAILED, "manifest_ready" if dry_run else "manifest_build", None if dry_run else "manifest_build_failed", failed_build_reasons),
        )

    # ====== PHASE 6: COST CEILING CHECK (P2b: before final HALT) ======
    try:
        ceiling_exceeded, ceiling_reason = _check_cost_ceiling(state_dir)
    except RuntimeError as e:
        return emit_report(
            phase="ceiling",
            wave_id=wave_id,
            items_selected=selected_ids,
            error=str(e),
            success=False,
        )

    if ceiling_exceeded:
        return emit_report(
            phase="ceiling",
            wave_id=wave_id,
            items_selected=selected_ids,
            ceiling_reason=ceiling_reason,
            success=False,
            outcome=OUTCOME_BLOCKED,
            item_outcomes=_early_outcomes(selected_items, OUTCOME_BLOCKED, "ceiling", ceiling_reason, failed_build_reasons),
        )

    # ====== PHASE 7: FINAL HALT CHECK (P2b, P4: immediately before dispatch) ======
    try:
        is_halted, halt_reason = _check_halt_file(state_dir)
    except RuntimeError as e:
        return emit_report(
            phase="halt",
            wave_id=wave_id,
            items_selected=selected_ids,
            error=str(e),
            success=False,
        )

    if is_halted:
        return emit_report(
            phase="halt",
            wave_id=wave_id,
            items_selected=selected_ids,
            halt_reason=halt_reason,
            success=False,
            outcome=OUTCOME_BLOCKED,
            item_outcomes=_early_outcomes(selected_items, OUTCOME_BLOCKED, "halt", halt_reason, failed_build_reasons),
        )

    # ====== PHASE 8: RUN WAVE ======
    return _phase_run_wave_and_process(
        driver=driver,
        manifest=manifest,
        state_dir=state_dir,
        selected_items=selected_items,
        selected_ids=selected_ids,
        intake_hash=intake_hash,
        tracker_path=tracker_path,
        wave_id=wave_id,
        failed_build_ids=failed_build_ids,
        orchestrator_backend=orchestrator_backend,
        failed_build_reasons=failed_build_reasons,
    )


# ========================================================================
# CLI
# ========================================================================

def resolve_worker_driver(
    driver_override: Optional[str] = None,
    config_path: Optional[str] = None,
    execute: bool = False,
) -> Tuple[Optional[AgentDriver], Optional[str]]:
    """Resolve the worker-seat driver (HS-1): config-first, --driver overrides.

    Resolution order:
      1. driver_override 'claude'/'codex' -> that driver, exactly as the
         legacy hardcoded CLI path behaved (including the codex+execute
         OPENAI_API_KEY gate).
      2. Otherwise: load aesop.config.json and activate a configured worker
         ONLY when a seats.worker block is present (build_driver on the
         validated seat). The seats block is the opt-in surface; it can
         select ANY backend, including openai-compatible (previously
         unreachable from this CLI).
      3. No config file, no seats.worker -> ClaudeCodeDriver, byte-identical
         to pre-0.4.0. A bare LEGACY FLAT backend block ({"backend": ...}
         with no seats) stays INERT here: it was dead config before 0.4.0
         (documented but consumed by nothing), and silently activating it
         would change behavior on existing installs. Migrate it to
         seats.worker to opt in. It still fails loud if malformed.

    For hosted seats with execute=True, the seat's api_key_env (default
    OPENAI_API_KEY) must be set; is_local seats need no key. Dry runs never
    require a key (building a driver is offline-safe).

    Returns:
        (driver, None) on success; (None, error_message) on failure.
    """
    key_env_default = "OPENAI" + "_" + "API" + "_" + "KEY"

    if driver_override == "codex":
        # CodexDriver requires OPENAI_API_KEY for execute; dry-run works without it
        try:
            from codex_driver import CodexDriver
        except ImportError:
            return None, "--driver codex requires codex_driver.py"
        if execute and not os.environ.get(key_env_default):
            return None, (
                f"--driver codex --execute requires {key_env_default} "
                f"environment variable"
            )
        return CodexDriver(), None

    if driver_override == "claude":
        try:
            from claude_code_driver import ClaudeCodeDriver
        except ImportError:
            return None, "claude_code_driver.py not found"
        return ClaudeCodeDriver(), None

    if driver_override in ("codex-exec", "agy-headless"):
        # Headless CLI worker. No OpenAI key is needed: the CLI uses its own
        # login. provider/model/env_passthrough/timeout_s come from
        # seats.worker only when that seat names this same backend; otherwise
        # the driver uses its defaults (no open-weight routing).
        try:
            from headless_cli_driver import HeadlessCliDriver
            from backend_config import load_backend_config
        except ImportError:
            return None, (
                f"--driver {driver_override} requires headless_cli_driver.py "
                "and backend_config.py"
            )
        try:
            config = load_backend_config(config_path)
        except (TypeError, ValueError) as exc:
            return None, f"invalid aesop.config.json: {exc}"
        seats = config.get("seats")
        seat = {}
        if (
            isinstance(seats, dict)
            and isinstance(seats.get("worker"), dict)
            and config.get("backend") == driver_override
        ):
            seat = config
        try:
            driver = HeadlessCliDriver(
                driver_override,
                model=seat.get("model"),
                provider=seat.get("provider"),
                env_passthrough=seat.get("env_passthrough", ()),
                timeout_s=seat.get("timeout_s", 600.0),
            )
        except (TypeError, ValueError) as exc:
            return None, f"--driver {driver_override}: {exc}"
        return driver, None

    if driver_override is not None:
        return None, (
            f"unknown --driver '{driver_override}' "
            "(claude|codex|codex-exec|agy-headless)"
        )

    # Default: read the config (seats.worker or legacy backend block).
    try:
        from backend_config import build_driver, load_backend_config
    except ImportError:
        return None, "backend_config.py not found"

    try:
        config = load_backend_config(config_path)
    except (TypeError, ValueError) as exc:
        return None, f"invalid aesop.config.json: {exc}"

    seats = config.get("seats")
    has_worker_seat = isinstance(seats, dict) and isinstance(
        seats.get("worker"), dict
    )
    if not has_worker_seat:
        # No seats.worker opt-in: byte-identical to pre-0.4.0 (Claude
        # worker), even when a legacy flat backend block is present -- that
        # block was dead config before 0.4.0 and stays inert here.
        try:
            from claude_code_driver import ClaudeCodeDriver
        except ImportError:
            return None, "claude_code_driver.py not found"
        return ClaudeCodeDriver(), None

    backend_name = config.get("backend", "claude")
    if execute and backend_name in ("codex", "openai-compatible"):
        if backend_name == "codex":
            key_env = key_env_default
            is_local = False
        else:
            key_env = config.get("api_key_env") or key_env_default
            is_local = bool(config.get("is_local", False))
        if not is_local and not os.environ.get(key_env):
            return None, (
                f"configured backend '{backend_name}' with --execute requires "
                f"{key_env} environment variable"
            )

    try:
        return build_driver(config), None
    except (TypeError, ValueError, RuntimeError) as exc:
        return None, f"failed to build driver from config: {exc}"


def resolve_orchestrator_backend(
    config_path: Optional[str] = None,
    execute: bool = False,
) -> Tuple[Optional[Any], Optional[str]]:
    """Resolve the orchestrator-seat backend (HS-2): config-first, opt-in.

    Resolution:
      - No config file, no seats block, no seats.orchestrator, or backend
        'harness'/'claude' -> (None, None): the live harness stays the
        orchestrator. run_wave's Phase 6 is byte-identical to pre-HS-2 --
        no OpenAI backend constructed, no key required.
      - seats.orchestrator backend 'openai-compatible' -> a live
        OpenAICompatibleOrchestratorBackend built via
        build_orchestrator_backend(load_backend_config()). Construction is
        offline-safe (no key read until decide_call time); with execute=True
        a hosted (non-is_local) seat requires its api_key_env to be set,
        mirroring the worker-seat gate. Dry runs never require a key.
      - Malformed config -> (None, error_message): fail loud, never a
        silent fallback to the harness.

    Returns:
        (backend_or_None, error_message_or_None).
    """
    key_env_default = "OPENAI" + "_" + "API" + "_" + "KEY"

    try:
        from backend_config import build_orchestrator_backend, load_backend_config
    except ImportError:
        return None, "backend_config.py not found"

    try:
        config = load_backend_config(config_path)
    except (TypeError, ValueError) as exc:
        return None, f"invalid aesop.config.json: {exc}"

    seats = config.get("seats")
    orch_seat = seats.get("orchestrator") if isinstance(seats, dict) else None
    if not isinstance(orch_seat, dict) or not orch_seat:
        return None, None
    if orch_seat.get("backend", "harness") in ("harness", "claude"):
        return None, None

    try:
        backend = build_orchestrator_backend(config)
    except (TypeError, ValueError, RuntimeError) as exc:
        return None, f"failed to build orchestrator backend from config: {exc}"

    # Defensive: the builder returns the null harness backend for any
    # residual default path -> that is the no-op seat, pass None through.
    try:
        from orchestrator_backend import HarnessOrchestratorBackend
        if isinstance(backend, HarnessOrchestratorBackend):
            return None, None
    except ImportError:
        pass

    if execute and not bool(orch_seat.get("is_local", False)):
        key_env = orch_seat.get("api_key_env") or key_env_default
        if not os.environ.get(key_env):
            return None, (
                f"configured seats.orchestrator with --execute requires "
                f"{key_env} environment variable"
            )

    return backend, None


def main():
    """CLI entry point (HS-1: config-driven worker seat; --driver overrides)."""
    parser = argparse.ArgumentParser(
        description="Wave scheduler: intake -> manifest -> dispatch -> report"
    )
    parser.add_argument(
        "--tracker",
        required=True,
        help="Path to tracker.json",
    )
    parser.add_argument(
        "--max-items",
        type=int,
        default=5,
        help="Maximum items to select (default: 5)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print manifest without dispatch",
    )
    parser.add_argument(
        "--execute",
        action="store_true",
        help="Execute the wave (default: dry-run)",
    )
    parser.add_argument(
        "--state-dir",
        help="State directory (default: ./state)",
    )
    parser.add_argument(
        "--driver",
        choices=["claude", "codex", "codex-exec", "agy-headless"],
        default=None,
        help=(
            "OVERRIDE the configured worker seat (claude|codex|codex-exec|"
            "agy-headless). Default: read aesop.config.json seats.worker (no "
            "seats block -> claude; a legacy flat backend block stays inert -- "
            "migrate it to seats.worker); the config path also supports "
            "openai-compatible and headless CLI backends"
        ),
    )
    parser.add_argument(
        "--config",
        default=None,
        help="Path to aesop.config.json (default: ./aesop.config.json)",
    )

    args = parser.parse_args()

    dry_run = not args.execute

    # HS-1: worker seat from config; --driver claude|codex remains an override.
    driver, driver_error = resolve_worker_driver(
        driver_override=args.driver,
        config_path=args.config,
        execute=args.execute,
    )
    if driver_error:
        print(f"ERROR: {driver_error}", file=sys.stderr)
        sys.exit(1)

    # HS-2: orchestrator seat from config (seats.orchestrator). None = the
    # live harness stays the orchestrator (byte-identical default).
    orchestrator_backend, orch_error = resolve_orchestrator_backend(
        config_path=args.config,
        execute=args.execute,
    )
    if orch_error:
        print(f"ERROR: {orch_error}", file=sys.stderr)
        sys.exit(1)
    if orchestrator_backend is not None:
        print(
            "[wave_scheduler] orchestrator seat: "
            f"{type(orchestrator_backend).__name__} "
            f"(model={getattr(orchestrator_backend, 'model', None)})",
            file=sys.stderr,
        )

    # Run scheduler
    report = run_wave_scheduler(
        tracker_path=args.tracker,
        max_items=args.max_items,
        dry_run=dry_run,
        driver=driver,
        state_dir=Path(args.state_dir) if args.state_dir else None,
        orchestrator_backend=orchestrator_backend,
    )

    # Output report as JSON
    print(json.dumps(report, indent=2))

    # Exit with success/failure
    sys.exit(0 if report.get("success") else 1)


if __name__ == "__main__":
    main()
