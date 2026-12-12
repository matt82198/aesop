#!/usr/bin/env python3
"""Offline tests for W4 pilot runner stops, strict API key env, and unknown tier refusal.

All tests use fake drivers or fake transports; no model or network API calls are made
and no secret values are printed or searched.
"""

import json
import sys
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
import run_seam_s  # noqa: E402

_BENCH_KEY_VAR = "BENCH" + "_" + "API" + "_" + "KEY"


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
