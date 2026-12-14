#!/usr/bin/env python3
"""Offline tests for W4 pilot runner stops, strict API key env, and unknown tier refusal.

All tests use fake drivers or fake transports; no model or network API calls are made
and no secret values are printed or searched.
"""

import json
import sys
import threading
import time
from pathlib import Path
from typing import List, Optional

import pytest

BENCH_DIR = Path(__file__).resolve().parent
REPO_ROOT = BENCH_DIR.parent
DRIVER_DIR = REPO_ROOT / "driver"

for _p in (str(BENCH_DIR), str(DRIVER_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from agent_driver import DriverCapabilities  # noqa: E402
from anthropic_driver import AnthropicDriver  # noqa: E402
from backend_config import build_driver  # noqa: E402
import anthropic_transport  # noqa: E402
import run_seam_s  # noqa: E402

_BENCH_KEY_VAR = "BENCH" + "_" + "API" + "_" + "KEY"
_ANTH_KEY_VAR = "ANTHROPIC" + "_" + "API" + "_" + "KEY"
_OAI_KEY_VAR = "OPENAI" + "_" + "API" + "_" + "KEY"
_CUSTOM_KEY_VAR = "CUSTOM_PILOT" + "_" + "KEY"


class FakeDriver:
    """Minimal offline AgentDriver double."""

    name = "fake-driver"

    def __init__(self, model: str = "claude-haiku-4-5-20251001", tokens: Optional[int] = None):
        self.model = model
        self._tokens = tokens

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

    def get_tokens_spent(self) -> Optional[int]:
        return self._tokens


def _make_task_dir(tasks_root: Path, task_id: str = "st_stop") -> Path:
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
        "from calc import add\n\n\ndef test_oracle_add():\n    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )
    task_json = {
        "task_id": task_id,
        "band": "short",
        "statement": "Fix add(a, b) in calc.py so it returns a + b.",
        "context_files": ["__init__.py", "calc.py", "test_repro.py"],
        "oracle_cmd": "python -m pytest oracle -q",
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


def test_spend_stop_halts_at_threshold_across_existing_and_new_rows(tmp_path, monkeypatch):
    monkeypatch.setenv(_BENCH_KEY_VAR, "stub")
    tasks_dir = tmp_path / "tasks"
    _make_task_dir(tasks_dir, task_id="st_s1")
    _make_task_dir(tasks_dir, task_id="st_s2")

    attempt_log = tmp_path / "attempts.jsonl"
    # Pre-existing row: 200_000 in ($0.20) + 20_000 out ($0.10) = $0.30 at default 1/5 prices.
    prior_row = {
        "run_id": "prior-run",
        "task_id": "st_prior",
        "band": "short",
        "arm": "S",
        "feedback": "exitcode",
        "rules": "none",
        "model_id": "claude-haiku-4-5-20251001",
        "returned_model_id": "claude-haiku-4-5-20251001",
        "stop_reason": "tool_use",
        "attempt": 1,
        "prompt_bytes": 42,
        "input_tokens": 200_000,
        "output_tokens": 20_000,
        "total_tokens": 220_000,
        "visible_exit": 0,
        "outcome": "pass",
        "rule_ids": [],
        "wall_s": 0.1,
        "utc_timestamp": "2026-12-12T00:00:00Z",
    }
    attempt_log.write_text(json.dumps(prior_row) + "\n", encoding="utf-8")

    calls = {"n": 0}

    def fake_dispatch(driver, item, workdir=None):
        calls["n"] += 1
        # Attempt 1 spends $0.10 + $0.10 = $0.20 -> cumulative $0.50 >= $0.50.
        return {
            "route": "driver",
            "ok": False,
            "testExit": 1,
            "filesWritten": ["calc.py"],
            "error": "test failed with exit 1",
            "testStdout": "FAILED\n",
            "testStderr": "",
            "input_tokens": 100_000,
            "output_tokens": 20_000,
        }

    monkeypatch.setattr(run_seam_s, "build_driver", lambda cfg: FakeDriver())
    monkeypatch.setattr(run_seam_s, "dispatch_item", fake_dispatch)

    ckpt = tmp_path / "ckpt.jsonl"
    with pytest.raises(SystemExit) as exc_info:
        run_seam_s.main([
            "--tasks-dir", str(tasks_dir),
            "--tiers", "claude-haiku-4-5-20251001",
            "--repeats", "1",
            "--repair-cap", "2",
            "--checkpoint", str(ckpt),
            "--attempt-log", str(attempt_log),
            "--spend-stop-usd", "0.50",
        ])

    assert exc_info.value.code == 10
    assert calls["n"] == 1
    rows = _read_jsonl(attempt_log)
    assert len(rows) == 3
    assert rows[1]["outcome"] == "fail"
    assert rows[-1]["outcome"] == "spend_stop"


def test_spend_stop_custom_prices(tmp_path, monkeypatch):
    monkeypatch.setenv(_BENCH_KEY_VAR, "stub")
    tasks_dir = tmp_path / "tasks"
    _make_task_dir(tasks_dir, task_id="st_price1")
    _make_task_dir(tasks_dir, task_id="st_price2")

    calls = {"n": 0}

    def fake_dispatch(driver, item, workdir=None):
        calls["n"] += 1
        # At 3/15 per M: 100_000*3/1e6 ($0.30) + 50_000*15/1e6 ($0.75) = $1.05 >= $1.00.
        # At default 1/5 per M: $0.10 + $0.25 = $0.35 < $1.00.
        return {
            "route": "driver",
            "ok": False,
            "testExit": 1,
            "filesWritten": ["calc.py"],
            "error": "test failed with exit 1",
            "testStdout": "FAILED\n",
            "testStderr": "",
            "input_tokens": 100_000,
            "output_tokens": 50_000,
        }

    monkeypatch.setattr(run_seam_s, "build_driver", lambda cfg: FakeDriver())
    monkeypatch.setattr(run_seam_s, "dispatch_item", fake_dispatch)

    attempt_log = tmp_path / "attempts-custom.jsonl"
    ckpt = tmp_path / "ckpt-custom.jsonl"
    with pytest.raises(SystemExit) as exc_info:
        run_seam_s.main([
            "--tasks-dir", str(tasks_dir),
            "--tiers", "claude-haiku-4-5-20251001",
            "--repeats", "1",
            "--repair-cap", "2",
            "--checkpoint", str(ckpt),
            "--attempt-log", str(attempt_log),
            "--spend-stop-usd", "1.00",
            "--price-in-per-m", "3",
            "--price-out-per-m", "15",
        ])

    assert exc_info.value.code == 10
    assert calls["n"] == 1
    rows = _read_jsonl(attempt_log)
    assert rows[-1]["outcome"] == "spend_stop"


def test_spend_stop_fails_closed_on_null_split_tokens(tmp_path, monkeypatch):
    monkeypatch.setenv(_BENCH_KEY_VAR, "stub")
    tasks_dir = tmp_path / "tasks"
    _make_task_dir(tasks_dir, task_id="st_null1")
    _make_task_dir(tasks_dir, task_id="st_null2")

    # Subcase A: attempt produces null split tokens while --spend-stop-usd is active.
    calls_a = {"n": 0}

    def null_token_dispatch(driver, item, workdir=None):
        calls_a["n"] += 1
        return {
            "route": "driver",
            "ok": False,
            "testExit": 1,
            "filesWritten": ["calc.py"],
            "error": "test failed with exit 1",
            "testStdout": "FAILED\n",
            "testStderr": "",
        }

    monkeypatch.setattr(run_seam_s, "build_driver", lambda cfg: FakeDriver(tokens=500))
    monkeypatch.setattr(run_seam_s, "dispatch_item", null_token_dispatch)

    log_a = tmp_path / "attempts-null-a.jsonl"
    with pytest.raises(SystemExit) as exc_a:
        run_seam_s.main([
            "--tasks-dir", str(tasks_dir),
            "--tiers", "claude-haiku-4-5-20251001",
            "--repeats", "1",
            "--repair-cap", "2",
            "--checkpoint", str(tmp_path / "ckpt-null-a.jsonl"),
            "--attempt-log", str(log_a),
            "--spend-stop-usd", "10.0",
        ])

    assert exc_a.value.code == 11
    assert calls_a["n"] == 1
    rows_a = _read_jsonl(log_a)
    assert len(rows_a) == 1
    assert rows_a[0]["outcome"] != "spend_stop"

    # Subcase B: pre-existing row in attempt log has null split tokens -> halts before any call.
    calls_b = {"n": 0}

    def counting_dispatch(driver, item, workdir=None):
        calls_b["n"] += 1
        return null_token_dispatch(driver, item, workdir)

    monkeypatch.setattr(run_seam_s, "dispatch_item", counting_dispatch)
    log_b = tmp_path / "attempts-null-b.jsonl"
    log_b.write_text(
        json.dumps({"input_tokens": None, "output_tokens": 50, "outcome": "pass"}) + "\n",
        encoding="utf-8",
    )
    with pytest.raises(SystemExit) as exc_b:
        run_seam_s.main([
            "--tasks-dir", str(tasks_dir),
            "--tiers", "claude-haiku-4-5-20251001",
            "--repeats", "1",
            "--checkpoint", str(tmp_path / "ckpt-null-b.jsonl"),
            "--attempt-log", str(log_b),
            "--spend-stop-usd", "10.0",
        ])

    assert exc_b.value.code == 11
    assert calls_b["n"] == 0


def test_infra_stop_halts_after_n_consecutive_and_resets_on_non_infra(tmp_path, monkeypatch):
    monkeypatch.setenv(_BENCH_KEY_VAR, "stub")
    tasks_dir = tmp_path / "tasks"
    for i in range(1, 5):
        _make_task_dir(tasks_dir, task_id=f"st_inf{i}")

    # Subcase A: default --infra-stop (3) halts on 3rd consecutive infra_error.
    calls_a = {"n": 0}

    def always_infra(driver, item, workdir=None):
        calls_a["n"] += 1
        raise RuntimeError("transport 503 service unavailable")

    monkeypatch.setattr(run_seam_s, "build_driver", lambda cfg: FakeDriver())
    monkeypatch.setattr(run_seam_s, "dispatch_item", always_infra)

    log_a = tmp_path / "attempts-infra-a.jsonl"
    with pytest.raises(SystemExit) as exc_a:
        run_seam_s.main([
            "--tasks-dir", str(tasks_dir),
            "--tiers", "claude-haiku-4-5-20251001",
            "--repeats", "1",
            "--repair-cap", "0",
            "--checkpoint", str(tmp_path / "ckpt-infra-a.jsonl"),
            "--attempt-log", str(log_a),
        ])

    assert exc_a.value.code == 12
    assert calls_a["n"] == 3
    rows_a = _read_jsonl(log_a)
    assert [r["outcome"] for r in rows_a] == ["infra_error", "infra_error", "infra_error"]

    # Subcase B: --infra-stop 2 resets streak on a non-infra outcome ("fail").
    calls_b = {"n": 0}

    def mixed_outcomes(driver, item, workdir=None):
        calls_b["n"] += 1
        if calls_b["n"] in (1, 3, 4):
            raise RuntimeError("transport 503 service unavailable")
        return {
            "route": "driver",
            "ok": False,
            "testExit": 1,
            "filesWritten": ["calc.py"],
            "error": "test failed with exit 1",
            "testStdout": "FAILED\n",
            "testStderr": "",
        }

    monkeypatch.setattr(run_seam_s, "dispatch_item", mixed_outcomes)
    log_b = tmp_path / "attempts-infra-b.jsonl"
    with pytest.raises(SystemExit) as exc_b:
        run_seam_s.main([
            "--tasks-dir", str(tasks_dir),
            "--tiers", "claude-haiku-4-5-20251001",
            "--repeats", "1",
            "--repair-cap", "0",
            "--checkpoint", str(tmp_path / "ckpt-infra-b.jsonl"),
            "--attempt-log", str(log_b),
            "--infra-stop", "2",
        ])

    assert exc_b.value.code == 12
    assert calls_b["n"] == 4
    rows_b = _read_jsonl(log_b)
    assert [r["outcome"] for r in rows_b] == [
        "infra_error",
        "fail",
        "infra_error",
        "infra_error",
    ]


def test_attempt_timeout_records_timeout_and_halts(tmp_path, monkeypatch):
    monkeypatch.setenv(_BENCH_KEY_VAR, "stub")
    tasks_dir = tmp_path / "tasks"
    _make_task_dir(tasks_dir, task_id="st_to1")
    _make_task_dir(tasks_dir, task_id="st_to2")

    gate = threading.Event()
    calls = {"n": 0}

    def hanging_dispatch(driver, item, workdir=None):
        calls["n"] += 1
        gate.wait(1.5)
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
    monkeypatch.setattr(run_seam_s, "dispatch_item", hanging_dispatch)

    attempt_log = tmp_path / "attempts-timeout.jsonl"
    t0 = time.monotonic()
    try:
        with pytest.raises(SystemExit) as exc_info:
            run_seam_s.main([
                "--tasks-dir", str(tasks_dir),
                "--tiers", "claude-haiku-4-5-20251001",
                "--repeats", "1",
                "--repair-cap", "2",
                "--checkpoint", str(tmp_path / "ckpt-timeout.jsonl"),
                "--attempt-log", str(attempt_log),
                "--attempt-timeout-s", "0.15",
            ])
    finally:
        gate.set()
    elapsed = time.monotonic() - t0

    assert exc_info.value.code == 13
    assert elapsed < 1.2
    assert calls["n"] == 1
    rows = _read_jsonl(attempt_log)
    assert len(rows) == 1
    assert rows[0]["outcome"] == "timeout"


def test_api_key_env_uses_exact_variable_no_fallback_and_refuses_when_unset(
    tmp_path, monkeypatch, capsys
):
    tasks_dir = tmp_path / "tasks"
    _make_task_dir(tasks_dir, task_id="st_key")

    build_calls = {"n": 0}
    dispatch_calls = {"n": 0}

    def spy_build(cfg):
        build_calls["n"] += 1
        return FakeDriver()

    def spy_dispatch(driver, item, workdir=None):
        dispatch_calls["n"] += 1
        return {
            "route": "driver",
            "ok": True,
            "testExit": 0,
            "filesWritten": ["calc.py"],
            "error": None,
        }

    # Subcase A: default BENCH_API_KEY unset while ANTHROPIC_API_KEY and OPENAI_API_KEY are set.
    monkeypatch.delenv(_BENCH_KEY_VAR, raising=False)
    monkeypatch.setenv(_ANTH_KEY_VAR, "v-anth")
    monkeypatch.setenv(_OAI_KEY_VAR, "v-oai")
    monkeypatch.setattr(run_seam_s, "build_driver", spy_build)
    monkeypatch.setattr(run_seam_s, "dispatch_item", spy_dispatch)

    with pytest.raises(SystemExit) as exc_a:
        run_seam_s.main([
            "--tasks-dir", str(tasks_dir),
            "--tiers", "claude-haiku-4-5-20251001",
            "--repeats", "1",
            "--checkpoint", str(tmp_path / "ckpt-key-a.jsonl"),
        ])

    assert exc_a.value.code == 14
    assert capsys.readouterr().err.strip() == "ERROR: the environment variable named by --api-key-env is not set"
    assert build_calls["n"] == 0
    assert dispatch_calls["n"] == 0

    # Subcase B: --api-key-env CUSTOM_PILOT_KEY unset while BENCH_API_KEY and ANTHROPIC_API_KEY set.
    monkeypatch.setenv(_BENCH_KEY_VAR, "v-bench")
    monkeypatch.setenv(_ANTH_KEY_VAR, "v-anth")
    monkeypatch.delenv(_CUSTOM_KEY_VAR, raising=False)

    with pytest.raises(SystemExit) as exc_b:
        run_seam_s.main([
            "--tasks-dir", str(tasks_dir),
            "--tiers", "claude-haiku-4-5-20251001",
            "--repeats", "1",
            "--checkpoint", str(tmp_path / "ckpt-key-b.jsonl"),
            "--api-key-env", _CUSTOM_KEY_VAR,
        ])

    assert exc_b.value.code == 14
    assert build_calls["n"] == 0
    assert dispatch_calls["n"] == 0

    # Subcase C: transport reads ONLY the exact configured var (no fallback) end-to-end.
    monkeypatch.undo()
    monkeypatch.setenv(_CUSTOM_KEY_VAR, "v-cust")
    monkeypatch.setenv(_BENCH_KEY_VAR, "v-bench")
    monkeypatch.setenv(_ANTH_KEY_VAR, "v-anth")

    seen_headers: List[dict] = []

    class _FakeResp:
        def __init__(self, body_bytes: bytes):
            self._body = body_bytes

        def read(self, _n: int = -1) -> bytes:
            return self._body

    class _FakeOpener:
        def open(self, req, timeout=None):
            seen_headers.append({k.lower(): v for k, v in req.header_items()})
            payload = {
                "id": "msg_key",
                "type": "message",
                "role": "assistant",
                "model": "claude-haiku-4-5-20251001",
                "stop_reason": "tool_use",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "toolu_k",
                        "name": "submit_work",
                        "input": {
                            "files": [
                                {"path": "calc.py", "contents": "def add(a, b):\n    return a + b\n"}
                            ],
                            "summary": "Fixed",
                            "done": True,
                        },
                    }
                ],
                "usage": {"input_tokens": 100, "output_tokens": 25},
            }
            return _FakeResp(json.dumps(payload).encode("utf-8"))

    monkeypatch.setattr(
        anthropic_transport.urllib.request,
        "build_opener",
        lambda *args, **kwargs: _FakeOpener(),
    )

    ckpt_c = tmp_path / "ckpt-key-c.jsonl"
    log_c = tmp_path / "attempts-key-c.jsonl"
    run_seam_s.main([
        "--tasks-dir", str(tasks_dir),
        "--tiers", "claude-haiku-4-5-20251001",
        "--repeats", "1",
        "--repair-cap", "0",
        "--checkpoint", str(ckpt_c),
        "--attempt-log", str(log_c),
        "--api-key-env", _CUSTOM_KEY_VAR,
    ])

    assert len(seen_headers) == 1
    assert seen_headers[0]["x-api-key"] == "v-cust"

    # Direct transport check: unsetting _CUSTOM_KEY_VAR must raise RuntimeError (no fallback).
    monkeypatch.delenv(_CUSTOM_KEY_VAR, raising=False)
    strict_transport = anthropic_transport.make_anthropic_transport(api_key_env=_CUSTOM_KEY_VAR)
    with pytest.raises(RuntimeError):
        strict_transport({"model": "claude-haiku-4-5-20251001", "messages": []})


@pytest.mark.parametrize(
    ("tiers", "key_env", "exit_code"),
    [
        pytest.param("claude-sonnet-5,gpt-4o-mini", _CUSTOM_KEY_VAR, 2, id="mixed-providers"),
        pytest.param("claude-sonnet-5", " " + _CUSTOM_KEY_VAR, 14, id="padded-key-name"),
    ],
)
def test_invalid_key_selection_stops_before_dispatch(tmp_path, monkeypatch, tiers, key_env, exit_code):
    tasks_dir = tmp_path / "tasks"
    _make_task_dir(tasks_dir)
    output_dir = tmp_path / "results"
    built = []
    dispatched = []

    def build(config):
        built.append(config["backend"])
        return FakeDriver(model=config["model"])

    def dispatch(driver, item, workdir=None):
        dispatched.append(driver.model)
        return {"route": "driver", "ok": False, "testExit": 1, "filesWritten": []}

    monkeypatch.setenv(_CUSTOM_KEY_VAR, "stub")
    monkeypatch.setattr(run_seam_s, "build_driver", build)
    monkeypatch.setattr(run_seam_s, "dispatch_item", dispatch)
    with pytest.raises(SystemExit) as exc:
        run_seam_s.main([
            "--tasks-dir", str(tasks_dir), "--tiers", tiers, "--api-key-env", key_env,
            "--checkpoint", str(output_dir / "checkpoint.jsonl"),
            "--attempt-log", str(output_dir / "attempts.jsonl"),
            "--repeats", "1", "--repair-cap", "0",
        ])
    assert exc.value.code == exit_code
    assert dispatched == []
    assert built == []
    assert not output_dir.exists()


@pytest.mark.parametrize(
    ("options", "expected_key_env"),
    [({}, _ANTH_KEY_VAR), ({"api_key_env": _CUSTOM_KEY_VAR}, _CUSTOM_KEY_VAR)],
    ids=["default", "configured"],
)
def test_build_anthropic_driver_selects_key_env(options, expected_key_env):
    driver = build_driver({"backend": "anthropic", **options})
    assert driver.api_key_env == expected_key_env


def test_anthropic_driver_rejects_explicit_empty_key_name(monkeypatch):
    monkeypatch.setenv(_ANTH_KEY_VAR, "stub")
    with pytest.raises(ValueError, match="api_key_env"):
        AnthropicDriver(api_key_env="", transport=lambda payload: {})


def test_unknown_tier_refused_before_any_call(tmp_path, monkeypatch):
    monkeypatch.setenv(_BENCH_KEY_VAR, "stub")
    tasks_dir = tmp_path / "tasks"
    _make_task_dir(tasks_dir, task_id="st_tier")

    build_calls = {"n": 0}
    dispatch_calls = {"n": 0}

    def spy_build(cfg):
        build_calls["n"] += 1
        return FakeDriver()

    def spy_dispatch(driver, item, workdir=None):
        dispatch_calls["n"] += 1
        return {"route": "driver", "ok": True, "testExit": 0, "filesWritten": ["calc.py"]}

    monkeypatch.setattr(run_seam_s, "build_driver", spy_build)
    monkeypatch.setattr(run_seam_s, "dispatch_item", spy_dispatch)

    with pytest.raises(SystemExit) as exc_info:
        run_seam_s.main([
            "--tasks-dir", str(tasks_dir),
            "--tiers", "claude-haiku-4-5-20251001,unknown-tier-xyz",
            "--repeats", "1",
            "--checkpoint", str(tmp_path / "ckpt-tier.jsonl"),
        ])

    assert exc_info.value.code == 15
    assert build_calls["n"] == 0
    assert dispatch_calls["n"] == 0


def test_stop_exit_codes_are_distinct_nonzero():
    codes = {
        run_seam_s.EXIT_SPEND_STOP,
        run_seam_s.EXIT_SPEND_NULL_TOKENS,
        run_seam_s.EXIT_INFRA_STOP,
        run_seam_s.EXIT_ATTEMPT_TIMEOUT,
        run_seam_s.EXIT_MISSING_API_KEY,
        run_seam_s.EXIT_UNKNOWN_TIER,
    }
    assert len(codes) == 6
    assert all(isinstance(c, int) and c > 0 and c not in (1, 2) for c in codes)
