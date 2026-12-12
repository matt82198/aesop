"""Control tests for held-out seam benchmark fixtures under bench/seam_heldout.

For every fixture directory under bench/seam_heldout, verifies in isolated temp copies:
  (a) hidden oracle fails (non-zero, non-exit-5) on the starting repo;
  (b) applying the reference solution from SOLUTION.md makes the hidden oracle
      and visible test pass (exit 0);
  (c) visible reproduction test fails (non-zero, non-exit-5) on the starting repo;
  (d) task.json has the exact keys of st01 plus split="held" and difficulty in
      {"easy", "hard"}, and every declared context_file exists under repo/.

Also fails closed when bench/seam_heldout is missing or contains zero fixtures.
"""

from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from typing import Dict, List, Optional, Tuple

import pytest

BENCH_DIR = Path(__file__).resolve().parent
HELDOUT_DIR = BENCH_DIR / "seam_heldout"
ST01_TASK_JSON = BENCH_DIR / "seam_tasks" / "st01" / "task.json"
ORACLE_TIMEOUT_SECONDS = 20


def discover_fixtures() -> List[Path]:
    """Return sorted fixture directories under bench/seam_heldout."""
    if not HELDOUT_DIR.is_dir():
        return []
    return sorted(
        entry
        for entry in HELDOUT_DIR.iterdir()
        if entry.is_dir() and not entry.name.startswith((".", "_"))
    )


def _extract_diff_block(solution_md: Path) -> str:
    """Extract the fenced unified diff block from SOLUTION.md."""
    text = solution_md.read_text(encoding="utf-8").replace("\r\n", "\n")
    match = re.search(r"```diff\n(.*?)\n```", text, re.DOTALL)
    assert match is not None, f"No fenced ```diff block found in {solution_md}"
    return match.group(1)


def _split_diff_segments(diff_text: str) -> List[Tuple[str, List[str]]]:
    """Split unified diff text into (repo_relative_path, segment_lines) pairs."""
    lines = diff_text.split("\n")
    segments: List[Tuple[str, List[str]]] = []
    idx = 0
    total = len(lines)
    while idx < total:
        if (
            lines[idx].startswith("--- ")
            and idx + 1 < total
            and lines[idx + 1].startswith("+++ ")
        ):
            raw_target = lines[idx + 1][4:].split("\t")[0].strip()
            rel_path = raw_target
            if rel_path.startswith(("a/", "b/")):
                rel_path = rel_path[2:]
            if rel_path.startswith("repo/"):
                rel_path = rel_path[5:]
            end = idx + 2
            while end < total and not (
                lines[end].startswith("--- ")
                and end + 1 < total
                and lines[end + 1].startswith("+++ ")
            ):
                end += 1
            segments.append((rel_path, lines[idx + 2 : end]))
            idx = end
        else:
            idx += 1
    return segments


def _parse_hunks(segment_lines: List[str]) -> List[List[Tuple[str, str]]]:
    """Parse @@ hunks from one file's diff lines."""
    hunks: List[List[Tuple[str, str]]] = []
    idx = 0
    total = len(segment_lines)
    while idx < total:
        if segment_lines[idx].startswith("@@"):
            hunk: List[Tuple[str, str]] = []
            idx += 1
            while idx < total and not segment_lines[idx].startswith("@@"):
                line = segment_lines[idx]
                if line.startswith(" "):
                    hunk.append(("context", line[1:]))
                elif line.startswith("-"):
                    hunk.append(("removed", line[1:]))
                elif line.startswith("+"):
                    hunk.append(("added", line[1:]))
                elif line == "":
                    if idx + 1 < total and not segment_lines[idx + 1].startswith("@@"):
                        hunk.append(("context", ""))
                idx += 1
            if hunk:
                hunks.append(hunk)
            continue
        idx += 1
    return hunks


