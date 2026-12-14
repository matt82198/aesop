#!/usr/bin/env python3
"""S-arm (seated) dispatcher for the seam-discrimination study.

Runs the AgentDriver seam against a fixture-task library using real API backends
with REAL BOUNDED REPAIR LOOP (reuses wave_loop.py Phases 4-5 pattern).

DESIGN (REPAIR LOOP FROM wave_loop.py)
--------------------------------------
Per (task, tier, repeat):
  1. Copy task.json repo/ into temp sandbox (never mutates task dir).
  2. Build manifest_item via build_manifest_item (gets repair_cap from policy).
  3. For each repair attempt (up to repair_cap):
     - Create dispatch item (prompt + failure history from previous attempts)
     - Dispatch worker via dispatch_item (NOT direct dispatch_worker!)
     - Visible test runs within dispatch_item (oracle still hidden)
     - On failure: append test output to prompt for next attempt
  4. After final repair attempt, run HIDDEN oracle for grading-only.
  5. Record task_id, band, tier, repeat, arm:"S", backend, passed,
     worker_verdict, retries_used (actual repair attempts), tokens per attempt,
     duration, status.

Checkpoint format: JSONL (one result per line), key = (task_id, tier, repeat, arm).
Windows + Linux parity: sys.executable, PYTHONUTF8, ASCII output, subprocess timeouts.

USAGE
-----
  python bench/run_seam_s.py \
    --tasks-dir bench/seam_tasks \
    --tiers claude-fable-5,claude-opus-5,claude-sonnet-5,claude-haiku-4-5-20251001 \
    --repeats 3 \
    --workers 1 \
    --checkpoint bench/results/seam-s-checkpoint.jsonl \
    --max-runs 100
"""

import argparse
from datetime import datetime, timezone
from decimal import Decimal
import json
import math
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, asdict, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

LITERAL_FEEDBACK_MAX_CHARS = 8000
_DEFAULT_KEY_ENV = "BENCH" + "_" + "API" + "_" + "KEY"

# Distinct nonzero exit codes for runner stops and preflight refusals.
EXIT_SPEND_STOP = 10
EXIT_SPEND_NULL_TOKENS = 11
EXIT_INFRA_STOP = 12
EXIT_ATTEMPT_TIMEOUT = 13
EXIT_MISSING_API_KEY = 14
EXIT_UNKNOWN_TIER = 15

TIER_TO_BACKEND: Dict[str, str] = {
    "claude-fable-5": "anthropic",
    "claude-opus-5": "anthropic",
    "claude-opus-4-1-20250805": "anthropic",
    "claude-sonnet-5": "anthropic",
    "claude-3-5-sonnet-20241022": "anthropic",
    "claude-haiku-4-5-20251001": "anthropic",
    "gpt-4o-mini": "codex",
    "gpt-4o": "codex",
}

# Add driver to path.
REPO_ROOT = Path(__file__).resolve().parent.parent
DRIVER_DIR = REPO_ROOT / "driver"
if str(DRIVER_DIR) not in sys.path:
    sys.path.insert(0, str(DRIVER_DIR))

from agent_driver import ROLE_WORKER
from backend_config import build_driver
from wave_bridge import build_manifest_item, dispatch_item
from verification_policy import verification_policy

_DEFAULT_BUILD_DRIVER = build_driver


class _RunnerHalt(Exception):
    """Internal control-flow exception to halt the runner with a distinct exit code."""

    exit_code: int = 1


class _SpendStopHalt(_RunnerHalt):
    exit_code: int = EXIT_SPEND_STOP


class _SpendNullTokensHalt(_RunnerHalt):
    exit_code: int = EXIT_SPEND_NULL_TOKENS


class _AttemptTimeoutHalt(_RunnerHalt):
    exit_code: int = EXIT_ATTEMPT_TIMEOUT


class _SpendTracker:
    """Cumulative USD cost monitor over an attempt-log JSONL file (fail-closed on null tokens)."""

    def __init__(
        self,
        threshold_usd: Decimal,
        price_in_per_m: Decimal,
        price_out_per_m: Decimal,
        attempt_log_path: Path,
    ):
        self.threshold_usd = threshold_usd
        self.price_in_per_m = price_in_per_m
        self.price_out_per_m = price_out_per_m
        self.attempt_log_path = attempt_log_path

    def sum_cost_usd(self) -> Decimal:
        """Sum cost over every JSONL record in attempt_log_path; fail closed on null split tokens."""
        if not self.attempt_log_path.exists():
            return Decimal(0)
        total_in = 0
        total_out = 0
        with open(self.attempt_log_path, encoding="utf-8") as f:
            for line_no, line in enumerate(f, start=1):
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError as exc:
                    raise _SpendNullTokensHalt(
                        f"corrupt JSON in attempt log line {line_no}: {exc}"
                    ) from exc
                if not isinstance(row, dict):
                    raise _SpendNullTokensHalt(
                        f"non-object record in attempt log line {line_no}"
                    )
                in_tok = _as_real_int(row.get("input_tokens"))
                out_tok = _as_real_int(row.get("output_tokens"))
                if in_tok is None or out_tok is None or in_tok < 0 or out_tok < 0:
                    raise _SpendNullTokensHalt(
                        f"attempt log line {line_no} has null or invalid split tokens "
                        f"(input_tokens={row.get('input_tokens')!r}, "
                        f"output_tokens={row.get('output_tokens')!r}) while --spend-stop-usd is set"
                    )
                total_in += in_tok
                total_out += out_tok
        return (
            Decimal(total_in) * self.price_in_per_m
            + Decimal(total_out) * self.price_out_per_m
        ) / Decimal(1_000_000)

    def check_log_or_halt(self, write_stop_row_fn: Callable[[], None]) -> None:
        """Halt fail-closed on null split tokens, or write spend_stop and halt when cost >= threshold."""
        total_cost = self.sum_cost_usd()
        if total_cost >= self.threshold_usd:
            write_stop_row_fn()
            raise _SpendStopHalt(
                f"spend stop reached: ${total_cost:.6f} >= ${self.threshold_usd:.6f}"
            )


@dataclass
class TaskFixture:
    """A single seam-discrimination task."""
    task_id: str
    band: str
    statement: str
    context_files: List[str]
    oracle_cmd: str
    repo_path: Path
    oracle_path: Path
    solution_path: Optional[Path] = None
    # Visible reproduction test the worker may run for repair-loop feedback
    # (distinct from the hidden grading oracle). None -> repair loop is inert.
    visible_test_cmd: Optional[str] = None


@dataclass
class AttemptResult:
    """Result from one repair attempt."""
    attempt_num: int
    ok: bool
    test_exit: Optional[int] = None
    files_written: Tuple[str, ...] = field(default_factory=tuple)
    error: str = ""
    tokens_spent: Optional[int] = None


@dataclass
class Result:
    """Final result for one (task, tier, repeat, arm) execution."""
    task_id: str
    band: str
    tier: str
    repeat: int
    arm: str = "S"
    backend: str = ""
    passed: bool = False
    worker_verdict: str = ""
    retries_used: int = 0
    tokens_spent: Optional[int] = None
    duration_s: float = 0.0
    status: str = ""  # scored|refusal|transient|error
    error_message: str = ""
    policy_repair_cap: Optional[int] = None  # Driver's recommended cap from verification_policy
    applied_repair_cap: Optional[int] = None  # Explicit cap applied (CLI override)


