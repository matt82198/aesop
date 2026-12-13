#!/usr/bin/env python3
"""Offline tests for W2 arms, literal feedback, rule-cache hook, and attempt log.

All model dispatches are monkeypatched at run_seam_s.dispatch_item with a fake;
no network, API calls, or secret environment variables are touched.
"""

import json
import subprocess
import sys
import types
from pathlib import Path
from typing import Dict, List, Optional
from unittest.mock import MagicMock, Mock

import pytest

BENCH_DIR = Path(__file__).resolve().parent
REPO_ROOT = BENCH_DIR.parent
DRIVER_DIR = REPO_ROOT / "driver"

for _p in (str(BENCH_DIR), str(DRIVER_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from agent_driver import DriverCapabilities, ROLE_WORKER  # noqa: E402
from anthropic_driver import AnthropicDriver  # noqa: E402
import run_seam_s  # noqa: E402

_BENCH_KEY_ENV = "BENCH" + "_" + "API" + "_" + "KEY"


@pytest.fixture(autouse=True)
def _default_bench_env(monkeypatch):
    monkeypatch.setenv(_BENCH_KEY_ENV, "stub")


REQUIRED_ATTEMPT_KEYS = {
    "run_id",
    "task_id",
    "band",
    "arm",
    "feedback",
    "rules",
    "model_id",
    "attempt",
    "prompt_bytes",
    "input_tokens",
    "output_tokens",
    "visible_exit",
    "outcome",
    "rule_ids",
    "wall_s",
    "utc_timestamp",
}

EXPECTED_RESULT_KEYS = {
    "task_id",
    "band",
    "tier",
    "repeat",
    "arm",
    "backend",
    "passed",
    "worker_verdict",
    "retries_used",
    "tokens_spent",
    "duration_s",
    "status",
    "error_message",
    "policy_repair_cap",
    "applied_repair_cap",
}


class FakeDriver:
    """Minimal offline AgentDriver double."""

    name = "fake-driver"

    def __init__(
        self,
        model: str = "fake-haiku",
        token_sequence: Optional[List[int]] = None,
    ):
        self.model = model
        self._token_sequence = list(token_sequence) if token_sequence is not None else None
        self._tokens: Optional[int] = None

    def probe_capabilities(self) -> DriverCapabilities:
        return DriverCapabilities(
            name=self.name,
            parallel_dispatch=False,
            worker_filesystem_access=False,
            worker_shell_access=False,
            structured_output=True,
            worktree_isolation=False,
            recommended_verification_tier=1,
            tool_use_accuracy=0.95,
        )

    def resolve_model(self, role: str) -> str:
        return self.model

    def advance_tokens(self) -> None:
        if self._token_sequence:
            self._tokens = self._token_sequence.pop(0)

    def get_tokens_spent(self) -> Optional[int]:
        return self._tokens


def _make_task_dir(
    tasks_root: Path,
    task_id: str = "st_fake",
    band: str = "short",
    oracle_cmd: str = "python -m pytest oracle -q",
    extra_oracle_files: Optional[Dict[str, str]] = None,
) -> Path:
    task_dir = tasks_root / task_id
    repo_dir = task_dir / "repo"
    oracle_dir = task_dir / "oracle"
    repo_dir.mkdir(parents=True, exist_ok=True)
    oracle_dir.mkdir(parents=True, exist_ok=True)

    (repo_dir / "__init__.py").write_text("", encoding="utf-8")
    (repo_dir / "calc.py").write_text(
        "def add(a, b):\n    return a - b\n",
        encoding="utf-8",
    )
    (repo_dir / "test_repro.py").write_text(
        "from calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )
    (oracle_dir / "test_oracle.py").write_text(
        "from calc import add\n\n\ndef test_oracle_add():\n"
        "    assert add(2, 3) == 5\n"
        "    assert add(-1, 1) == 0\n",
        encoding="utf-8",
    )
    if extra_oracle_files:
        for fname, content in extra_oracle_files.items():
            (oracle_dir / fname).write_text(content, encoding="utf-8")

    task_json = {
        "task_id": task_id,
        "band": band,
        "statement": "Fix add(a, b) in calc.py so it returns a + b.",
        "context_files": ["__init__.py", "calc.py", "test_repro.py"],
        "oracle_cmd": oracle_cmd,
        "visible_test_cmd": "python -m pytest test_repro.py -q",
    }
    (task_dir / "task.json").write_text(json.dumps(task_json, indent=2), encoding="utf-8")
    return task_dir


def _read_jsonl(path: Path) -> List[dict]:
    if not path.exists():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _write_fixed_calc(workdir: str) -> None:
    (Path(workdir) / "calc.py").write_text(
        "def add(a, b):\n    return a + b\n",
        encoding="utf-8",
    )


def test_literal_vs_exitcode_feedback(tmp_path, monkeypatch):
    tasks_dir = tmp_path / "tasks"
    _make_task_dir(tasks_dir, task_id="st_fb")

    def _run_mode(mode: str) -> List[str]:
        prompts: List[str] = []
        calls = {"n": 0}

        def fake_dispatch(driver, item, workdir=None):
            prompts.append(item["prompt"])
            calls["n"] += 1
            if calls["n"] == 1:
                return {
                    "route": "driver",
                    "ok": False,
                    "testExit": 1,
                    "filesWritten": ["calc.py"],
                    "error": "test failed with exit 1",
                    "testStdout": "FAILED test_repro.py::test_add - AssertionError: 2 + 3 != -1\n",
                    "testStderr": "STDERR_MARKER_LINE\n",
                }
            _write_fixed_calc(workdir)
            return {
                "route": "driver",
                "ok": True,
                "testExit": 0,
                "filesWritten": ["calc.py"],
                "error": None,
                "testStdout": "1 passed\n",
                "testStderr": "",
            }

        monkeypatch.setattr(run_seam_s, "build_driver", lambda cfg: FakeDriver())
        monkeypatch.setattr(run_seam_s, "dispatch_item", fake_dispatch)
        ckpt = tmp_path / f"ckpt-{mode}.jsonl"
        run_seam_s.main([
            "--tasks-dir", str(tasks_dir),
            "--tiers", "claude-haiku-4-5-20251001",
            "--repeats", "1",
            "--repair-cap", "2",
            "--checkpoint", str(ckpt),
            "--feedback", mode,
            "--arm", "A" if mode == "literal" else "S",
        ])
        return prompts

    literal_prompts = _run_mode("literal")
    exitcode_prompts = _run_mode("exitcode")

    assert len(literal_prompts) == 2
    assert len(exitcode_prompts) == 2

    assert "exit code 1" in literal_prompts[1]
    assert "AssertionError: 2 + 3 != -1" in literal_prompts[1]
    assert "STDERR_MARKER_LINE" in literal_prompts[1]

    assert "Test failed with exit code 1." in exitcode_prompts[1]
    assert "AssertionError: 2 + 3 != -1" not in exitcode_prompts[1]
    assert "STDERR_MARKER_LINE" not in exitcode_prompts[1]


def test_literal_feedback_truncates_to_last_8000_chars_with_marker(tmp_path, monkeypatch):
    tasks_dir = tmp_path / "tasks"
    _make_task_dir(tasks_dir, task_id="st_trunc")
    prompts: List[str] = []
    long_stdout = "EARLY_CUT_PREFIX_" + ("x" * 8500) + "_TAIL_KEPT"

    def fake_dispatch(driver, item, workdir=None):
        prompts.append(item["prompt"])
        if len(prompts) == 1:
            return {
                "route": "driver",
                "ok": False,
                "testExit": 1,
                "filesWritten": ["calc.py"],
                "error": "test failed with exit 1",
                "testStdout": long_stdout,
                "testStderr": "",
            }
        _write_fixed_calc(workdir)
        return {
            "route": "driver",
            "ok": True,
            "testExit": 0,
            "filesWritten": ["calc.py"],
            "error": None,
            "testStdout": "1 passed\n",
            "testStderr": "",
        }

    monkeypatch.setattr(run_seam_s, "build_driver", lambda cfg: FakeDriver())
    monkeypatch.setattr(run_seam_s, "dispatch_item", fake_dispatch)
    ckpt = tmp_path / "ckpt-trunc.jsonl"
    run_seam_s.main([
        "--tasks-dir", str(tasks_dir),
        "--tiers", "claude-haiku-4-5-20251001",
        "--repeats", "1",
        "--repair-cap", "1",
        "--checkpoint", str(ckpt),
        "--feedback", "literal",
        "--arm", "A",
    ])

    assert len(prompts) == 2
    assert "EARLY_CUT_PREFIX_" not in prompts[1]
    assert "_TAIL_KEPT" in prompts[1]
    assert long_stdout[-8000:] in prompts[1]
    assert "truncated" in prompts[1].lower()


def test_arm_label_in_row_and_two_arms_share_checkpoint_without_skip(tmp_path, monkeypatch):
    tasks_dir = tmp_path / "tasks"
    _make_task_dir(tasks_dir, task_id="st_arm")
    ckpt = tmp_path / "shared-ckpt.jsonl"
    dispatch_count = {"n": 0}

    def fake_dispatch(driver, item, workdir=None):
        dispatch_count["n"] += 1
        _write_fixed_calc(workdir)
        return {
            "route": "driver",
            "ok": True,
            "testExit": 0,
            "filesWritten": ["calc.py"],
            "error": None,
            "testStdout": "1 passed\n",
            "testStderr": "",
        }

    monkeypatch.setattr(run_seam_s, "build_driver", lambda cfg: FakeDriver())
    monkeypatch.setattr(run_seam_s, "dispatch_item", fake_dispatch)

    base_args = [
        "--tasks-dir", str(tasks_dir),
        "--tiers", "claude-haiku-4-5-20251001",
        "--repeats", "1",
        "--checkpoint", str(ckpt),
    ]
    run_seam_s.main(base_args + ["--arm", "S"])
    arm_a_args = ["--arm", "A", "--feedback", "literal"]
    run_seam_s.main(base_args + arm_a_args)
    # Repeating arm A should skip because (task, tier, repeat, "A") is already recorded.
    run_seam_s.main(base_args + arm_a_args)

    assert dispatch_count["n"] == 2
    rows = _read_jsonl(ckpt)
    assert len(rows) == 2
    assert [r["arm"] for r in rows] == ["S", "A"]


def test_rules_cache_attempt1_identical_selective_inject_and_store_after_fail_then_green(
    tmp_path, monkeypatch
):
    tasks_dir = tmp_path / "tasks"
    _make_task_dir(tasks_dir, task_id="st_rules")

    # Build a stub rule_cache module matching the brief's fixed API contract.
    store_calls: List[tuple] = []
    lookup_table: Dict[str, List[dict]] = {
        "sig-match": [{"id": "r-pre", "rule_text": "check operator sign"}],
    }

    def fake_failure_signature(exit_code: int, output: str) -> str:
        if "SIG_MATCH_TOKEN" in output:
            return "sig-match"
        return "sig-other"

    class StubRuleCache:
        def __init__(self, path):
            self.path = path

        def lookup(self, signature: str) -> List[dict]:
            return list(lookup_table.get(signature, []))

        def store(self, signature: str, rule_text: str, source_task: str) -> str:
            store_calls.append((signature, rule_text, source_task))
            return f"r-stored-{len(store_calls)}"

    stub_mod = types.ModuleType("rule_cache")
    stub_mod.failure_signature = fake_failure_signature
    stub_mod.RuleCache = StubRuleCache
    monkeypatch.setitem(sys.modules, "rule_cache", stub_mod)
    monkeypatch.setattr(run_seam_s, "build_driver", lambda cfg: FakeDriver())

    cache_path = tmp_path / "rules.jsonl"
    twenty_five_lines = "\n".join(
        [f"LINE_{i:02d} SIG_MATCH_TOKEN" if i == 25 else f"LINE_{i:02d}" for i in range(1, 26)]
    )

    # 1) Baseline rules=none attempt 1 prompt.
    none_prompts: List[str] = []

    def dispatch_pass_immediately(driver, item, workdir=None):
        none_prompts.append(item["prompt"])
        _write_fixed_calc(workdir)
        return {
            "route": "driver",
            "ok": True,
            "testExit": 0,
            "filesWritten": ["calc.py"],
            "error": None,
            "testStdout": "1 passed\n",
            "testStderr": "",
        }

    monkeypatch.setattr(run_seam_s, "dispatch_item", dispatch_pass_immediately)
    run_seam_s.main([
        "--tasks-dir", str(tasks_dir),
        "--tiers", "claude-haiku-4-5-20251001",
        "--repeats", "1",
        "--checkpoint", str(tmp_path / "ckpt-none.jsonl"),
        "--rules", "none",
    ])

    # 2) rules=cache, pass on attempt 1 -> attempt 1 byte-identical, store NOT called.
    cache_immediate_prompts: List[str] = []

    def dispatch_pass_immediately_cache(driver, item, workdir=None):
        cache_immediate_prompts.append(item["prompt"])
        _write_fixed_calc(workdir)
        return {
            "route": "driver",
            "ok": True,
            "testExit": 0,
            "filesWritten": ["calc.py"],
            "error": None,
            "testStdout": "1 passed\n",
            "testStderr": "",
        }

    monkeypatch.setattr(run_seam_s, "dispatch_item", dispatch_pass_immediately_cache)
    run_seam_s.main([
        "--tasks-dir", str(tasks_dir),
        "--tiers", "claude-haiku-4-5-20251001",
        "--repeats", "1",
        "--checkpoint", str(tmp_path / "ckpt-imm.jsonl"),
        "--rules", "cache",
        "--rule-cache", str(cache_path),
        "--arm", "D", "--feedback", "literal",
    ])
    assert cache_immediate_prompts[0] == none_prompts[0]
    assert len(store_calls) == 0

    # 3) rules=cache, fail on matching sig then pass -> injects rule, logs rule_ids, stores rule.
    match_prompts: List[str] = []

    def dispatch_fail_match_then_pass(driver, item, workdir=None):
        match_prompts.append(item["prompt"])
        if len(match_prompts) == 1:
            return {
                "route": "driver",
                "ok": False,
                "testExit": 1,
                "filesWritten": ["calc.py"],
                "error": "test failed with exit 1",
                "testStdout": twenty_five_lines,
                "testStderr": "",
            }
        _write_fixed_calc(workdir)
        return {
            "route": "driver",
            "ok": True,
            "testExit": 0,
            "filesWritten": ["calc.py"],
            "error": None,
            "testStdout": "1 passed\n",
            "testStderr": "",
        }

    attempt_log_match = tmp_path / "attempts-match.jsonl"
    monkeypatch.setattr(run_seam_s, "dispatch_item", dispatch_fail_match_then_pass)
    run_seam_s.main([
        "--tasks-dir", str(tasks_dir),
        "--tiers", "claude-haiku-4-5-20251001",
        "--repeats", "1",
        "--repair-cap", "2",
        "--checkpoint", str(tmp_path / "ckpt-match.jsonl"),
        "--rules", "cache",
        "--rule-cache", str(cache_path),
        "--arm", "D", "--feedback", "literal",
        "--attempt-log", str(attempt_log_match),
    ])

    assert match_prompts[0] == none_prompts[0]
    assert "check operator sign" not in match_prompts[0]
    assert "check operator sign" in match_prompts[1]

    attempt_rows = _read_jsonl(attempt_log_match)
    assert len(attempt_rows) == 2
    assert attempt_rows[0]["rule_ids"] == []
    assert attempt_rows[1]["rule_ids"] == ["r-pre"]

    assert len(store_calls) == 1
    stored_sig, stored_text, stored_task = store_calls[0]
    assert stored_sig == "sig-match"
    assert stored_task == "st_rules"
    assert "calc.py" in stored_text
    assert "LINE_06" in stored_text
    assert "LINE_25" in stored_text
    assert "LINE_01" not in stored_text
    assert "LINE_05" not in stored_text

    # 4) rules=cache, non-matching signature and all attempts fail -> no injection, no store.
    nomatch_prompts: List[str] = []

    def dispatch_fail_nomatch(driver, item, workdir=None):
        nomatch_prompts.append(item["prompt"])
        return {
            "route": "driver",
            "ok": False,
            "testExit": 1,
            "filesWritten": ["calc.py"],
            "error": "test failed with exit 1",
            "testStdout": "DIFFERENT_FAILURE_OUTPUT\n",
            "testStderr": "",
        }

    attempt_log_nomatch = tmp_path / "attempts-nomatch.jsonl"
    monkeypatch.setattr(run_seam_s, "dispatch_item", dispatch_fail_nomatch)
    run_seam_s.main([
        "--tasks-dir", str(tasks_dir),
        "--tiers", "claude-haiku-4-5-20251001",
        "--repeats", "1",
        "--repair-cap", "1",
        "--checkpoint", str(tmp_path / "ckpt-nomatch.jsonl"),
        "--rules", "cache",
        "--rule-cache", str(cache_path),
        "--arm", "D", "--feedback", "literal",
        "--attempt-log", str(attempt_log_nomatch),
    ])

    assert len(nomatch_prompts) == 2
    assert "check operator sign" not in nomatch_prompts[1]
    assert "Learned rules" not in nomatch_prompts[1]
    nomatch_rows = _read_jsonl(attempt_log_nomatch)
    assert [r["rule_ids"] for r in nomatch_rows] == [[], []]
    # Still only the 1 store from the earlier green recovery.
    assert len(store_calls) == 1


def test_repair_cap_zero_single_dispatch(tmp_path, monkeypatch):
    tasks_dir = tmp_path / "tasks"
    _make_task_dir(tasks_dir, task_id="st_cap0")
    calls: List[str] = []

    def fake_dispatch(driver, item, workdir=None):
        calls.append(item["prompt"])
        return {
            "route": "driver",
            "ok": False,
            "testExit": 1,
            "filesWritten": ["calc.py"],
            "error": "test failed with exit 1",
            "testStdout": "FAILED\n",
            "testStderr": "",
        }

    attempt_log = tmp_path / "cap0-attempts.jsonl"
    monkeypatch.setattr(run_seam_s, "build_driver", lambda cfg: FakeDriver())
    monkeypatch.setattr(run_seam_s, "dispatch_item", fake_dispatch)

    run_seam_s.main([
        "--tasks-dir", str(tasks_dir),
        "--tiers", "claude-haiku-4-5-20251001",
        "--repeats", "1",
        "--repair-cap", "0",
        "--checkpoint", str(tmp_path / "ckpt-cap0.jsonl"),
        "--attempt-log", str(attempt_log),
    ])

    assert len(calls) == 1
    rows = _read_jsonl(attempt_log)
    assert len(rows) == 1
    assert rows[0]["attempt"] == 1
    assert rows[0]["outcome"] == "fail"


def test_attempt_log_keys_and_token_diffs(tmp_path, monkeypatch):
    tasks_dir = tmp_path / "tasks"
    _make_task_dir(tasks_dir, task_id="st_log", band="medium")

    driver_with_tokens = FakeDriver(model="fake-haiku", token_sequence=[120, 370, 500])
    calls = {"n": 0}

    def fake_dispatch(driver, item, workdir=None):
        calls["n"] += 1
        driver.advance_tokens()
        if calls["n"] < 3:
            return {
                "route": "driver",
                "ok": False,
                "testExit": 1,
                "filesWritten": ["calc.py"],
                "error": "test failed with exit 1",
                "testStdout": f"fail attempt {calls['n']}\n",
                "testStderr": "",
            }
        _write_fixed_calc(workdir)
        return {
            "route": "driver",
            "ok": True,
            "testExit": 0,
            "filesWritten": ["calc.py"],
            "error": None,
            "testStdout": "1 passed\n",
            "testStderr": "",
        }

    attempt_log = tmp_path / "attempts.jsonl"
    monkeypatch.setattr(run_seam_s, "build_driver", lambda cfg: driver_with_tokens)
    monkeypatch.setattr(run_seam_s, "dispatch_item", fake_dispatch)

    run_seam_s.main([
        "--tasks-dir", str(tasks_dir),
        "--tiers", "claude-haiku-4-5-20251001",
        "--repeats", "1",
        "--repair-cap", "2",
        "--arm", "A",
        "--feedback", "literal",
        "--checkpoint", str(tmp_path / "ckpt-log.jsonl"),
        "--attempt-log", str(attempt_log),
    ])

    rows = _read_jsonl(attempt_log)
    assert len(rows) == 3
    for row in rows:
        assert REQUIRED_ATTEMPT_KEYS.issubset(set(row.keys()))
        assert row["task_id"] == "st_log"
        assert row["band"] == "medium"
        assert row["arm"] == "A"
        assert row["feedback"] == "literal"
        assert row["rules"] == "none"
        assert row["model_id"] == "fake-haiku"
        assert isinstance(row["prompt_bytes"], int) and row["prompt_bytes"] > 0
        assert isinstance(row["wall_s"], (int, float)) and row["wall_s"] >= 0
        assert isinstance(row["utc_timestamp"], str) and row["utc_timestamp"].endswith("Z")

    assert [r["attempt"] for r in rows] == [1, 2, 3]
    # The driver exposes only get_tokens_spent (a TOTAL). The per-attempt delta must
    # land in total_tokens; input/output stay null so a total is never labelled input.
    assert [r["input_tokens"] for r in rows] == [None, None, None]
    assert [r["output_tokens"] for r in rows] == [None, None, None]
    assert [r["total_tokens"] for r in rows] == [120, 250, 130]
    assert [r["visible_exit"] for r in rows] == [1, 1, 0]
    assert [r["outcome"] for r in rows] == ["fail", "fail", "pass"]

    # Unknown token spend -> null in JSON.
    attempt_log_none = tmp_path / "attempts-none.jsonl"
    monkeypatch.setattr(run_seam_s, "build_driver", lambda cfg: FakeDriver(token_sequence=None))

    def fake_dispatch_pass(driver, item, workdir=None):
        _write_fixed_calc(workdir)
        return {
            "route": "driver",
            "ok": True,
            "testExit": 0,
            "filesWritten": ["calc.py"],
            "error": None,
            "testStdout": "1 passed\n",
            "testStderr": "",
        }

    monkeypatch.setattr(run_seam_s, "dispatch_item", fake_dispatch_pass)
    run_seam_s.main([
        "--tasks-dir", str(tasks_dir),
        "--tiers", "claude-haiku-4-5-20251001",
        "--repeats", "1",
        "--checkpoint", str(tmp_path / "ckpt-none-tok.jsonl"),
        "--attempt-log", str(attempt_log_none),
    ])
    none_rows = _read_jsonl(attempt_log_none)
    assert len(none_rows) == 1
    assert none_rows[0]["input_tokens"] is None
    assert none_rows[0]["output_tokens"] is None


def test_driver_and_oracle_exceptions_are_infra_error(tmp_path, monkeypatch):
    # Part A: driver/transport exception during dispatch_item -> infra_error, never fail.
    tasks_a = tmp_path / "tasks_a"
    _make_task_dir(tasks_a, task_id="st_drv_exc")

    def boom_dispatch(driver, item, workdir=None):
        raise RuntimeError("transport 503 service unavailable")

    ckpt_a = tmp_path / "ckpt-a.jsonl"
    log_a = tmp_path / "attempts-a.jsonl"
    monkeypatch.setattr(run_seam_s, "build_driver", lambda cfg: FakeDriver())
    monkeypatch.setattr(run_seam_s, "dispatch_item", boom_dispatch)

    run_seam_s.main([
        "--tasks-dir", str(tasks_a),
        "--tiers", "claude-haiku-4-5-20251001",
        "--repeats", "1",
        "--checkpoint", str(ckpt_a),
        "--attempt-log", str(log_a),
    ])

    a_attempts = _read_jsonl(log_a)
    a_results = _read_jsonl(ckpt_a)
    assert len(a_attempts) == 1
    assert a_attempts[0]["outcome"] == "infra_error"
    assert a_results[0]["status"] == "infra_error"
    assert a_results[0]["passed"] is False

    # Part B: custom oracle_cmd honoured; exception running oracle -> infra_error.
    tasks_b = tmp_path / "tasks_b"
    _make_task_dir(
        tasks_b,
        task_id="st_orc_exc",
        oracle_cmd="nonexistent_oracle_binary_xyz_98765 --check",
    )

    def ok_dispatch(driver, item, workdir=None):
        _write_fixed_calc(workdir)
        return {
            "route": "driver",
            "ok": True,
            "testExit": 0,
            "filesWritten": ["calc.py"],
            "error": None,
            "testStdout": "1 passed\n",
            "testStderr": "",
        }

    ckpt_b = tmp_path / "ckpt-b.jsonl"
    log_b = tmp_path / "attempts-b.jsonl"
    monkeypatch.setattr(run_seam_s, "dispatch_item", ok_dispatch)

    run_seam_s.main([
        "--tasks-dir", str(tasks_b),
        "--tiers", "claude-haiku-4-5-20251001",
        "--repeats", "1",
        "--checkpoint", str(ckpt_b),
        "--attempt-log", str(log_b),
    ])

    b_attempts = _read_jsonl(log_b)
    b_results = _read_jsonl(ckpt_b)
    assert len(b_attempts) == 1
    assert b_attempts[0]["outcome"] == "infra_error"
    assert b_results[0]["status"] == "infra_error"
    assert b_results[0]["passed"] is False

    # Part C: custom oracle_cmd that selects only a passing file while another oracle file fails.
    tasks_c = tmp_path / "tasks_c"
    _make_task_dir(
        tasks_c,
        task_id="st_orc_custom",
        oracle_cmd="python -m pytest oracle/test_custom.py -q",
        extra_oracle_files={
            "test_oracle.py": "def test_should_not_run():\n    assert False\n",
            "test_custom.py": "from calc import add\n\n\ndef test_custom():\n    assert add(10, 5) == 15\n",
        },
    )
    ckpt_c = tmp_path / "ckpt-c.jsonl"
    run_seam_s.main([
        "--tasks-dir", str(tasks_c),
        "--tiers", "claude-haiku-4-5-20251001",
        "--repeats", "1",
        "--checkpoint", str(ckpt_c),
    ])
    c_results = _read_jsonl(ckpt_c)
    assert len(c_results) == 1
    assert c_results[0]["passed"] is True


def test_deleted_or_emptied_visible_test_is_fail(tmp_path, monkeypatch):
    tasks_dir = tmp_path / "tasks"
    task_dir = _make_task_dir(tasks_dir, task_id="st_del")
    task = run_seam_s.load_task(task_dir)

    # Subcase 1: worker fixes calc.py AND deletes test_repro.py, returning exit 5
    # (which untouched run_seam_s.py L204 accepted as success).
    def delete_test_dispatch(driver, item, workdir=None):
        _write_fixed_calc(workdir)
        (Path(workdir) / "test_repro.py").unlink()
        return {
            "route": "driver",
            "ok": False,
            "testExit": 5,
            "filesWritten": ["calc.py"],
            "error": "test failed with exit 5",
            "testStdout": "",
            "testStderr": "",
        }

    monkeypatch.setattr(run_seam_s, "dispatch_item", delete_test_dispatch)
    res = run_seam_s.execute_task_run(
        FakeDriver(),
        task,
        "fake-haiku",
        1,
        applied_repair_cap=0,
    )
    assert res.passed is False
    assert "test_repro.py" in res.worker_verdict

    # Subcase 2: worker empties test_repro.py and returns exit 0 -> still fail & says why.
    def empty_test_dispatch(driver, item, workdir=None):
        _write_fixed_calc(workdir)
        (Path(workdir) / "test_repro.py").write_text("", encoding="utf-8")
        return {
            "route": "driver",
            "ok": True,
            "testExit": 0,
            "filesWritten": ["calc.py", "test_repro.py"],
            "error": None,
            "testStdout": "",
            "testStderr": "",
        }

    ckpt = tmp_path / "ckpt-empty.jsonl"
    attempt_log = tmp_path / "attempts-empty.jsonl"
    monkeypatch.setattr(run_seam_s, "build_driver", lambda cfg: FakeDriver())
    monkeypatch.setattr(run_seam_s, "dispatch_item", empty_test_dispatch)

    run_seam_s.main([
        "--tasks-dir", str(tasks_dir),
        "--tiers", "claude-haiku-4-5-20251001",
        "--repeats", "1",
        "--repair-cap", "0",
        "--checkpoint", str(ckpt),
        "--attempt-log", str(attempt_log),
    ])

    rows = _read_jsonl(ckpt)
    attempts = _read_jsonl(attempt_log)
    assert rows[0]["passed"] is False
    assert "test_repro.py" in rows[0]["worker_verdict"]
    assert attempts[0]["outcome"] == "fail"


def test_defaults_preserve_prompt_and_row_and_lazy_import_and_task_ids(tmp_path, monkeypatch):
    # Ensure rule_cache is not loaded when --rules is at default ("none").
    monkeypatch.delitem(sys.modules, "rule_cache", raising=False)

    tasks_dir = tmp_path / "tasks"
    _make_task_dir(tasks_dir, task_id="st_a")
    dir_b = _make_task_dir(tasks_dir, task_id="st_b")
    task_b = run_seam_s.load_task(dir_b)

    seen_slugs: List[str] = []
    prompts: List[str] = []

    def fake_dispatch(driver, item, workdir=None):
        seen_slugs.append(item["slug"])
        prompts.append(item["prompt"])
        if len(prompts) == 1:
            return {
                "route": "driver",
                "ok": False,
                "testExit": 1,
                "filesWritten": ["calc.py"],
                "error": "test failed with exit 1",
                "testStdout": "SHOULD_NOT_APPEAR_IN_DEFAULT_MODE\n",
                "testStderr": "SHOULD_NOT_APPEAR_STDERR\n",
            }
        _write_fixed_calc(workdir)
        return {
            "route": "driver",
            "ok": True,
            "testExit": 0,
            "filesWritten": ["calc.py"],
            "error": None,
            "testStdout": "1 passed\n",
            "testStderr": "",
        }

    ckpt = tmp_path / "ckpt-defaults.jsonl"
    monkeypatch.setattr(run_seam_s, "build_driver", lambda cfg: FakeDriver())
    monkeypatch.setattr(run_seam_s, "dispatch_item", fake_dispatch)

    run_seam_s.main([
        "--tasks-dir", str(tasks_dir),
        "--task-ids", "st_b",
        "--tiers", "claude-haiku-4-5-20251001",
        "--repeats", "1",
        "--checkpoint", str(ckpt),
    ])

    assert seen_slugs == ["st_b", "st_b"]
    assert "rule_cache" not in sys.modules

    assert prompts[0] == task_b.statement
    expected_repair = (
        f"{task_b.statement}\n\n"
        "Test failed with exit code 1.\n"
        "Error: test failed with exit 1\n"
    )
    assert prompts[1] == expected_repair

    rows = _read_jsonl(ckpt)
    assert len(rows) == 1
    row = rows[0]
    assert set(row.keys()) == EXPECTED_RESULT_KEYS
    assert row["task_id"] == "st_b"
    assert row["arm"] == "S"
    assert row["passed"] is True
    assert row["status"] == "scored"
    assert row["retries_used"] == 1


def test_non_integer_token_attributes_log_null_and_continue(tmp_path, monkeypatch):
    tasks_dir = tmp_path / "tasks"
    task_dir = _make_task_dir(tasks_dir, task_id="st_nonint")
    task = run_seam_s.load_task(task_dir)

    def _copy_repo(dst: Path) -> Path:
        dst.mkdir(parents=True, exist_ok=True)
        for src in task.repo_path.iterdir():
            if src.is_file():
                (dst / src.name).write_bytes(src.read_bytes())
        return dst

    # 1) Unconfigured unittest.mock.Mock driver through run_bounded_repair:
    #    token getters/attributes return Mock instances -> must not raise,
    #    logs null input_tokens/output_tokens, and continues through repair.
    mock_driver = Mock()
    mock_driver.resolve_model.return_value = "fake-haiku"
    mock_driver.probe_capabilities.return_value = FakeDriver().probe_capabilities()

    calls = {"n": 0}

    def two_attempt_dispatch(driver, item, workdir=None):
        calls["n"] += 1
        if calls["n"] == 1:
            return {
                "route": "driver",
                "ok": False,
                "testExit": 1,
                "filesWritten": ["calc.py"],
                "error": "test failed with exit 1",
                "testStdout": "FAILED test_repro.py::test_add\n",
                "testStderr": "",
            }
        _write_fixed_calc(workdir)
        return {
            "route": "driver",
            "ok": True,
            "testExit": 0,
            "filesWritten": ["calc.py"],
            "error": None,
            "testStdout": "1 passed\n",
            "testStderr": "",
        }

    monkeypatch.setattr(run_seam_s, "dispatch_item", two_attempt_dispatch)

    log_a = tmp_path / "attempts-mock-direct.jsonl"
    sandbox_a = _copy_repo(tmp_path / "sandbox_a")
    ok, _verdict, retries, tokens = run_seam_s.run_bounded_repair(
        mock_driver,
        task,
        sandbox_a,
        repair_cap=1,
        attempt_log=log_a,
    )
    assert ok is True
    assert retries == 1
    assert type(tokens) is int and tokens == 0

    raw_a = log_a.read_text(encoding="utf-8")
    assert '"input_tokens": null' in raw_a
    assert '"output_tokens": null' in raw_a
    rows_a = _read_jsonl(log_a)
    assert len(rows_a) == 2
    assert [r["outcome"] for r in rows_a] == ["fail", "pass"]
    assert [r["input_tokens"] for r in rows_a] == [None, None]
    assert [r["output_tokens"] for r in rows_a] == [None, None]

    # 2) Full run_seam_s.main run with the Mock driver (including checkpoint JSONL + oracle).
    calls["n"] = 0
    monkeypatch.setattr(run_seam_s, "build_driver", lambda cfg: mock_driver)
    ckpt_mock = tmp_path / "ckpt-mock.jsonl"
    log_main = tmp_path / "attempts-mock-main.jsonl"
    run_seam_s.main([
        "--tasks-dir", str(tasks_dir),
        "--tiers", "claude-haiku-4-5-20251001",
        "--repeats", "1",
        "--repair-cap", "1",
        "--checkpoint", str(ckpt_mock),
        "--attempt-log", str(log_main),
    ])
    ckpt_rows = _read_jsonl(ckpt_mock)
    assert len(ckpt_rows) == 1
    assert ckpt_rows[0]["passed"] is True
    assert ckpt_rows[0]["status"] == "scored"
    assert ckpt_rows[0]["retries_used"] == 1
    assert type(ckpt_rows[0]["tokens_spent"]) is int

    main_rows = _read_jsonl(log_main)
    assert len(main_rows) == 2
    assert [r["outcome"] for r in main_rows] == ["fail", "pass"]
    assert [r["input_tokens"] for r in main_rows] == [None, None]
    assert [r["output_tokens"] for r in main_rows] == [None, None]

    # 3) bool, MagicMock(spec=int), non-int dispatch_result token fields, and raising getter.
    def pass_once_dispatch(driver, item, workdir=None):
        _write_fixed_calc(workdir)
        return {
            "route": "driver",
            "ok": True,
            "testExit": 0,
            "filesWritten": ["calc.py"],
            "error": None,
            "testStdout": "1 passed\n",
            "testStderr": "",
        }

    monkeypatch.setattr(run_seam_s, "dispatch_item", pass_once_dispatch)

    class BoolTokenDriver(FakeDriver):
        def get_tokens_spent(self):
            return True

    log_bool = tmp_path / "attempts-bool.jsonl"
    ok_b, _v_b, _r_b, tok_b = run_seam_s.run_bounded_repair(
        BoolTokenDriver(),
        task,
        _copy_repo(tmp_path / "sandbox_bool"),
        repair_cap=0,
        attempt_log=log_bool,
    )
    assert ok_b is True
    assert type(tok_b) is int and tok_b == 0
    rows_bool = _read_jsonl(log_bool)
    assert len(rows_bool) == 1
    assert rows_bool[0]["input_tokens"] is None
    assert rows_bool[0]["output_tokens"] is None

    class SpecMockSplitDriver(FakeDriver):
        def get_input_tokens_spent(self):
            return MagicMock(spec=int)

        def get_output_tokens_spent(self):
            return False

    log_spec = tmp_path / "attempts-spec-mock.jsonl"
    ok_s, _v_s, _r_s, tok_s = run_seam_s.run_bounded_repair(
        SpecMockSplitDriver(),
        task,
        _copy_repo(tmp_path / "sandbox_spec"),
        repair_cap=0,
        attempt_log=log_spec,
    )
    assert ok_s is True
    assert type(tok_s) is int and tok_s == 0
    rows_spec = _read_jsonl(log_spec)
    assert len(rows_spec) == 1
    assert rows_spec[0]["input_tokens"] is None
    assert rows_spec[0]["output_tokens"] is None

    class RaisingTokenDriver(FakeDriver):
        def get_tokens_spent(self):
            raise RuntimeError("token meter broken")

    log_raise = tmp_path / "attempts-raise.jsonl"
    ok_r, _v_r, _r_r, tok_r = run_seam_s.run_bounded_repair(
        RaisingTokenDriver(),
        task,
        _copy_repo(tmp_path / "sandbox_raise"),
        repair_cap=0,
        attempt_log=log_raise,
    )
    assert ok_r is True
    assert type(tok_r) is int and tok_r == 0
    rows_raise = _read_jsonl(log_raise)
    assert len(rows_raise) == 1
    assert rows_raise[0]["input_tokens"] is None
    assert rows_raise[0]["output_tokens"] is None

    def bad_result_tokens_dispatch(driver, item, workdir=None):
        _write_fixed_calc(workdir)
        return {
            "route": "driver",
            "ok": True,
            "testExit": 0,
            "filesWritten": ["calc.py"],
            "error": None,
            "testStdout": "1 passed\n",
            "testStderr": "",
            "input_tokens": Mock(),
            "output_tokens": True,
        }

    monkeypatch.setattr(run_seam_s, "dispatch_item", bad_result_tokens_dispatch)
    log_res = tmp_path / "attempts-bad-result-tokens.jsonl"
    ok_d, _v_d, _r_d, _tok_d = run_seam_s.run_bounded_repair(
        FakeDriver(),
        task,
        _copy_repo(tmp_path / "sandbox_res"),
        repair_cap=0,
        attempt_log=log_res,
    )
    assert ok_d is True
    rows_res = _read_jsonl(log_res)
    assert len(rows_res) == 1
    assert rows_res[0]["input_tokens"] is None
    assert rows_res[0]["output_tokens"] is None


def _ok_calc_dispatch(driver, item, workdir=None):
    _write_fixed_calc(workdir)
    return {
        "route": "driver",
        "ok": True,
        "testExit": 0,
        "filesWritten": ["calc.py"],
        "error": None,
        "testStdout": "1 passed\n",
        "testStderr": "",
    }


def test_arm_flags_must_match_arm_definition_before_any_run(tmp_path, monkeypatch, capsys):
    # Arm definitions (plan f-1c389d65-hardened-pilot-plan.md):
    #   S = exitcode feedback, rules none; A = literal feedback, rules none;
    #   D = literal feedback, rules cache. A mismatch must exit non-zero, naming the
    #   expected flags, before any dispatch or checkpoint write.
    tasks_dir = tmp_path / "tasks"
    _make_task_dir(tasks_dir, task_id="st_armchk")
    dispatch_count = {"n": 0}

    def counting_dispatch(driver, item, workdir=None):
        dispatch_count["n"] += 1
        return _ok_calc_dispatch(driver, item, workdir)

    monkeypatch.setattr(run_seam_s, "build_driver", lambda cfg: FakeDriver())
    monkeypatch.setattr(run_seam_s, "dispatch_item", counting_dispatch)

    bad_combos = [
        (["--arm", "A"], "--feedback literal"),
        (["--arm", "A", "--feedback", "literal", "--rules", "cache"], "--rules none"),
        (["--arm", "S", "--feedback", "literal"], "--feedback exitcode"),
        (["--arm", "D", "--feedback", "literal"], "--rules cache"),
        (["--arm", "Z"], "defined arms"),
    ]
    for idx, (flags, expected_hint) in enumerate(bad_combos):
        ckpt = tmp_path / f"ckpt-bad-{idx}.jsonl"
        with pytest.raises(SystemExit) as exc_info:
            run_seam_s.main([
                "--tasks-dir", str(tasks_dir),
                "--tiers", "claude-haiku-4-5-20251001",
                "--repeats", "1",
                "--checkpoint", str(ckpt),
            ] + flags)
        assert exc_info.value.code != 0
        assert expected_hint in capsys.readouterr().err
        assert not ckpt.exists()
    assert dispatch_count["n"] == 0


def test_post_dispatch_exception_still_logs_attempt_row(tmp_path, monkeypatch):
    # A non-dict dispatch result makes result.get() raise after the paid dispatch.
    # The attempt must still leave one row with outcome error and the tokens measured.
    tasks_dir = tmp_path / "tasks"
    _make_task_dir(tasks_dir, task_id="st_nondict")
    driver = FakeDriver(token_sequence=[77])

    def non_dict_dispatch(drv, item, workdir=None):
        drv.advance_tokens()
        return "not-a-dict"

    log = tmp_path / "attempts-nondict.jsonl"
    ckpt = tmp_path / "ckpt-nondict.jsonl"
    monkeypatch.setattr(run_seam_s, "build_driver", lambda cfg: driver)
    monkeypatch.setattr(run_seam_s, "dispatch_item", non_dict_dispatch)

    run_seam_s.main([
        "--tasks-dir", str(tasks_dir),
        "--tiers", "claude-haiku-4-5-20251001",
        "--repeats", "1",
        "--checkpoint", str(ckpt),
        "--attempt-log", str(log),
    ])

    rows = _read_jsonl(log)
    assert len(rows) == 1
    assert rows[0]["outcome"] == "error"
    assert rows[0]["total_tokens"] == 77
    results = _read_jsonl(ckpt)
    assert len(results) == 1
    assert results[0]["status"] == "error"


def test_oracle_timeout_is_infra_error_not_pass_or_fail(tmp_path, monkeypatch):
    # An oracle timeout is an infrastructure failure: the row must be infra_error and
    # must not count as a scored pass or fail.
    tasks_dir = tmp_path / "tasks"
    _make_task_dir(tasks_dir, task_id="st_orc_timeout")

    def timing_out_run(argv, **kwargs):
        raise subprocess.TimeoutExpired(cmd=argv, timeout=kwargs.get("timeout"))

    log = tmp_path / "attempts-orc-timeout.jsonl"
    ckpt = tmp_path / "ckpt-orc-timeout.jsonl"
    monkeypatch.setattr(run_seam_s, "build_driver", lambda cfg: FakeDriver())
    monkeypatch.setattr(run_seam_s, "dispatch_item", _ok_calc_dispatch)
    monkeypatch.setattr(run_seam_s.subprocess, "run", timing_out_run)

    run_seam_s.main([
        "--tasks-dir", str(tasks_dir),
        "--tiers", "claude-haiku-4-5-20251001",
        "--repeats", "1",
        "--checkpoint", str(ckpt),
        "--attempt-log", str(log),
    ])

    results = _read_jsonl(ckpt)
    assert len(results) == 1
    assert results[0]["status"] == "infra_error"
    assert results[0]["passed"] is False
    assert "timed out" in results[0]["error_message"].lower()
    assert [r for r in results if r["status"] == "scored"] == []

    attempts = _read_jsonl(log)
    assert len(attempts) == 1
    assert attempts[0]["outcome"] == "infra_error"


def test_default_rule_cache_path_follows_checkpoint_dir_not_cwd(tmp_path, monkeypatch):
    tasks_dir = tmp_path / "tasks"
    _make_task_dir(tasks_dir, task_id="st_cachepath")
    opened: List[Path] = []

    class RecordingCache:
        def __init__(self, path):
            opened.append(Path(path))

        def lookup(self, signature: str) -> List[dict]:
            return []

        def store(self, signature: str, rule_text: str, source_task: str) -> str:
            return "r-unused"

    stub_mod = types.ModuleType("rule_cache")
    stub_mod.failure_signature = lambda exit_code, output: "sig"
    stub_mod.RuleCache = RecordingCache
    monkeypatch.setitem(sys.modules, "rule_cache", stub_mod)
    monkeypatch.setattr(run_seam_s, "build_driver", lambda cfg: FakeDriver())
    monkeypatch.setattr(run_seam_s, "dispatch_item", _ok_calc_dispatch)

    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    out_dir = tmp_path / "out"

    run_seam_s.main([
        "--tasks-dir", str(tasks_dir),
        "--tiers", "claude-haiku-4-5-20251001",
        "--repeats", "1",
        "--checkpoint", str(out_dir / "ckpt.jsonl"),
        "--rules", "cache",
        "--arm", "D", "--feedback", "literal",
    ])

    assert opened == [out_dir / "rule-cache.jsonl"]


def test_anthropic_seat_logs_split_usage_stop_reason_and_returned_model_id(
    tmp_path, monkeypatch
):
    tasks_dir = tmp_path / "tasks"
    _make_task_dir(tasks_dir, task_id="st_anth_1")
    _make_task_dir(tasks_dir, task_id="st_anth_2")

    responses = [
        # Task 1, attempt 1: writes buggy code -> visible test fails.
        {
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "model": "claude-sonnet-4-5-20250929",
            "stop_reason": "tool_use",
            "content": [
                {
                    "type": "tool_use",
                    "id": "toolu_1",
                    "name": "submit_work",
                    "input": {
                        "files": [
                            {"path": "calc.py", "contents": "def add(a, b):\n    return a - b\n"}
                        ],
                        "summary": "Still broken",
                        "done": False,
                    },
                }
            ],
            "usage": {"input_tokens": 320, "output_tokens": 85},
        },
        # Task 1, attempt 2: fixes calc.py -> visible test and oracle pass.
        {
            "id": "msg_2",
            "type": "message",
            "role": "assistant",
            "model": "claude-sonnet-4-5-20250929",
            "stop_reason": "tool_use",
            "content": [
                {
                    "type": "tool_use",
                    "id": "toolu_2",
                    "name": "submit_work",
                    "input": {
                        "files": [
                            {"path": "calc.py", "contents": "def add(a, b):\n    # fixed\n    return a + b\n"}
                        ],
                        "summary": "Fixed add",
                        "done": True,
                    },
                }
            ],
            "usage": {"input_tokens": 410, "output_tokens": 95},
        },
        # Task 2, attempt 1: API refusal with 0 output tokens.
        {
            "id": "msg_3",
            "type": "message",
            "role": "assistant",
            "model": "claude-sonnet-4-5-20250929",
            "stop_reason": "refusal",
            "content": [],
            "usage": {"input_tokens": 150, "output_tokens": 0},
        },
    ]
    idx = {"i": 0}

    def fake_transport(payload):
        resp = responses[idx["i"]]
        idx["i"] += 1
        return resp

    driver = AnthropicDriver(
        model_map={ROLE_WORKER: "claude-sonnet-5"},
        transport=fake_transport,
    )
    monkeypatch.setattr(run_seam_s, "build_driver", lambda cfg: driver)

    attempt_log = tmp_path / "anth-attempts.jsonl"
    ckpt = tmp_path / "anth-ckpt.jsonl"
    run_seam_s.main([
        "--tasks-dir", str(tasks_dir),
        "--task-ids", "st_anth_1",
        "--tiers", "claude-sonnet-5",
        "--repeats", "1",
        "--repair-cap", "1",
        "--checkpoint", str(ckpt),
        "--attempt-log", str(attempt_log),
    ])
    run_seam_s.main([
        "--tasks-dir", str(tasks_dir),
        "--task-ids", "st_anth_2",
        "--tiers", "claude-sonnet-5",
        "--repeats", "1",
        "--repair-cap", "0",
        "--checkpoint", str(ckpt),
        "--attempt-log", str(attempt_log),
    ])

    rows = _read_jsonl(attempt_log)
    assert len(rows) == 3
    assert [r["model_id"] for r in rows] == [
        "claude-sonnet-5",
        "claude-sonnet-5",
        "claude-sonnet-5",
    ]
    assert [r.get("returned_model_id") for r in rows] == [
        "claude-sonnet-4-5-20250929",
        "claude-sonnet-4-5-20250929",
        "claude-sonnet-4-5-20250929",
    ]
    assert [r.get("stop_reason") for r in rows] == ["tool_use", "tool_use", "refusal"]
    assert [r["input_tokens"] for r in rows] == [320, 410, 150]
    assert [r["output_tokens"] for r in rows] == [85, 95, 0]
    assert all(type(r["input_tokens"]) is int for r in rows)
    assert all(type(r["output_tokens"]) is int for r in rows)
    assert [r["total_tokens"] for r in rows] == [405, 505, 150]
    assert [r["outcome"] for r in rows] == ["fail", "pass", "refusal"]