def _apply_solution_diff(repo_dir: Path, solution_md: Path) -> None:
    """Apply the unified diff in SOLUTION.md to repo_dir, failing closed on any mismatch."""
    diff_text = _extract_diff_block(solution_md)
    segments = _split_diff_segments(diff_text)
    assert segments, f"No file diff segments parsed from {solution_md}"

    repo_root = repo_dir.resolve()
    files_changed = 0

    for rel_path, seg_lines in segments:
        rel_obj = Path(rel_path)
        assert rel_obj.name != "test_repro.py", (
            f"Reference solution in {solution_md} must not modify test_repro.py"
        )
        assert "oracle" not in rel_obj.parts, (
            f"Reference solution in {solution_md} must not touch oracle/"
        )
        target = (repo_root / rel_obj).resolve()
        assert repo_root in target.parents, f"Diff target escapes repo/: {rel_path}"
        assert target.is_file(), f"Diff target does not exist in repo/: {rel_path}"

        hunks = _parse_hunks(seg_lines)
        assert hunks, f"No hunks found for {rel_path} in {solution_md}"

        original_text = target.read_text(encoding="utf-8").replace("\r\n", "\n")
        file_lines = original_text.split("\n")

        for hunk_idx, hunk in enumerate(hunks):
            old_block = [text for kind, text in hunk if kind in ("context", "removed")]
            new_block = [text for kind, text in hunk if kind in ("context", "added")]
            assert old_block, f"Empty old_block in hunk {hunk_idx} for {rel_path}"
            assert old_block != new_block, (
                f"No-op hunk {hunk_idx} for {rel_path} in {solution_md}"
            )
            block_len = len(old_block)
            matches = [
                pos
                for pos in range(len(file_lines) - block_len + 1)
                if file_lines[pos : pos + block_len] == old_block
            ]
            assert len(matches) == 1, (
                f"Expected unique match for hunk {hunk_idx} in {rel_path}, "
                f"found {len(matches)} matches"
            )
            pos = matches[0]
            file_lines[pos : pos + block_len] = new_block

        updated_text = "\n".join(file_lines)
        assert updated_text != original_text, f"Applying diff left {rel_path} unchanged"
        target.write_text(updated_text, encoding="utf-8")
        files_changed += 1

    assert files_changed > 0, f"Reference solution {solution_md} modified 0 files"


def _run_cmd(cmd_str: str, cwd: Path, repo_dir: Path) -> subprocess.CompletedProcess:
    """Run a pytest/python test command inside cwd with isolated PYTHONPATH."""
    args = shlex.split(cmd_str)
    assert args, "Empty test command in task.json"
    if args[0] in ("python", "python3"):
        args[0] = sys.executable
    if "pytest" in args and "-p" not in args:
        pytest_pos = args.index("pytest")
        args[pytest_pos + 1 : pytest_pos + 1] = ["-p", "no:cacheprovider"]

    env = os.environ.copy()
    env["PYTHONPATH"] = str(repo_dir)
    env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"

    return subprocess.run(
        args,
        cwd=str(cwd),
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=ORACLE_TIMEOUT_SECONDS,
        env=env,
    )


def _check_task_json(fixture_dir: Path) -> Dict[str, object]:
    """Validate task.json schema against st01 plus held-out metadata keys."""
    st01_data = json.loads(ST01_TASK_JSON.read_text(encoding="utf-8"))
    expected_keys = set(st01_data.keys()) | {"split", "difficulty"}

    task_json_path = fixture_dir / "task.json"
    assert task_json_path.is_file(), f"Missing task.json in {fixture_dir}"
    task_data = json.loads(task_json_path.read_text(encoding="utf-8"))

    actual_keys = set(task_data.keys())
    assert actual_keys == expected_keys, (
        f"{fixture_dir.name}: task.json keys mismatch. "
        f"Missing={sorted(expected_keys - actual_keys)}, "
        f"Extra={sorted(actual_keys - expected_keys)}"
    )
    assert task_data["task_id"] == fixture_dir.name, (
        f"{fixture_dir.name}: task_id {task_data['task_id']!r} != dir name"
    )
    assert task_data["split"] == "held", (
        f"{fixture_dir.name}: expected split='held', got {task_data['split']!r}"
    )
    assert task_data["difficulty"] in ("easy", "hard"), (
        f"{fixture_dir.name}: difficulty must be 'easy' or 'hard', "
        f"got {task_data['difficulty']!r}"
    )
    assert task_data["band"] in ("short", "medium", "long"), (
        f"{fixture_dir.name}: invalid band {task_data['band']!r}"
    )
    assert isinstance(task_data["statement"], str) and task_data["statement"].strip(), (
        f"{fixture_dir.name}: statement must be a non-empty string"
    )
    context_files = task_data["context_files"]
    assert isinstance(context_files, list) and context_files, (
        f"{fixture_dir.name}: context_files must be a non-empty list"
    )
    repo_dir = fixture_dir / "repo"
    for rel_file in context_files:
        assert (repo_dir / rel_file).is_file(), (
            f"{fixture_dir.name}: declared context_file {rel_file!r} missing under repo/"
        )
    assert isinstance(task_data["oracle_cmd"], str) and task_data["oracle_cmd"].strip()
    assert (
        isinstance(task_data["visible_test_cmd"], str)
        and task_data["visible_test_cmd"].strip()
    )
    return task_data