def load_task(task_dir: Path) -> TaskFixture:
    """Load a task fixture from a directory."""
    task_json_path = task_dir / "task.json"
    if not task_json_path.exists():
        raise FileNotFoundError(f"task.json not found in {task_dir}")

    with open(task_json_path, encoding="utf-8") as f:
        task_data = json.load(f)

    return TaskFixture(
        task_id=task_data["task_id"],
        band=task_data.get("band", "unknown"),
        statement=task_data["statement"],
        context_files=task_data.get("context_files", []),
        oracle_cmd=task_data.get("oracle_cmd", "python -m pytest oracle -q"),
        repo_path=task_dir / "repo",
        oracle_path=task_dir / "oracle",
        solution_path=(task_dir / "SOLUTION.md") if (task_dir / "SOLUTION.md").exists() else None,
        visible_test_cmd=task_data.get("visible_test_cmd"),
    )


@dataclass
class _RepairOutcome:
    """Internal outcome of a bounded repair run."""
    ok: bool
    worker_verdict: str
    retries_used: int
    tokens_spent: Optional[int]
    is_infra_error: bool = False
    pending_winning_log: Optional[dict] = None
    pending_rule_store: Optional[Tuple[str, str]] = None


def _utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format with trailing Z."""
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _load_rule_cache_module():
    """Import rule_cache lazily (only when --rules cache is active)."""
    try:
        import rule_cache
        return rule_cache
    except ImportError:
        try:
            from bench import rule_cache
            return rule_cache
        except ImportError:
            bench_dir = str(Path(__file__).resolve().parent)
            if bench_dir not in sys.path:
                sys.path.insert(0, bench_dir)
            import rule_cache
            return rule_cache


def _split_cmd(cmd: str) -> List[str]:
    """Split a command string into argv tokens safely on Windows and POSIX."""
    if os.name == "nt":
        raw_tokens = shlex.split(cmd, posix=False)
        cleaned: List[str] = []
        for tok in raw_tokens:
            if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in ('"', "'"):
                cleaned.append(tok[1:-1])
            else:
                cleaned.append(tok)
        return cleaned
    return shlex.split(cmd, posix=True)


def _build_oracle_argv(oracle_cmd: Optional[str]) -> List[str]:
    """Build argv for oracle execution, honouring task oracle_cmd when set."""
    if not oracle_cmd or not oracle_cmd.strip():
        return [sys.executable, "-m", "pytest", "oracle", "-q"]
    tokens = _split_cmd(oracle_cmd)
    if not tokens:
        return [sys.executable, "-m", "pytest", "oracle", "-q"]
    if tokens[0] in ("python", "python3"):
        tokens[0] = sys.executable
    return tokens


def _discover_visible_test_snapshots(task: TaskFixture) -> Dict[str, bytes]:
    """Snapshot original bytes of visible test files in task.repo_path."""
    snapshots: Dict[str, bytes] = {}
    repo_root = task.repo_path
    if not repo_root.exists():
        return snapshots

    repo_resolved = repo_root.resolve()
    if task.visible_test_cmd:
        for tok in _split_cmd(task.visible_test_cmd):
            if not tok or tok.startswith("-") or tok in ("python", "python3", "pytest", "py.test", "m", "."):
                continue
            candidate = repo_root / tok
            try:
                cand_resolved = candidate.resolve()
            except OSError:
                continue
            if cand_resolved == repo_resolved:
                continue
            if candidate.is_file():
                try:
                    rel = candidate.relative_to(repo_root).as_posix()
                    snapshots[rel] = candidate.read_bytes()
                except (ValueError, OSError):
                    pass
            elif candidate.is_dir():
                for child in candidate.rglob("*"):
                    if child.is_file() and "__pycache__" not in child.parts:
                        try:
                            rel = child.relative_to(repo_root).as_posix()
                            snapshots[rel] = child.read_bytes()
                        except (ValueError, OSError):
                            pass

    for py_file in repo_root.rglob("*.py"):
        if "__pycache__" in py_file.parts:
            continue
        name = py_file.name
        if name.startswith("test_") or name.endswith("_test.py"):
            try:
                rel = py_file.relative_to(repo_root).as_posix()
                if rel not in snapshots:
                    snapshots[rel] = py_file.read_bytes()
            except (ValueError, OSError):
                pass

    return snapshots


def _check_and_restore_visible_tests(
    sandbox_repo_dir: Path,
    snapshots: Dict[str, bytes],
) -> Optional[str]:
    """Verify visible test files are intact; restore and explain if missing or changed."""
    reason: Optional[str] = None
    for rel_path in sorted(snapshots.keys()):
        expected = snapshots[rel_path]
        target = sandbox_repo_dir / rel_path
        if not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(expected)
            if reason is None:
                reason = f"visible test missing: {rel_path} was deleted"
            continue
        actual = target.read_bytes()
        if actual != expected:
            target.write_bytes(expected)
            if reason is None:
                detail = "emptied" if len(actual) == 0 else "modified"
                reason = f"visible test changed: {rel_path} was {detail}"
    return reason


def _combine_test_output(stdout: str, stderr: str) -> str:
    """Combine visible test stdout and stderr verbatim."""
    s_out = stdout or ""
    s_err = stderr or ""
    if s_out and s_err:
        return s_out + ("" if s_out.endswith("\n") else "\n") + s_err
    return s_out or s_err


def _format_literal_feedback(
    stdout: str,
    stderr: str,
    limit: int = LITERAL_FEEDBACK_MAX_CHARS,
) -> str:
    """Format verbatim test output bounded to the last `limit` chars with marker when cut."""
    combined = _combine_test_output(stdout, stderr)
    if len(combined) > limit:
        return (
            f"[... output truncated ({len(combined)} chars total, showing last {limit} chars) ...]\n"
            + combined[-limit:]
        )
    return combined


def _snapshot_repo_files(repo_dir: Path) -> Dict[str, bytes]:
    """Capture regular repo file bytes (ignoring cache dirs) to detect changed files."""
    files: Dict[str, bytes] = {}
    if not repo_dir.exists():
        return files
    for path in repo_dir.rglob("*"):
        if not path.is_file():
            continue
        if "__pycache__" in path.parts or ".pytest_cache" in path.parts:
            continue
        try:
            files[path.relative_to(repo_dir).as_posix()] = path.read_bytes()
        except OSError:
            pass
    return files


def _detect_changed_files(
    before: Dict[str, bytes],
    repo_dir: Path,
    reported_written: List[str],
    visible_test_paths: set,
) -> List[str]:
    """Return sorted relative names of files changed during a passing attempt."""
    after = _snapshot_repo_files(repo_dir)
    changed = {
        rel for rel, content in after.items()
        if before.get(rel) != content and rel not in visible_test_paths
    }
    if not changed and reported_written:
        changed = {
            Path(p).as_posix()
            for p in reported_written
            if Path(p).as_posix() not in visible_test_paths
        }
    return sorted(changed)


def _append_attempt_log(attempt_log_path: Optional[Path], row: dict) -> None:
    """Append one JSONL attempt record when an attempt log path is configured."""
    if attempt_log_path is None:
        return
    attempt_log_path.parent.mkdir(parents=True, exist_ok=True)
    with open(attempt_log_path, "a", encoding="utf-8") as f:
        f.write(json.dumps(row) + "\n")


def _classify_dispatch_outcome(
    ok: bool,
    test_exit: Optional[int],
    files_written: List[str],
    error: str,
    visible_test_ran_and_failed: bool,
    tamper_reason: Optional[str],
) -> Tuple[str, bool]:
    """Classify one dispatch result into (outcome, is_infra_error)."""
    if tamper_reason is not None:
        return "fail", False

    err_lower = (error or "").lower()
    if test_exit is None and not ok:
        if "refus" in err_lower:
            return "refusal", False
        if "timeout" in err_lower or "timed out" in err_lower:
            return "timeout", False
        infra_markers = (
            "dispatch_item internal error",
            "dispatch_worker internal error",
            "transport",
            "network error",
            "api error",
            "no api key",
            "write_failed",
            "failed to read owned file",
        )
        if any(marker in err_lower for marker in infra_markers):
            return "infra_error", True
        return "fail", False

    if test_exit == 124 or (not ok and ("timeout" in err_lower or "timed out" in err_lower)):
        return "timeout", False

    if ok or (files_written and not visible_test_ran_and_failed):
        return "pass", False

    if not files_written:
        if "refus" in err_lower or not visible_test_ran_and_failed:
            return "refusal", False
        return "fail", False

    return "fail", False


def _as_real_int(value) -> Optional[int]:
    """Return value only when its exact runtime type is int (not bool, not Mock)."""
    return value if type(value) is int else None


def _driver_has_token_attr(driver, attr_name: str) -> bool:
    """Return True when driver exposes a non-None token attribute/getter; never raises."""
    try:
        return getattr(driver, attr_name, None) is not None
    except Exception:
        return False


def _read_driver_token_int(driver, attr_name: str) -> Optional[int]:
    """Read or call an optional token attribute on driver as a real int; never raises."""
    try:
        attr = getattr(driver, attr_name, None)
        raw = attr() if callable(attr) else attr
    except Exception:
        return None
    return _as_real_int(raw)


def _read_driver_response_records(driver) -> Optional[List[dict]]:
    """Read per-response metadata records from a driver when supported; ignores Mocks."""
    try:
        getter = getattr(driver, "get_response_records", None)
        if not callable(getter):
            return None
        raw = getter()
    except Exception:
        return None
    if not isinstance(raw, (list, tuple)):
        return None
    return [r for r in raw if isinstance(r, dict)]


def _make_spend_stop_row(
    *,
    run_id: str,
    task_id: str,
    band: str,
    arm: str,
    feedback: str,
    rules: str,
    model_id: str,
    attempt_idx: int,
) -> dict:
    """Build the final attempt-log record emitted when --spend-stop-usd halts the run."""
    return {
        "run_id": run_id,
        "task_id": task_id,
        "band": band,
        "arm": arm,
        "feedback": feedback,
        "rules": rules,
        "model_id": model_id,
        "returned_model_id": None,
        "stop_reason": None,
        "attempt": attempt_idx,
        "prompt_bytes": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "total_tokens": 0,
        "visible_exit": None,
        "outcome": "spend_stop",
        "rule_ids": [],
        "wall_s": 0.0,
        "utc_timestamp": _utc_now_iso(),
    }


def _run_bounded_repair(
    driver,
    task: TaskFixture,
    sandbox_dir: Path,
    repair_cap: int,
    *,
    arm: str = "S",
    feedback: str = "exitcode",
    rules: str = "none",
    rule_cache=None,
    failure_signature_fn=None,
    attempt_log: Optional[Path] = None,
    run_id: str = "",
    defer_winning_log: bool = False,
    attempt_timeout_s: Optional[float] = None,
    spend_tracker: Optional[_SpendTracker] = None,
    outcome_sink: Optional[List[str]] = None,
) -> _RepairOutcome:
    """Run bounded repair loop with optional literal feedback, rule cache, and attempt log."""
    # Get owned files from task context_files.
    owned_files = tuple(task.context_files)
    if not owned_files:
        owned_files = tuple(
            str(f.relative_to(task.repo_path))
            for f in task.repo_path.glob("**/*")
            if f.is_file()
        )[:5]

    model_id = driver.resolve_model(ROLE_WORKER)

    # Build initial dispatch item (from aesop backlog item).
    dispatch_item_dict = {
        "slug": task.task_id,
        "prompt": task.statement,
        "ownsFiles": list(owned_files),
        "workDir": str(sandbox_dir),
        # Visible repair-loop signal: prefer the task's own reproduction test if
        # it ships one (engages the iterative loop); otherwise fall back to
        # collecting whatever tests are in the repo (exit 5 / no-tests keeps the
        # arm single-pass, per the seated-single-pass note).
        "testCmd": task.visible_test_cmd or "python -m pytest . -q",
        "model": model_id,
    }

    # Build manifest item (gets model, tier, policy knobs).
    try:
        manifest_item = build_manifest_item(driver, dispatch_item_dict)
    except Exception as exc:
        if outcome_sink is not None:
            outcome_sink.append("infra_error")
        return _RepairOutcome(
            ok=False,
            worker_verdict=f"build_manifest failed: {exc}",
            retries_used=0,
            tokens_spent=None,
            is_infra_error=True,
        )

    visible_snapshots = _discover_visible_test_snapshots(task)
    visible_paths_set = set(visible_snapshots.keys())

    # Bounded repair loop (reuses wave_loop.py Phase 5 logic).
    # repair_cap = number of REPAIRS allowed (not total attempts).
    # Total attempts = 1 (initial) + repair_cap (repairs) = 1 + repair_cap.
    # retries_used = number of actual repairs that happened (0 = first attempt succeeded).
    retries_used = 0
    total_tokens = 0
    initial_tokens = _read_driver_token_int(driver, "get_tokens_spent")
    prev_total_int = initial_tokens if initial_tokens is not None else 0

    has_split_getters = (
        _driver_has_token_attr(driver, "get_input_tokens_spent")
        or _driver_has_token_attr(driver, "get_output_tokens_spent")
    )
    initial_in = _read_driver_token_int(driver, "get_input_tokens_spent") if has_split_getters else None
    initial_out = _read_driver_token_int(driver, "get_output_tokens_spent") if has_split_getters else None
    prev_in_int = initial_in if initial_in is not None else 0
    prev_out_int = initial_out if initial_out is not None else 0

    failed_item = manifest_item
    last_error = ""
    total_attempts = 1 + repair_cap
    current_rule_ids: List[str] = []
    first_failure: Optional[Tuple[str, str]] = None

    def _read_total_delta() -> Optional[int]:
        """Advance the running total and return this attempt's total-token delta."""
        nonlocal total_tokens, prev_total_int
        curr_tot = _read_driver_token_int(driver, "get_tokens_spent")
        if curr_tot is None:
            return None
        total_tokens = curr_tot
        delta = curr_tot - prev_total_int
        prev_total_int = curr_tot
        return delta

    def _compute_attempt_meta(
        dispatch_result: Optional[dict],
        prev_rec_len: Optional[int],
    ) -> Tuple[Optional[int], Optional[int], Optional[int], Optional[str], Optional[str]]:
        """Return (input_tokens, output_tokens, total_tokens, stop_reason, returned_model_id).

        total_tokens is always the per-attempt delta of the driver's total getter (or
        input+output when both are known). A total is never copied into input_tokens or
        output_tokens.
        """
        nonlocal prev_in_int, prev_out_int
        try:
            stop_reason: Optional[str] = None
            returned_model_id: Optional[str] = None
            if isinstance(dispatch_result, dict):
                raw_sr = dispatch_result.get("stop_reason")
                if isinstance(raw_sr, str):
                    stop_reason = raw_sr
                raw_rm = dispatch_result.get("returned_model_id")
                if isinstance(raw_rm, str):
                    returned_model_id = raw_rm
                if "input_tokens" in dispatch_result or "output_tokens" in dispatch_result:
                    in_t = _as_real_int(dispatch_result.get("input_tokens"))
                    out_t = _as_real_int(dispatch_result.get("output_tokens"))
                    tot_d = _read_total_delta()
                    if tot_d is None and in_t is not None and out_t is not None:
                        tot_d = in_t + out_t
                    return in_t, out_t, tot_d, stop_reason, returned_model_id
                if "inputTokens" in dispatch_result or "outputTokens" in dispatch_result:
                    in_t = _as_real_int(dispatch_result.get("inputTokens"))
                    out_t = _as_real_int(dispatch_result.get("outputTokens"))
                    tot_d = _read_total_delta()
                    if tot_d is None and in_t is not None and out_t is not None:
                        tot_d = in_t + out_t
                    return in_t, out_t, tot_d, stop_reason, returned_model_id

            if prev_rec_len is not None:
                curr_recs = _read_driver_response_records(driver)
                tot_delta = _read_total_delta()
                if curr_recs is not None:
                    new_recs = curr_recs[prev_rec_len:]
                    if not new_recs:
                        return None, None, tot_delta, stop_reason, returned_model_id
                    in_vals = [_as_real_int(r.get("input_tokens")) for r in new_recs]
                    out_vals = [_as_real_int(r.get("output_tokens")) for r in new_recs]
                    in_t = sum(in_vals) if all(v is not None for v in in_vals) else None
                    out_t = sum(out_vals) if all(v is not None for v in out_vals) else None
                    if in_t is not None and out_t is not None:
                        tot_delta = in_t + out_t
                    last_rec = new_recs[-1]
                    if stop_reason is None and isinstance(last_rec.get("stop_reason"), str):
                        stop_reason = last_rec["stop_reason"]
                    if returned_model_id is None and isinstance(
                        last_rec.get("returned_model_id"), str
                    ):
                        returned_model_id = last_rec["returned_model_id"]
                    # Keep cumulative split pointers in sync if present.
                    if has_split_getters:
                        curr_in = _read_driver_token_int(driver, "get_input_tokens_spent")
                        curr_out = _read_driver_token_int(driver, "get_output_tokens_spent")
                        if curr_in is not None:
                            prev_in_int = curr_in
                        if curr_out is not None:
                            prev_out_int = curr_out
                    return in_t, out_t, tot_delta, stop_reason, returned_model_id

            if has_split_getters:
                curr_in = _read_driver_token_int(driver, "get_input_tokens_spent")
                curr_out = _read_driver_token_int(driver, "get_output_tokens_spent")
                tot_delta = _read_total_delta()
                if curr_in is None and curr_out is None:
                    return None, None, tot_delta, stop_reason, returned_model_id
                d_in = (curr_in - prev_in_int) if curr_in is not None else None
                d_out = (curr_out - prev_out_int) if curr_out is not None else None
                if curr_in is not None:
                    prev_in_int = curr_in
                if curr_out is not None:
                    prev_out_int = curr_out
                return d_in, d_out, tot_delta, stop_reason, returned_model_id

            # Total-only driver: the delta is a total, so it goes in total_tokens only.
            return None, None, _read_total_delta(), stop_reason, returned_model_id
        except Exception:
            return None, None, None, None, None

    def _make_log_row(
        attempt_idx: int,
        prompt_bytes: int,
        in_tokens: Optional[int],
        out_tokens: Optional[int],
        total_tokens_delta: Optional[int],
        visible_exit: Optional[int],
        outcome: str,
        rule_ids: List[str],
        wall_s: float,
        utc_ts: str,
        stop_reason: Optional[str] = None,
        returned_model_id: Optional[str] = None,
    ) -> dict:
        return {
            "run_id": run_id,
            "task_id": task.task_id,
            "band": task.band,
            "arm": arm,
            "feedback": feedback,
            "rules": rules,
            "model_id": manifest_item.get("model") or model_id,
            "returned_model_id": returned_model_id,
            "stop_reason": stop_reason,
            "attempt": attempt_idx,
            "prompt_bytes": prompt_bytes,
            "input_tokens": in_tokens,
            "output_tokens": out_tokens,
            "total_tokens": total_tokens_delta,
            "visible_exit": visible_exit,
            "outcome": outcome,
            "rule_ids": list(rule_ids),
            "wall_s": wall_s,
            "utc_timestamp": utc_ts,
        }

    def _write_spend_stop(attempt_idx: int) -> None:
        _append_attempt_log(
            attempt_log,
            _make_spend_stop_row(
                run_id=run_id,
                task_id=task.task_id,
                band=task.band,
                arm=arm,
                feedback=feedback,
                rules=rules,
                model_id=manifest_item.get("model") or model_id,
                attempt_idx=attempt_idx,
            ),
        )

    def _dispatch_with_optional_timeout(item_dict: dict) -> Tuple[bool, object]:
        """Run dispatch_item, enforcing attempt_timeout_s via a daemon thread when set.

        Returns (timed_out, result). Re-raises any exception raised by dispatch_item.
        """
        if attempt_timeout_s is None:
            return False, dispatch_item(driver, item_dict, workdir=str(sandbox_dir))

        box: Dict[str, object] = {}

        def _worker() -> None:
            try:
                box["result"] = dispatch_item(driver, item_dict, workdir=str(sandbox_dir))
            except BaseException as exc:  # capture all errors from worker thread
                box["exc"] = exc

        worker_thread = threading.Thread(target=_worker, daemon=True)
        worker_thread.start()
        worker_thread.join(timeout=attempt_timeout_s)
        if worker_thread.is_alive():
            return True, None
        if "exc" in box:
            raise box["exc"]  # type: ignore[misc]
        return False, box.get("result")

    for attempt in range(total_attempts):
        attempt_start = time.time()
        prompt_text = failed_item.get("prompt") or ""
        prompt_bytes = len(prompt_text.encode("utf-8"))
        before_files = _snapshot_repo_files(sandbox_dir)
        prev_recs = _read_driver_response_records(driver)
        prev_rec_len = len(prev_recs) if prev_recs is not None else None

        try:
            # Dispatch the (possibly repaired) item.
            timed_out, result = _dispatch_with_optional_timeout(failed_item)
        except (TimeoutError, subprocess.TimeoutExpired) as exc:
            wall_s = time.time() - attempt_start
            attempt_utc = _utc_now_iso()
            in_tok, out_tok, tot_delta, stop_reason, ret_model = _compute_attempt_meta(
                None, prev_rec_len
            )
            row = _make_log_row(
                attempt + 1,
                prompt_bytes,
                in_tok,
                out_tok,
                tot_delta,
                None,
                "timeout",
                current_rule_ids,
                wall_s,
                attempt_utc,
                stop_reason=stop_reason,
                returned_model_id=ret_model,
            )
            _append_attempt_log(attempt_log, row)
            if outcome_sink is not None:
                outcome_sink.append("timeout")
            raise _AttemptTimeoutHalt(
                f"attempt {attempt + 1} timed out after {wall_s:.2f}s: {exc}"
            ) from exc
        except Exception as exc:
            wall_s = time.time() - attempt_start
            attempt_utc = _utc_now_iso()
            in_tok, out_tok, tot_delta, stop_reason, ret_model = _compute_attempt_meta(
                None, prev_rec_len
            )
            row = _make_log_row(
                attempt + 1,
                prompt_bytes,
                in_tok,
                out_tok,
                tot_delta,
                None,
                "infra_error",
                current_rule_ids,
                wall_s,
                attempt_utc,
                stop_reason=stop_reason,
                returned_model_id=ret_model,
            )
            _append_attempt_log(attempt_log, row)
            if outcome_sink is not None:
                outcome_sink.append("infra_error")
            if spend_tracker is not None:
                spend_tracker.check_log_or_halt(lambda idx=attempt + 1: _write_spend_stop(idx))
            return _RepairOutcome(
                ok=False,
                worker_verdict=f"dispatch attempt {attempt} failed: {exc}",
                retries_used=retries_used,
                tokens_spent=total_tokens,
                is_infra_error=True,
            )

        wall_s = time.time() - attempt_start
        attempt_utc = _utc_now_iso()
        if timed_out or (attempt_timeout_s is not None and wall_s > attempt_timeout_s):
            in_tok, out_tok, tot_delta, stop_reason, ret_model = _compute_attempt_meta(
                result if isinstance(result, dict) else None,
                prev_rec_len,
            )
            row = _make_log_row(
                attempt + 1,
                prompt_bytes,
                in_tok,
                out_tok,
                tot_delta,
                None,
                "timeout",
                current_rule_ids,
                wall_s,
                attempt_utc,
                stop_reason=stop_reason,
                returned_model_id=ret_model,
            )
            _append_attempt_log(attempt_log, row)
            if outcome_sink is not None:
                outcome_sink.append("timeout")
            raise _AttemptTimeoutHalt(
                f"attempt {attempt + 1} exceeded timeout {attempt_timeout_s}s ({wall_s:.2f}s)"
            )

        in_tok, out_tok, tot_delta, stop_reason, ret_model = _compute_attempt_meta(
            result, prev_rec_len
        )
        row_written = False
        try:

            # Check result.
            ok = result.get("ok", False)
            test_exit = result.get("testExit")
            files_written = result.get("filesWritten") or []
            error = result.get("error") or ""
            test_stdout = result.get("testStdout") or ""
            test_stderr = result.get("testStderr") or ""

            # Reject workers that delete, empty, or modify the fixture's visible test.
            tamper_reason = _check_and_restore_visible_tests(sandbox_dir, visible_snapshots)
            if tamper_reason is not None:
                ok = False
                error = tamper_reason
                visible_test_ran_and_failed = True
            else:
                # These seam tasks may ship no visible tests (exit 5); only iterate
                # when a visible test actually ran and failed (exit not in {0, 5, None}).
                visible_test_ran_and_failed = test_exit not in (0, 5, None)

            outcome, is_infra_error = _classify_dispatch_outcome(
                ok=ok,
                test_exit=test_exit,
                files_written=files_written,
                error=error,
                visible_test_ran_and_failed=visible_test_ran_and_failed,
                tamper_reason=tamper_reason,
            )

            row = _make_log_row(
                attempt + 1,
                prompt_bytes,
                in_tok,
                out_tok,
                tot_delta,
                test_exit,
                outcome,
                current_rule_ids,
                wall_s,
                attempt_utc,
                stop_reason=stop_reason,
                returned_model_id=ret_model,
            )

            if outcome == "timeout" and attempt_timeout_s is not None:
                row_written = True
                _append_attempt_log(attempt_log, row)
                if outcome_sink is not None:
                    outcome_sink.append("timeout")
                raise _AttemptTimeoutHalt(
                    f"attempt {attempt + 1} timed out ({wall_s:.2f}s): {error}"
                )

            if spend_tracker is not None and (
                _as_real_int(in_tok) is None or _as_real_int(out_tok) is None
            ):
                row_written = True
                _append_attempt_log(attempt_log, row)
                raise _SpendNullTokensHalt(
                    f"attempt {attempt + 1} recorded null split tokens "
                    f"(input_tokens={in_tok!r}, output_tokens={out_tok!r}) "
                    "while --spend-stop-usd is set"
                )

            if not tamper_reason and (ok or (files_written and not visible_test_ran_and_failed)):
                pending_rule_store: Optional[Tuple[str, str]] = None
                if rules == "cache" and first_failure is not None:
                    changed = _detect_changed_files(
                        before_files,
                        sandbox_dir,
                        files_written,
                        visible_paths_set,
                    )
                    first_sig, first_out = first_failure
                    tail_20 = "\n".join(first_out.splitlines()[-20:])
                    rule_text = (
                        f"Changed files: {', '.join(changed)}\n"
                        f"Failure output (last 20 lines):\n{tail_20}"
                    )
                    pending_rule_store = (first_sig, rule_text)

                if not defer_winning_log:
                    row_written = True
                    _append_attempt_log(attempt_log, row)
                    if outcome_sink is not None:
                        outcome_sink.append(outcome)
                    if spend_tracker is not None:
                        spend_tracker.check_log_or_halt(
                            lambda idx=attempt + 1: _write_spend_stop(idx)
                        )

                return _RepairOutcome(
                    ok=True,
                    worker_verdict=error or "submitted",
                    retries_used=retries_used,
                    tokens_spent=total_tokens,
                    is_infra_error=False,
                    pending_winning_log=row if defer_winning_log else None,
                    pending_rule_store=pending_rule_store,
                )

            # Failed attempt: log immediately.
            row_written = True
            _append_attempt_log(attempt_log, row)
            if outcome_sink is not None:
                outcome_sink.append(outcome)

            if spend_tracker is not None:
                spend_tracker.check_log_or_halt(
                    lambda idx=attempt + 1: _write_spend_stop(idx)
                )

            if is_infra_error:
                return _RepairOutcome(
                    ok=False,
                    worker_verdict=error or "infra error",
                    retries_used=retries_used,
                    tokens_spent=total_tokens,
                    is_infra_error=True,
                )

            if not files_written:
                # Worker produced no submission at all (genuine failure/refusal).
                last_error = error or "no files written"
            else:
                # A real visible-test failure (or tampered visible test) -> feed back and repair.
                last_error = error

            fail_output = _combine_test_output(test_stdout, test_stderr) or error or ""
            sig: Optional[str] = None
            if rules == "cache" and failure_signature_fn is not None:
                sig_exit = test_exit if (test_exit is not None and test_exit != 0) else 1
                sig = failure_signature_fn(sig_exit, fail_output)
                if first_failure is None:
                    first_failure = (sig, fail_output)

            if attempt < total_attempts - 1:
                # Will do another repair attempt.
                retries_used = attempt + 1  # Increment: we're about to do the (attempt+1)-th repair.

                # Build repair prompt: append test failure to original.
                original_prompt = dispatch_item_dict["prompt"]
                test_output = f"\n\nTest failed with exit code {test_exit}.\n"
                if error:
                    test_output += f"Error: {error}\n"
                if feedback == "literal":
                    literal_block = _format_literal_feedback(test_stdout, test_stderr)
                    if literal_block:
                        test_output += f"Test output:\n{literal_block}"
                        if not literal_block.endswith("\n"):
                            test_output += "\n"
                repair_prompt = original_prompt + test_output

                next_rule_ids: List[str] = []
                if rules == "cache" and rule_cache is not None and sig is not None:
                    matched_rules = rule_cache.lookup(sig) or []
                    if matched_rules:
                        rule_lines = ["\nLearned rules for this failure:"]
                        for rule_entry in matched_rules:
                            rid = str(rule_entry.get("id", ""))
                            rtext = rule_entry.get("rule_text", "")
                            if rid:
                                next_rule_ids.append(rid)
                                rule_lines.append(f"- [{rid}] {rtext}")
                            else:
                                rule_lines.append(f"- {rtext}")
                        repair_prompt += "\n".join(rule_lines) + "\n"

                current_rule_ids = next_rule_ids

                # Create repair item for next attempt.
                repair_item = dict(manifest_item)
                repair_item["prompt"] = repair_prompt
                failed_item = repair_item
        except _RunnerHalt:
            raise
        except Exception:
            if not row_written:
                _append_attempt_log(
                    attempt_log,
                    _make_log_row(
                        attempt + 1,
                        prompt_bytes,
                        in_tok,
                        out_tok,
                        tot_delta,
                        None,
                        "error",
                        current_rule_ids,
                        wall_s,
                        attempt_utc,
                        stop_reason=stop_reason,
                        returned_model_id=ret_model,
                    ),
                )
                if outcome_sink is not None:
                    outcome_sink.append("error")
            raise

    # All attempts exhausted, last one failed.
    return _RepairOutcome(
        ok=False,
        worker_verdict=last_error or "Repair attempts exhausted",
        retries_used=retries_used,
        tokens_spent=total_tokens,
        is_infra_error=False,
    )


