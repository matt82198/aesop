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
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from typing import Dict, List, Optional, Set, Tuple

import pytest

BENCH_DIR = Path(__file__).resolve().parent
HELDOUT_DIR = BENCH_DIR / "seam_heldout"
ST01_TASK_JSON = BENCH_DIR / "seam_tasks" / "st01" / "task.json"
ORACLE_TIMEOUT_SECONDS = 20


@dataclass(frozen=True)
class FixtureEvaluation:
    """Structured data returned by evaluate_fixture for test-body assertions."""

    fixture_name: str
    has_repo_dir: bool
    has_oracle_dir: bool
    has_solution_md: bool
    has_task_json: bool
    task_json_error: Optional[str]
    expected_keys: Set[str]
    actual_keys: Set[str]
    task_id: object
    split: object
    difficulty: object
    band: object
    statement: object
    context_files: object
    missing_context_files: List[str]
    oracle_cmd: str
    visible_test_cmd: str
    oracle_start_rc: Optional[int]
    oracle_start_output: str
    visible_start_rc: Optional[int]
    visible_start_output: str
    patch_error: Optional[str]
    oracle_ref_rc: Optional[int]
    oracle_ref_output: str
    visible_ref_rc: Optional[int]
    visible_ref_output: str


def discover_fixtures() -> List[Path]:
    """Return sorted fixture directories under bench/seam_heldout."""
    if not HELDOUT_DIR.is_dir():
        return []
    return sorted(
        entry
        for entry in HELDOUT_DIR.iterdir()
        if entry.is_dir() and not entry.name.startswith((".", "_"))
    )


def _load_expected_task_keys() -> Set[str]:
    """Return required task.json keys derived from st01 plus held-out metadata keys."""
    st01_data = json.loads(ST01_TASK_JSON.read_text(encoding="utf-8"))
    return set(st01_data.keys()) | {"split", "difficulty"}


def _extract_diff_block(solution_md: Path) -> Tuple[Optional[str], Optional[str]]:
    """Extract the fenced unified diff block from SOLUTION.md."""
    text = solution_md.read_text(encoding="utf-8").replace("\r\n", "\n")
    match = re.search(r"```diff\n(.*?)\n```", text, re.DOTALL)
    if match is None:
        label = f"{solution_md.parent.name}/{solution_md.name}"
        return None, f"No fenced ```diff block found in {label}"
    return match.group(1), None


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


def _apply_solution_diff(repo_dir: Path, solution_md: Path) -> Optional[str]:
    """Apply the unified diff in SOLUTION.md to repo_dir.

    Returns None on clean application, or a descriptive error string on any mismatch.
    """
    label = f"{solution_md.parent.name}/{solution_md.name}"
    diff_text, extract_err = _extract_diff_block(solution_md)
    if extract_err is not None or diff_text is None:
        return extract_err or f"No fenced ```diff block found in {label}"

    segments = _split_diff_segments(diff_text)
    if not segments:
        return f"No file diff segments parsed from {label}"

    repo_root = repo_dir.resolve()
    files_changed = 0

    for rel_path, seg_lines in segments:
        rel_obj = Path(rel_path)
        if rel_obj.name == "test_repro.py":
            return f"Reference solution in {label} must not modify test_repro.py"
        if "oracle" in rel_obj.parts:
            return f"Reference solution in {label} must not touch oracle/"
        target = (repo_root / rel_obj).resolve()
        if repo_root not in target.parents:
            return f"Diff target escapes repo/: {rel_path}"
        if not target.is_file():
            return f"Diff target does not exist in repo/: {rel_path}"

        hunks = _parse_hunks(seg_lines)
        if not hunks:
            return f"No hunks found for {rel_path} in {label}"

        original_text = target.read_text(encoding="utf-8").replace("\r\n", "\n")
        file_lines = original_text.split("\n")

        for hunk_idx, hunk in enumerate(hunks):
            old_block = [text for kind, text in hunk if kind in ("context", "removed")]
            new_block = [text for kind, text in hunk if kind in ("context", "added")]
            if not old_block:
                return f"Empty old_block in hunk {hunk_idx} for {rel_path}"
            if old_block == new_block:
                return f"No-op hunk {hunk_idx} for {rel_path} in {label}"
            block_len = len(old_block)
            matches = [
                pos
                for pos in range(len(file_lines) - block_len + 1)
                if file_lines[pos : pos + block_len] == old_block
            ]
            if len(matches) != 1:
                return (
                    f"Expected unique match for hunk {hunk_idx} in {rel_path}, "
                    f"found {len(matches)} matches"
                )
            pos = matches[0]
            file_lines[pos : pos + block_len] = new_block

        updated_text = "\n".join(file_lines)
        if updated_text == original_text:
            return f"Applying diff left {rel_path} unchanged"
        target.write_text(updated_text, encoding="utf-8")
        files_changed += 1

    if files_changed <= 0:
        return f"Reference solution {label} modified 0 files"
    return None