def _verify_fixture(fixture_dir: Path) -> None:
    """Run checks (d), (a), (c), (b) for a single fixture in isolated temp copies."""
    repo_src = fixture_dir / "repo"
    oracle_src = fixture_dir / "oracle"
    solution_md = fixture_dir / "SOLUTION.md"

    assert repo_src.is_dir(), f"{fixture_dir.name}: missing repo/"
    assert oracle_src.is_dir(), f"{fixture_dir.name}: missing oracle/"
    assert solution_md.is_file(), f"{fixture_dir.name}: missing SOLUTION.md"

    task_data = _check_task_json(fixture_dir)
    oracle_cmd = str(task_data["oracle_cmd"])
    visible_cmd = str(task_data["visible_test_cmd"])

    with tempfile.TemporaryDirectory() as tmp_str:
        tmp_base = Path(tmp_str)

        # Starting-repo copy for checks (a) and (c).
        buggy_root = tmp_base / "buggy"
        shutil.copytree(repo_src, buggy_root / "repo")
        shutil.copytree(oracle_src, buggy_root / "oracle")

        # (a) Hidden oracle must fail on starting repo (and not exit 5 no-tests-collected).
        res_oracle_before = _run_cmd(oracle_cmd, cwd=buggy_root, repo_dir=buggy_root / "repo")
        assert res_oracle_before.returncode not in (0, 5), (
            f"{fixture_dir.name}: expected hidden oracle to FAIL on starting repo, "
            f"got rc={res_oracle_before.returncode}\n"
            f"STDOUT:\n{res_oracle_before.stdout}\nSTDERR:\n{res_oracle_before.stderr}"
        )

        # (c) Visible repro test must fail on starting repo (and not exit 5).
        res_vis_before = _run_cmd(
            visible_cmd, cwd=buggy_root / "repo", repo_dir=buggy_root / "repo"
        )
        assert res_vis_before.returncode not in (0, 5), (
            f"{fixture_dir.name}: expected visible test to FAIL on starting repo, "
            f"got rc={res_vis_before.returncode}\n"
            f"STDOUT:\n{res_vis_before.stdout}\nSTDERR:\n{res_vis_before.stderr}"
        )

        # Patched-repo copy for check (b).
        fixed_root = tmp_base / "fixed"
        shutil.copytree(repo_src, fixed_root / "repo")
        shutil.copytree(oracle_src, fixed_root / "oracle")
        _apply_solution_diff(fixed_root / "repo", solution_md)

        # (b) Hidden oracle must pass after applying reference solution.
        res_oracle_after = _run_cmd(oracle_cmd, cwd=fixed_root, repo_dir=fixed_root / "repo")
        assert res_oracle_after.returncode == 0, (
            f"{fixture_dir.name}: expected hidden oracle to PASS after reference solution, "
            f"got rc={res_oracle_after.returncode}\n"
            f"STDOUT:\n{res_oracle_after.stdout}\nSTDERR:\n{res_oracle_after.stderr}"
        )

        # Visible test must also pass after applying reference solution.
        res_vis_after = _run_cmd(
            visible_cmd, cwd=fixed_root / "repo", repo_dir=fixed_root / "repo"
        )
        assert res_vis_after.returncode == 0, (
            f"{fixture_dir.name}: expected visible test to PASS after reference solution, "
            f"got rc={res_vis_after.returncode}\n"
            f"STDOUT:\n{res_vis_after.stdout}\nSTDERR:\n{res_vis_after.stderr}"
        )


_DISCOVERED_FIXTURES = discover_fixtures()


@pytest.fixture(scope="session")
def evaluated_results(request) -> Dict[Path, Optional[Exception]]:
    """Evaluate all selected fixture directories concurrently for fast feedback."""
    selected: List[Path] = []
    seen = set()
    for item in request.session.items:
        callspec = getattr(item, "callspec", None)
        if callspec is not None:
            fixture_dir = callspec.params.get("fixture_dir")
            if isinstance(fixture_dir, Path) and fixture_dir not in seen:
                seen.add(fixture_dir)
                selected.append(fixture_dir)

    if not selected:
        return {}

    outcomes: Dict[Path, Optional[Exception]] = {}
    max_workers = min(12, len(selected))
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        future_map = {pool.submit(_verify_fixture, fdir): fdir for fdir in selected}
        for future in as_completed(future_map):
            fdir = future_map[future]
            try:
                future.result()
                outcomes[fdir] = None
            except Exception as exc:
                outcomes[fdir] = exc
    return outcomes


@pytest.mark.parametrize(
    "fixture_dir",
    _DISCOVERED_FIXTURES if _DISCOVERED_FIXTURES else [None],
    ids=[d.name for d in _DISCOVERED_FIXTURES] if _DISCOVERED_FIXTURES else ["empty_heldout_dir"],
)
def test_heldout_fixture(
    fixture_dir: Optional[Path],
    evaluated_results: Dict[Path, Optional[Exception]],
) -> None:
    """Verify each held-out fixture's schema, red controls, and green reference solution."""
    if fixture_dir is None:
        pytest.fail(f"Expected at least one fixture directory under {HELDOUT_DIR}, found 0")
    error = evaluated_results.get(fixture_dir)
    if error is not None:
        raise error