def run_bounded_repair(
    driver,
    task: TaskFixture,
    sandbox_dir: Path,
    repair_cap: int,
    *,
    arm: str = "S",
    feedback: str = "exitcode",
    rules: str = "none",
    rule_cache=None,
    failure_signature_fn=None,
    attempt_log: Optional[Path] = None,
    run_id: str = "",
    attempt_timeout_s: Optional[float] = None,
) -> Tuple[bool, str, int, Optional[int]]:
    """Run bounded repair loop (from wave_loop.py Phase 5 pattern).

    Returns:
        (ok, worker_verdict, retries_used, tokens_spent)
    """
    outcome = _run_bounded_repair(
        driver,
        task,
        sandbox_dir,
        repair_cap,
        arm=arm,
        feedback=feedback,
        rules=rules,
        rule_cache=rule_cache,
        failure_signature_fn=failure_signature_fn,
        attempt_log=attempt_log,
        run_id=run_id,
        defer_winning_log=False,
        attempt_timeout_s=attempt_timeout_s,
    )
    return (
        outcome.ok,
        outcome.worker_verdict,
        outcome.retries_used,
        outcome.tokens_spent,
    )


def run_oracle(
    oracle_path: Path,
    sandbox_dir: Path,
    timeout_s: int = 120,
    oracle_cmd: Optional[str] = None,
) -> bool:
    """Run oracle grading in the sandbox. Returns True if oracle passed.

    Honours `oracle_cmd` when provided, else falls back to default pytest oracle.
    Exceptions while running the oracle propagate so callers record infra_error
    rather than scoring a silent fail.
    """
    uses_default_cmd = (
        not oracle_cmd
        or not oracle_cmd.strip()
        or oracle_cmd.strip() == "python -m pytest oracle -q"
    )
    if not oracle_path.exists() and uses_default_cmd:
        # No oracle: cannot grade.
        return False

    # Make oracle available in sandbox (copy it when present).
    if oracle_path.exists():
        sandbox_oracle = Path(sandbox_dir) / "oracle"
        if sandbox_oracle.exists():
            shutil.rmtree(sandbox_oracle)
        shutil.copytree(oracle_path, sandbox_oracle)

    # Run oracle_cmd in the sandbox.
    # Use PYTHONPATH to ensure sandbox/repo is on Python's path for oracle imports.
    # This is critical for cross-platform compatibility (Windows + Linux pytest discovery).
    sandbox_repo = sandbox_dir / "repo"
    env = os.environ.copy()
    if str(sandbox_repo) not in env.get("PYTHONPATH", ""):
        env["PYTHONPATH"] = str(sandbox_repo)

    argv = _build_oracle_argv(oracle_cmd)
    result = subprocess.run(
        argv,
        cwd=str(sandbox_dir),
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout_s,
        env=env,
    )
    return result.returncode == 0