def _run_cmd(cmd_str: str, cwd: Path, repo_dir: Path) -> Tuple[int, str]:
    """Run a pytest/python test command inside cwd with isolated PYTHONPATH."""
    args = shlex.split(cmd_str)
    if not args:
        return -1, "Empty test command in task.json"
    if args[0] in ("python", "python3"):
        args[0] = sys.executable
    if "pytest" in args and "-p" not in args:
        pytest_pos = args.index("pytest")
        args[pytest_pos + 1 : pytest_pos + 1] = ["-p", "no:cacheprovider"]

    env = os.environ.copy()
    env["PYTHONPATH"] = str(repo_dir)
    env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"

    try:
        proc = subprocess.run(
            args,
            cwd=str(cwd),
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=ORACLE_TIMEOUT_SECONDS,
            env=env,
        )
    except subprocess.TimeoutExpired:
        return -9, f"Timed out after {ORACLE_TIMEOUT_SECONDS}s"

    output = f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return proc.returncode, output


def evaluate_fixture(
    fixture_dir: Path,
    expected_keys: Optional[Set[str]] = None,
) -> FixtureEvaluation:
    """Collect schema metadata and isolated subprocess results for one fixture."""
    req_keys = expected_keys if expected_keys is not None else _load_expected_task_keys()
    repo_src = fixture_dir / "repo"
    oracle_src = fixture_dir / "oracle"
    solution_md = fixture_dir / "SOLUTION.md"
    task_json_path = fixture_dir / "task.json"

    has_repo_dir = repo_src.is_dir()
    has_oracle_dir = oracle_src.is_dir()
    has_solution_md = solution_md.is_file()
    has_task_json = task_json_path.is_file()

    task_json_error: Optional[str] = None
    task_data: Dict[str, object] = {}
    if has_task_json:
        try:
            loaded = json.loads(task_json_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                task_data = loaded
            else:
                task_json_error = f"expected JSON object, got {type(loaded).__name__}"
        except (OSError, json.JSONDecodeError) as exc:
            task_json_error = str(exc)

    actual_keys = set(task_data.keys())
    context_files = task_data.get("context_files")
    missing_context_files: List[str] = []
    if has_repo_dir and isinstance(context_files, list):
        for rel_file in context_files:
            if not isinstance(rel_file, str) or not (repo_src / rel_file).is_file():
                missing_context_files.append(str(rel_file))

    raw_oracle_cmd = task_data.get("oracle_cmd")
    raw_visible_cmd = task_data.get("visible_test_cmd")
    oracle_cmd = raw_oracle_cmd if isinstance(raw_oracle_cmd, str) else ""
    visible_test_cmd = raw_visible_cmd if isinstance(raw_visible_cmd, str) else ""

    oracle_start_rc: Optional[int] = None
    oracle_start_output = ""
    visible_start_rc: Optional[int] = None
    visible_start_output = ""
    patch_error: Optional[str] = None
    oracle_ref_rc: Optional[int] = None
    oracle_ref_output = ""
    visible_ref_rc: Optional[int] = None
    visible_ref_output = ""

    if (
        has_repo_dir
        and has_oracle_dir
        and bool(oracle_cmd.strip())
        and bool(visible_test_cmd.strip())
    ):
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp_base = Path(tmp_str)

            # Starting-repo copy for checks (a) and (c).
            buggy_root = tmp_base / "buggy"
            shutil.copytree(repo_src, buggy_root / "repo")
            shutil.copytree(oracle_src, buggy_root / "oracle")

            oracle_start_rc, oracle_start_output = _run_cmd(
                oracle_cmd, cwd=buggy_root, repo_dir=buggy_root / "repo"
            )
            visible_start_rc, visible_start_output = _run_cmd(
                visible_test_cmd,
                cwd=buggy_root / "repo",
                repo_dir=buggy_root / "repo",
            )

            # Patched-repo copy for check (b).
            fixed_root = tmp_base / "fixed"
            shutil.copytree(repo_src, fixed_root / "repo")
            shutil.copytree(oracle_src, fixed_root / "oracle")

            if not has_solution_md:
                patch_error = "missing SOLUTION.md"
            else:
                patch_error = _apply_solution_diff(fixed_root / "repo", solution_md)

            if patch_error is None:
                oracle_ref_rc, oracle_ref_output = _run_cmd(
                    oracle_cmd, cwd=fixed_root, repo_dir=fixed_root / "repo"
                )
                visible_ref_rc, visible_ref_output = _run_cmd(
                    visible_test_cmd,
                    cwd=fixed_root / "repo",
                    repo_dir=fixed_root / "repo",
                )

    return FixtureEvaluation(
        fixture_name=fixture_dir.name,
        has_repo_dir=has_repo_dir,
        has_oracle_dir=has_oracle_dir,
        has_solution_md=has_solution_md,
        has_task_json=has_task_json,
        task_json_error=task_json_error,
        expected_keys=req_keys,
        actual_keys=actual_keys,
        task_id=task_data.get("task_id"),
        split=task_data.get("split"),
        difficulty=task_data.get("difficulty"),
        band=task_data.get("band"),
        statement=task_data.get("statement"),
        context_files=context_files,
        missing_context_files=missing_context_files,
        oracle_cmd=oracle_cmd,
        visible_test_cmd=visible_test_cmd,
        oracle_start_rc=oracle_start_rc,
        oracle_start_output=oracle_start_output,
        visible_start_rc=visible_start_rc,
        visible_start_output=visible_start_output,
        patch_error=patch_error,
        oracle_ref_rc=oracle_ref_rc,
        oracle_ref_output=oracle_ref_output,
        visible_ref_rc=visible_ref_rc,
        visible_ref_output=visible_ref_output,
    )


def _make_broken_fixture_copy(
    source_fixture: Path,
    tmp_path: Path,
    break_kind: str,
) -> Path:
    """Create a temp copy of source_fixture and inject one controlled defect."""
    dest = tmp_path / break_kind / source_fixture.name
    shutil.copytree(source_fixture, dest)

    if break_kind == "oracle_green_on_start":
        oracle_tests = sorted((dest / "oracle").glob("test_*.py"))
        for test_file in oracle_tests:
            test_file.write_text(
                "def test_passing_oracle() -> None:\n    assert 1 == 1\n",
                encoding="utf-8",
            )
    elif break_kind == "reference_fails_oracle":
        solution_md = dest / "SOLUTION.md"
        text = solution_md.read_text(encoding="utf-8").replace("\r\n", "\n")
        match = re.search(r"```diff\n(.*?)\n```", text, re.DOTALL)
        if match is not None:
            diff_lines = match.group(1).split("\n")
            rebuilt: List[str] = []
            mutated = False
            for line in diff_lines:
                if line.startswith(("---", "+++", "@@")):
                    rebuilt.append(line)
                elif line.startswith("+"):
                    continue
                elif line.startswith("-"):
                    code_line = line[1:]
                    if not mutated:
                        rebuilt.append(f"-{code_line}")
                        rebuilt.append(f"+{code_line}  # broken-reference-noop")
                        mutated = True
                    else:
                        rebuilt.append(f" {code_line}")
                else:
                    rebuilt.append(line)
            if not mutated:
                fallback: List[str] = []
                in_hunk = False
                for line in rebuilt:
                    if line.startswith("@@"):
                        in_hunk = True
                        fallback.append(line)
                    elif in_hunk and not mutated and line.startswith(" "):
                        code_line = line[1:]
                        fallback.append(f"-{code_line}")
                        fallback.append(f"+{code_line}  # broken-reference-noop")
                        mutated = True
                    else:
                        fallback.append(line)
                rebuilt = fallback
            new_block = "```diff\n" + "\n".join(rebuilt) + "\n```"
            updated_md = text[: match.start()] + new_block + text[match.end() :]
            solution_md.write_text(updated_md, encoding="utf-8")
    elif break_kind == "missing_split_key":
        task_json_path = dest / "task.json"
        data = json.loads(task_json_path.read_text(encoding="utf-8"))
        data.pop("split", None)
        task_json_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")

    return dest


_DISCOVERED_FIXTURES = discover_fixtures()


@pytest.fixture(scope="session")
def evaluated_results(request) -> Dict[Path, FixtureEvaluation]:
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

    expected_keys = _load_expected_task_keys()
    outcomes: Dict[Path, FixtureEvaluation] = {}
    max_workers = min(12, len(selected))
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        future_map = {
            pool.submit(evaluate_fixture, fdir, expected_keys): fdir for fdir in selected
        }
        for future in as_completed(future_map):
            fdir = future_map[future]
            outcomes[fdir] = future.result()
    return outcomes


@pytest.mark.parametrize(
    "fixture_dir",
    _DISCOVERED_FIXTURES if _DISCOVERED_FIXTURES else [None],
    ids=[d.name for d in _DISCOVERED_FIXTURES] if _DISCOVERED_FIXTURES else ["empty_heldout_dir"],
)
def test_heldout_fixture(
    fixture_dir: Optional[Path],
    evaluated_results: Dict[Path, FixtureEvaluation],
) -> None:
    """Verify each held-out fixture's schema, red controls, and green reference solution."""
    assert fixture_dir is not None, (
        f"empty_heldout_dir [zero fixtures]: expected at least one fixture directory "
        f"under {HELDOUT_DIR.name}, found 0"
    )
    name = fixture_dir.name
    ev = evaluated_results[fixture_dir]

    assert ev.has_repo_dir, f"{name} [fixture structure]: missing repo/ directory"
    assert ev.has_oracle_dir, f"{name} [fixture structure]: missing oracle/ directory"
    assert ev.has_solution_md, f"{name} [fixture structure]: missing SOLUTION.md"
    assert ev.has_task_json, f"{name} [task.json keys]: missing task.json"
    assert ev.task_json_error is None, (
        f"{name} [task.json keys]: failed to parse task.json: {ev.task_json_error}"
    )

    assert ev.actual_keys == ev.expected_keys, (
        f"{name} [task.json keys]: keys mismatch; "
        f"missing={sorted(ev.expected_keys - ev.actual_keys)}, "
        f"extra={sorted(ev.actual_keys - ev.expected_keys)}"
    )
    assert ev.task_id == name, (
        f"{name} [task.json task_id]: expected task_id={name!r}, got {ev.task_id!r}"
    )
    assert ev.split == "held", (
        f"{name} [split value]: expected split='held', got {ev.split!r}"
    )
    assert ev.difficulty in ("easy", "hard"), (
        f"{name} [difficulty value]: expected difficulty in {{'easy', 'hard'}}, "
        f"got {ev.difficulty!r}"
    )
    assert ev.band in ("short", "medium", "long"), (
        f"{name} [task.json band]: invalid band {ev.band!r}"
    )
    assert isinstance(ev.statement, str) and bool(ev.statement.strip()), (
        f"{name} [task.json statement]: statement must be a non-empty string"
    )
    assert isinstance(ev.context_files, list) and len(ev.context_files) > 0, (
        f"{name} [task.json context_files]: context_files must be a non-empty list"
    )
    assert ev.missing_context_files == [], (
        f"{name} [task.json context_files]: declared context_files missing under repo/: "
        f"{ev.missing_context_files}"
    )
    assert bool(ev.oracle_cmd.strip()), (
        f"{name} [task.json commands]: oracle_cmd must be a non-empty string"
    )
    assert bool(ev.visible_test_cmd.strip()), (
        f"{name} [task.json commands]: visible_test_cmd must be a non-empty string"
    )

    assert ev.oracle_start_rc is not None and ev.oracle_start_rc not in (0, 5), (
        f"{name} [oracle red on start]: expected hidden oracle to FAIL (non-0, non-5) "
        f"on starting repo, got rc={ev.oracle_start_rc}\n{ev.oracle_start_output}"
    )
    assert ev.visible_start_rc is not None and ev.visible_start_rc not in (0, 5), (
        f"{name} [visible test red on start]: expected visible test to FAIL (non-0, non-5) "
        f"on starting repo, got rc={ev.visible_start_rc}\n{ev.visible_start_output}"
    )

    assert ev.patch_error is None, (
        f"{name} [oracle green on reference]: failed applying SOLUTION.md diff: "
        f"{ev.patch_error}"
    )
    assert ev.oracle_ref_rc == 0, (
        f"{name} [oracle green on reference]: expected hidden oracle to PASS (rc=0) "
        f"after reference solution, got rc={ev.oracle_ref_rc}\n{ev.oracle_ref_output}"
    )
    assert ev.visible_ref_rc == 0, (
        f"{name} [visible test green on reference]: expected visible test to PASS (rc=0) "
        f"after reference solution, got rc={ev.visible_ref_rc}\n{ev.visible_ref_output}"
    )


@pytest.mark.parametrize(
    ("break_kind", "expected_control"),
    [
        ("oracle_green_on_start", "oracle red on start"),
        ("reference_fails_oracle", "oracle green on reference"),
        ("missing_split_key", "task.json keys"),
    ],
)
def test_heldout_control_rejects_broken_fixture(
    tmp_path: Path,
    break_kind: str,
    expected_control: str,
) -> None:
    """Prove in isolated temp copies that breaking a fixture makes test_heldout_fixture fail."""
    assert len(_DISCOVERED_FIXTURES) > 0, (
        f"empty_heldout_dir [zero fixtures]: expected at least one fixture directory "
        f"under {HELDOUT_DIR.name}, found 0"
    )
    broken_dir = _make_broken_fixture_copy(_DISCOVERED_FIXTURES[0], tmp_path, break_kind)
    ev = evaluate_fixture(broken_dir)

    with pytest.raises(AssertionError) as exc_info:
        test_heldout_fixture(broken_dir, {broken_dir: ev})

    failure_text = str(exc_info.value)
    assert broken_dir.name in failure_text, (
        f"Expected fixture name {broken_dir.name!r} in failure message for {break_kind}, "
        f"got: {failure_text}"
    )
    assert expected_control in failure_text, (
        f"Expected control {expected_control!r} in failure message for {break_kind}, "
        f"got: {failure_text}"
    )