def execute_task_run(
    driver,
    task: TaskFixture,
    tier: str,
    repeat: int,
    applied_repair_cap: int,
    *,
    arm: str = "S",
    feedback: str = "exitcode",
    rules: str = "none",
    rule_cache_path: Optional[Path] = None,
    attempt_log: Optional[Path] = None,
    run_id: Optional[str] = None,
    attempt_timeout_s: Optional[float] = None,
    spend_tracker: Optional[_SpendTracker] = None,
    outcome_sink: Optional[List[str]] = None,
) -> Result:
    """Execute one (task, tier, repeat, arm) run with bounded repair.

    Args:
        applied_repair_cap: explicit repair cap to apply (overrides policy).
    """
    start_time = time.time()
    effective_run_id = run_id or f"run-{int(start_time * 1000)}"

    try:
        # Get policy-recommended cap for recording (but don't use it).
        caps = driver.probe_capabilities()
        policy = verification_policy(caps)
        policy_repair_cap = policy.get("repair_cap", 1)

        rc_inst = None
        sig_fn = None
        if rules == "cache":
            rc_mod = _load_rule_cache_module()
            sig_fn = rc_mod.failure_signature
            if rule_cache_path is None:
                # Fail closed: a cwd-relative default would read and write a different cache.
                raise ValueError("rule_cache_path is required when rules=cache")
            rc_inst = rc_mod.RuleCache(rule_cache_path)

        # Create isolated sandbox with proper layout (ignore_errors cleanup so an
        # abandoned timed-out worker thread on Windows cannot raise WinError 32).
        sandbox_dir = Path(tempfile.mkdtemp())
        try:
            sandbox_repo_dir = sandbox_dir / "repo"
            sandbox_repo_dir.mkdir()

            # Copy repo into sandbox/repo/ (not flat!).
            # Oracle expects to find code at ../repo relative to oracle/ dir.
            for item in task.repo_path.iterdir():
                if item.is_file():
                    shutil.copy2(item, sandbox_repo_dir / item.name)
                elif item.is_dir() and not item.name.startswith("."):
                    shutil.copytree(item, sandbox_repo_dir / item.name)

            # Run bounded repair loop with APPLIED cap (uniform across tiers).
            # Worker edits go into sandbox/repo/, visible tests run from there.
            repair_out = _run_bounded_repair(
                driver,
                task,
                sandbox_repo_dir,
                applied_repair_cap,
                arm=arm,
                feedback=feedback,
                rules=rules,
                rule_cache=rc_inst,
                failure_signature_fn=sig_fn,
                attempt_log=attempt_log,
                run_id=effective_run_id,
                defer_winning_log=True,
                attempt_timeout_s=attempt_timeout_s,
                spend_tracker=spend_tracker,
                outcome_sink=outcome_sink,
            )

            worker_ok = repair_out.ok
            worker_verdict = repair_out.worker_verdict
            retries = repair_out.retries_used
            tokens = repair_out.tokens_spent

            # Run oracle if worker succeeded.
            oracle_passed = False
            oracle_error_msg = ""
            if worker_ok:
                try:
                    oracle_passed = run_oracle(
                        task.oracle_path,
                        sandbox_dir,
                        oracle_cmd=task.oracle_cmd,
                    )
                    final_outcome = "pass" if oracle_passed else "fail"
                except Exception as exc:
                    oracle_passed = False
                    oracle_error_msg = f"oracle error: {exc}"
                    final_outcome = "infra_error"

                if repair_out.pending_winning_log is not None:
                    winning_row = dict(repair_out.pending_winning_log)
                    winning_row["outcome"] = final_outcome
                    _append_attempt_log(attempt_log, winning_row)
                if outcome_sink is not None:
                    outcome_sink.append(final_outcome)

                if (
                    oracle_passed
                    and rules == "cache"
                    and rc_inst is not None
                    and repair_out.pending_rule_store is not None
                ):
                    first_sig, rule_text = repair_out.pending_rule_store
                    rc_inst.store(first_sig, rule_text, task.task_id)

            duration = time.time() - start_time

            # Determine status and passed flag.
            error_message = ""
            if repair_out.is_infra_error:
                status = "infra_error"
                passed = False
                error_message = worker_verdict
            elif oracle_error_msg:
                status = "infra_error"
                passed = False
                error_message = oracle_error_msg
            elif not worker_ok:
                status = "transient" if "timeout" in worker_verdict.lower() else "refusal"
                passed = False
            elif oracle_passed:
                status = "scored"
                passed = True
            else:
                status = "scored"
                passed = False

            return Result(
                task_id=task.task_id,
                band=task.band,
                tier=tier,
                repeat=repeat,
                arm=arm,
                backend=driver.resolve_model(ROLE_WORKER),
                passed=passed,
                worker_verdict=worker_verdict,
                retries_used=retries,
                tokens_spent=tokens,
                duration_s=duration,
                status=status,
                error_message=error_message,
                policy_repair_cap=policy_repair_cap,
                applied_repair_cap=applied_repair_cap,
            )
        finally:
            shutil.rmtree(sandbox_dir, ignore_errors=True)

    except _RunnerHalt:
        raise
    except Exception as exc:
        duration = time.time() - start_time
        # Try to get policy cap even on error.
        policy_repair_cap = None
        try:
            caps = driver.probe_capabilities()
            policy = verification_policy(caps)
            policy_repair_cap = policy.get("repair_cap", 1)
        except Exception:
            pass

        return Result(
            task_id=task.task_id,
            band=task.band,
            tier=tier,
            repeat=repeat,
            arm=arm,
            backend="",
            passed=False,
            worker_verdict="",
            retries_used=0,
            tokens_spent=None,
            duration_s=duration,
            status="error",
            error_message=str(exc),
            policy_repair_cap=policy_repair_cap,
            applied_repair_cap=applied_repair_cap,
        )


def load_checkpoint(checkpoint_path: Path) -> Dict[Tuple[str, str, int, str], Result]:
    """Load completed results from checkpoint JSONL file.

    Key is (task_id, tier, repeat, arm).
    """
    completed = {}
    if not checkpoint_path.exists():
        return completed

    with open(checkpoint_path, encoding="utf-8") as f:
        for line in f:
            if not line.strip():
                continue
            result_dict = json.loads(line)
            result = Result(**result_dict)
            key = (result.task_id, result.tier, result.repeat, result.arm)
            completed[key] = result

    return completed


def save_result(checkpoint_path: Path, result: Result) -> None:
    """Append one result to the checkpoint file."""
    with open(checkpoint_path, "a", encoding="utf-8") as f:
        f.write(json.dumps(asdict(result)) + "\n")


def _require_api_key(env_name: str) -> str:
    value = os.environ.get(env_name)
    if not value:
        raise RuntimeError(f"No API key found ({env_name} unset)")
    return value


def main(argv: Optional[List[str]] = None):
    parser = argparse.ArgumentParser(
        description="S-arm (seated) dispatcher for seam-discrimination study (with real repair loop)"
    )
    parser.add_argument(
        "--tasks-dir",
        type=Path,
        default=Path("bench/seam_tasks"),
        help="Directory containing task fixtures",
    )
    parser.add_argument(
        "--task-ids",
        type=str,
        default=None,
        help="Comma-separated subset of task IDs to run (e.g. st01,st05)",
    )
    parser.add_argument(
        "--tiers",
        type=str,
        required=True,
        help="Comma-separated tier models from one provider",
    )
    parser.add_argument(
        "--repeats",
        type=int,
        default=3,
        help="Number of repeats per task/tier",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=1,
        help="Number of parallel workers (not yet implemented)",
    )
    parser.add_argument(
        "--checkpoint",
        type=Path,
        default=Path("bench/results/seam-s-checkpoint.jsonl"),
        help="Checkpoint JSONL file (key includes arm)",
    )
    parser.add_argument(
        "--max-runs",
        type=int,
        default=None,
        help="Max total runs (stop after this many)",
    )
    parser.add_argument(
        "--repair-cap",
        type=int,
        default=2,
        help="Repair budget (number of repairs, not total attempts). "
             "Total attempts = 1 (initial) + repair_cap. Default: 2 (3 total attempts max).",
    )
    parser.add_argument(
        "--arm",
        type=str,
        default="S",
        help="Arm label written to result rows and checkpoint key (default: S)",
    )
    parser.add_argument(
        "--feedback",
        choices=["exitcode", "literal"],
        default="exitcode",
        help="Repair prompt feedback mode: exitcode (default) or literal",
    )
    parser.add_argument(
        "--rules",
        choices=["none", "cache"],
        default="none",
        help="Rule cache mode: none (default) or cache",
    )
    parser.add_argument(
        "--rule-cache",
        type=Path,
        default=None,
        help="Path to rule cache file (used when --rules cache)",
    )
    parser.add_argument(
        "--attempt-log",
        type=Path,
        default=None,
        help="Optional JSONL path to append one record per model dispatch",
    )
    parser.add_argument(
        "--spend-stop-usd",
        type=float,
        default=None,
        help="Halt run when cumulative attempt-log cost reaches or exceeds this USD amount",
    )
    parser.add_argument(
        "--price-in-per-m",
        type=float,
        default=1.0,
        help="USD per 1M input tokens for --spend-stop-usd (default: 1)",
    )
    parser.add_argument(
        "--price-out-per-m",
        type=float,
        default=5.0,
        help="USD per 1M output tokens for --spend-stop-usd (default: 5)",
    )
    parser.add_argument(
        "--infra-stop",
        type=int,
        default=3,
        help="Halt run after N consecutive infra_error outcomes (default: 3)",
    )
    parser.add_argument(
        "--attempt-timeout-s",
        type=float,
        default=600.0,
        help="Per-attempt timeout in seconds; over S seconds records timeout and halts (default: 600)",
    )
    parser.add_argument(
        "--api-key-env",
        type=str,
        default=_DEFAULT_KEY_ENV,
        help="Exact environment variable holding the API key; refuses to start when unset (default: BENCH_API_KEY)",
    )

    args = parser.parse_args(argv)

    # Arm definitions (plan f-1c389d65-hardened-pilot-plan.md): the arm label is bound to
    # its flag set so a mislabelled run cannot be written or skipped as a different arm.
    arm_definitions = {
        "S": ("exitcode", "none"),
        "A": ("literal", "none"),
        "D": ("literal", "cache"),
    }
    if args.arm not in arm_definitions:
        parser.error(f"unknown --arm {args.arm!r}; defined arms are S, A, D")
    expected_feedback, expected_rules = arm_definitions[args.arm]
    if (args.feedback, args.rules) != (expected_feedback, expected_rules):
        parser.error(
            f"--arm {args.arm} requires --feedback {expected_feedback} --rules {expected_rules} "
            f"(got --feedback {args.feedback} --rules {args.rules})"
        )

    if args.infra_stop < 1:
        parser.error("--infra-stop must be >= 1")
    if not math.isfinite(args.attempt_timeout_s) or args.attempt_timeout_s <= 0:
        parser.error("--attempt-timeout-s must be a finite number > 0")
    if not math.isfinite(args.price_in_per_m) or args.price_in_per_m < 0:
        parser.error("--price-in-per-m must be a finite number >= 0")
    if not math.isfinite(args.price_out_per_m) or args.price_out_per_m < 0:
        parser.error("--price-out-per-m must be a finite number >= 0")
    if args.spend_stop_usd is not None and (
        not math.isfinite(args.spend_stop_usd) or args.spend_stop_usd < 0
    ):
        parser.error("--spend-stop-usd must be a finite number >= 0")

    # Parse and validate tiers before any call or filesystem write.
    tiers = [t.strip() for t in args.tiers.split(",") if t.strip()]
    if not tiers:
        print("ERROR: --tiers must name at least one known tier", file=sys.stderr)
        sys.exit(EXIT_UNKNOWN_TIER)
    unknown_tiers = [t for t in tiers if t not in TIER_TO_BACKEND]
    if unknown_tiers:
        print(
            f"ERROR: unknown tier id(s): {', '.join(unknown_tiers)}; "
            f"known tiers: {', '.join(sorted(TIER_TO_BACKEND))}",
            file=sys.stderr,
        )
        sys.exit(EXIT_UNKNOWN_TIER)

    if len({TIER_TO_BACKEND[tier] for tier in tiers}) > 1:
        parser.error("--tiers must use one provider per run because --api-key-env selects a single key")

    # Validate exact API key env var before any call; no fallback to any other variable.
    key_env = args.api_key_env
    if key_env != key_env.strip():
        print("ERROR: --api-key-env has surrounding whitespace", file=sys.stderr)
        sys.exit(EXIT_MISSING_API_KEY)
    if not key_env or not os.environ.get(key_env):
        print(
            "ERROR: the environment variable named by --api-key-env is not set",
            file=sys.stderr,
        )
        sys.exit(EXIT_MISSING_API_KEY)

    # Default rule cache lives in the run's output directory (the checkpoint's parent),
    # never in the current working directory.
    if args.rule_cache is None:
        args.rule_cache = args.checkpoint.parent / "rule-cache.jsonl"

    if args.spend_stop_usd is not None and args.attempt_log is None:
        args.attempt_log = args.checkpoint.parent / "attempt-log.jsonl"

    # Ensure checkpoint directory exists.
    args.checkpoint.parent.mkdir(parents=True, exist_ok=True)

    # Load tasks.
    if not args.tasks_dir.exists():
        print(f"ERROR: tasks directory not found: {args.tasks_dir}")
        sys.exit(1)

    task_dirs = sorted([d for d in args.tasks_dir.iterdir() if d.is_dir()])
    if not task_dirs:
        print(f"ERROR: no task directories found in {args.tasks_dir}")
        sys.exit(1)

    tasks = []
    for task_dir in task_dirs:
        try:
            task = load_task(task_dir)
            tasks.append(task)
        except Exception as exc:
            print(f"WARNING: failed to load task {task_dir.name}: {exc}")

    if args.task_ids is not None and args.task_ids.strip():
        wanted_ids = {t.strip() for t in args.task_ids.split(",") if t.strip()}
        tasks = [t for t in tasks if t.task_id in wanted_ids]

    if not tasks:
        print("ERROR: no tasks loaded")
        sys.exit(1)

    # Load checkpoint.
    completed = load_checkpoint(args.checkpoint)
    run_id = f"seam-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}-{os.getpid()}"

    spend_tracker: Optional[_SpendTracker] = None
    if args.spend_stop_usd is not None:
        spend_tracker = _SpendTracker(
            threshold_usd=Decimal(str(args.spend_stop_usd)),
            price_in_per_m=Decimal(str(args.price_in_per_m)),
            price_out_per_m=Decimal(str(args.price_out_per_m)),
            attempt_log_path=args.attempt_log,
        )
        try:
            spend_tracker.check_log_or_halt(
                lambda: _append_attempt_log(
                    args.attempt_log,
                    _make_spend_stop_row(
                        run_id=run_id,
                        task_id=tasks[0].task_id,
                        band=tasks[0].band,
                        arm=args.arm,
                        feedback=args.feedback,
                        rules=args.rules,
                        model_id=tiers[0],
                        attempt_idx=0,
                    ),
                )
            )
        except _RunnerHalt as halt:
            print(f"HALT: {halt}", file=sys.stderr)
            sys.exit(halt.exit_code)

    # Main loop.
    runs_done = 0
    consecutive_infra_errors = 0
    for task in tasks:
        for tier in tiers:
            for repeat in range(1, args.repeats + 1):
                # Check if already done (key includes arm).
                key = (task.task_id, tier, repeat, args.arm)
                if key in completed:
                    print(f"SKIP {task.task_id} {tier} repeat {repeat} arm={args.arm} (already completed)")
                    continue

                # Check max-runs limit.
                if args.max_runs and runs_done >= args.max_runs:
                    print(f"Reached max_runs limit ({args.max_runs})")
                    sys.exit(0)

                # Determine backend from known tier (unknown tiers refused above).
                backend_name = TIER_TO_BACKEND[tier]

                # Build driver config.
                config = {
                    "backend": backend_name,
                    "model": tier,
                    "api_key_env": key_env,
                    "timeout_s": args.attempt_timeout_s,
                }

                # Build driver.
                try:
                    if build_driver is not _DEFAULT_BUILD_DRIVER:
                        driver = build_driver(config)
                    elif backend_name == "anthropic":
                        from anthropic_driver import AnthropicDriver

                        driver = AnthropicDriver(
                            model_map={ROLE_WORKER: tier},
                            timeout_s=args.attempt_timeout_s,
                            api_key_env=key_env,
                        )
                    elif backend_name == "codex":
                        from openai_transport import default_openai_transport

                        driver = build_driver(
                            {
                                "backend": "codex",
                                "model": tier,
                                "timeout_s": args.attempt_timeout_s,
                            }
                        )

                        def _strict_codex_transport(
                            payload: dict,
                            _env: str = key_env,
                            _timeout: float = args.attempt_timeout_s,
                        ) -> dict:
                            return default_openai_transport(
                                payload,
                                timeout_s=_timeout,
                                api_key=_require_api_key(_env),
                            )

                        driver._transport = _strict_codex_transport
                    else:
                        driver = build_driver(config)
                except Exception as exc:
                    print(f"ERROR: failed to build driver for {tier}: {exc}")
                    sys.exit(1)

                # Use UNIFORM repair cap from CLI args (overrides per-tier policy).
                # This ensures fair comparison across tiers: same treatment except for backend.
                applied_repair_cap = args.repair_cap

                # Execute run (with REAL bounded repair loop, uniform cap).
                print(
                    f"RUN {task.task_id} {tier} repeat {repeat} arm={args.arm} "
                    f"(backend={backend_name}, applied_repair_cap={applied_repair_cap})"
                )
                task_outcomes: List[str] = []
                try:
                    result = execute_task_run(
                        driver,
                        task,
                        tier,
                        repeat,
                        applied_repair_cap,
                        arm=args.arm,
                        feedback=args.feedback,
                        rules=args.rules,
                        rule_cache_path=args.rule_cache,
                        attempt_log=args.attempt_log,
                        run_id=run_id,
                        attempt_timeout_s=args.attempt_timeout_s,
                        spend_tracker=spend_tracker,
                        outcome_sink=task_outcomes,
                    )
                except _RunnerHalt as halt:
                    print(f"HALT: {halt}", file=sys.stderr)
                    sys.exit(halt.exit_code)

                # Save result.
                save_result(args.checkpoint, result)
                print(
                    f"  status={result.status} passed={result.passed} "
                    f"retries={result.retries_used} tokens={result.tokens_spent} "
                    f"policy_cap={result.policy_repair_cap} applied_cap={result.applied_repair_cap} "
                    f"duration={result.duration_s:.1f}s"
                )

                for out in task_outcomes:
                    if out == "infra_error":
                        consecutive_infra_errors += 1
                        if consecutive_infra_errors >= args.infra_stop:
                            print(
                                f"HALT: {consecutive_infra_errors} consecutive infra_error outcomes "
                                f"(limit --infra-stop={args.infra_stop})",
                                file=sys.stderr,
                            )
                            sys.exit(EXIT_INFRA_STOP)
                    else:
                        consecutive_infra_errors = 0

                if spend_tracker is not None:
                    try:
                        spend_tracker.check_log_or_halt(
                            lambda _t=task, _m=result.backend or tier, _r=result.retries_used: _append_attempt_log(
                                args.attempt_log,
                                _make_spend_stop_row(
                                    run_id=run_id,
                                    task_id=_t.task_id,
                                    band=_t.band,
                                    arm=args.arm,
                                    feedback=args.feedback,
                                    rules=args.rules,
                                    model_id=_m,
                                    attempt_idx=_r + 1,
                                ),
                            )
                        )
                    except _RunnerHalt as halt:
                        print(f"HALT: {halt}", file=sys.stderr)
                        sys.exit(halt.exit_code)

                runs_done += 1

    print(f"Completed {runs_done} runs. Results in {args.checkpoint}")


if __name__ == "__main__":
    main()
