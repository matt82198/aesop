"""Control tests for held-out seam benchmark fixtures under bench/seam_heldout.

For every fixture directory under bench/seam_heldout (or HELDOUT_FIXTURES_DIR),
verifies in isolated temp copies:
  (a) hidden oracle fails (non-zero, non-exit-5) on the starting repo;
  (b) every fenced patch in SOLUTION.md has exact hunk header line counts and
      applies cleanly with a strict zero-offset, zero-fuzz unified diff applier,
      making the hidden oracle and visible test pass (exit 0);
  (c) visible reproduction test fails (non-zero, non-exit-5) on the starting repo;
  (d) task.json has the exact keys of st01 plus split="held" and difficulty in
      {"easy", "hard"}, and every declared context_file exists under repo/.

Also fails closed when the fixtures root is missing or contains zero fixtures.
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
HELDOUT_DIR_ENV = "HELDOUT_FIXTURES_DIR"
ST01_TASK_JSON = Path(os.path.join(str(BENCH_DIR), "seam_tasks", "st01", "task.json"))
ORACLE_TIMEOUT_SECONDS = 20

_HUNK_HEADER_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(?: .*)?$")
_FENCE_OPEN_RE = re.compile(r"^```(?:diff|patch)[ \t]*$", re.MULTILINE)
_FENCED_DIFF_RE = re.compile(
    r"^```(?:diff|patch)[ \t]*\n(.*?)\n```[ \t]*$",
    re.MULTILINE | re.DOTALL,
)


def _resolve_heldout_dir() -> Path:
    """Return held-out fixtures directory from HELDOUT_FIXTURES_DIR or default."""
    override = os.environ.get(HELDOUT_DIR_ENV, "").strip()
    if override:
        return Path(os.path.abspath(override))
    return Path(os.path.join(str(BENCH_DIR), "seam_heldout"))


HELDOUT_DIR = _resolve_heldout_dir()


@dataclass(frozen=True)
class ParsedHunk:
    """One parsed unified-diff hunk with declared header numbers and body entries."""

    header_line: str
    old_start: int
    declared_old_count: int
    new_start: int
    declared_new_count: int
    lines: Tuple[Tuple[str, str], ...]
    actual_old_count: int
    actual_new_count: int


@dataclass(frozen=True)
class ParsedFilePatch:
    """Parsed unified-diff hunks targeting a single repo-relative path."""

    old_path: str
    new_path: str
    rel_path: str
    hunks: Tuple[ParsedHunk, ...]


@dataclass(frozen=True)
class SolutionPatchReport:
    """Structured result from parsing and strictly applying SOLUTION.md patches."""

    fenced_patch_count: int
    structure_errors: List[str]
    hunk_header_errors: List[str]
    apply_error: Optional[str]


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
    fenced_patch_count: int
    patch_structure_errors: List[str]
    hunk_header_errors: List[str]
    patch_error: Optional[str]
    oracle_ref_rc: Optional[int]
    oracle_ref_output: str
    visible_ref_rc: Optional[int]
    visible_ref_output: str


def discover_fixtures() -> List[Path]:
    """Return sorted fixture directories under the configured held-out root."""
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


def _extract_diff_blocks(solution_md: Path) -> Tuple[List[str], Optional[str]]:
    """Extract every fenced unified diff/patch block from SOLUTION.md."""
    label = f"{solution_md.parent.name}/{solution_md.name}"
    text = solution_md.read_text(encoding="utf-8").replace("\r\n", "\n")
    open_count = len(_FENCE_OPEN_RE.findall(text))
    if open_count == 0:
        return [], f"No fenced ```diff block found in {label}"
    blocks = _FENCED_DIFF_RE.findall(text)
    if len(blocks) != open_count:
        return [], f"Unclosed or malformed fenced diff block in {label}"
    return blocks, None


def _normalize_diff_path(raw_path: str, preferred_prefix: str) -> str:
    """Strip a/ or b/ (and optional repo/) prefix from a unified diff header path."""
    cleaned = raw_path.split("\t")[0].strip()
    if cleaned.startswith(preferred_prefix):
        cleaned = cleaned[len(preferred_prefix) :]
    elif cleaned.startswith(("a/", "b/")):
        cleaned = cleaned[2:]
    if cleaned.startswith("repo/"):
        cleaned = cleaned[5:]
    return cleaned


def _parse_unified_diff_block(
    diff_text: str,
    label: str,
    block_idx: int,
) -> Tuple[List[ParsedFilePatch], List[str], List[str]]:
    """Strictly parse one fenced unified diff block without count repair or fuzz."""
    lines = diff_text.split("\n")
    total = len(lines)
    idx = 0
    file_patches: List[ParsedFilePatch] = []
    header_errors: List[str] = []
    structure_errors: List[str] = []

    while idx < total:
        line = lines[idx]
        if line.startswith(("diff --git ", "index ")):
            idx += 1
            continue

        if not (
            line.startswith("--- ")
            and idx + 1 < total
            and lines[idx + 1].startswith("+++ ")
        ):
            structure_errors.append(
                f"{label} [block {block_idx} line {idx + 1}]: "
                f"unexpected line outside file header/hunk: {line!r}"
            )
            idx += 1
            continue

        raw_old = line[4:]
        raw_new = lines[idx + 1][4:]
        old_rel = _normalize_diff_path(raw_old, "a/")
        new_rel = _normalize_diff_path(raw_new, "b/")
        if not old_rel or not new_rel or old_rel == "/dev/null" or new_rel == "/dev/null":
            structure_errors.append(
                f"{label} [block {block_idx} line {idx + 1}]: "
                f"unsupported diff header paths {raw_old!r} -> {raw_new!r}"
            )
        elif old_rel != new_rel:
            structure_errors.append(
                f"{label} [block {block_idx} line {idx + 1}]: "
                f"mismatched diff header paths {old_rel!r} vs {new_rel!r}"
            )

        rel_path = new_rel or old_rel
        idx += 2
        file_hunks: List[ParsedHunk] = []

        while idx < total and not lines[idx].startswith(("diff --git ", "--- ")):
            if not lines[idx].startswith("@@"):
                structure_errors.append(
                    f"{label} ({rel_path}): unexpected line before hunk: {lines[idx]!r}"
                )
                idx += 1
                continue

            hdr = lines[idx]
            match = _HUNK_HEADER_RE.match(hdr)
            idx += 1

            entries: List[Tuple[str, str]] = []
            while idx < total and not lines[idx].startswith(("@@", "--- ", "diff --git ")):
                bline = lines[idx]
                if bline.startswith(" "):
                    entries.append(("context", bline[1:]))
                elif bline.startswith("-"):
                    entries.append(("removed", bline[1:]))
                elif bline.startswith("+"):
                    entries.append(("added", bline[1:]))
                elif bline == "\\ No newline at end of file":
                    entries.append(("no_nl", ""))
                else:
                    structure_errors.append(
                        f"{label} ({rel_path}): invalid hunk body line {bline!r} under {hdr!r}"
                    )
                idx += 1

            if match is None:
                header_errors.append(
                    f"{label} ({rel_path}): malformed hunk header {hdr!r}"
                )
                continue

            old_start = int(match.group(1))
            decl_old = int(match.group(2)) if match.group(2) is not None else 1
            new_start = int(match.group(3))
            decl_new = int(match.group(4)) if match.group(4) is not None else 1
            act_old = sum(1 for kind, _ in entries if kind in ("context", "removed"))
            act_new = sum(1 for kind, _ in entries if kind in ("context", "added"))

            if decl_old != act_old or decl_new != act_new:
                header_errors.append(
                    f"{label} ({rel_path}): hunk {hdr!r} declares "
                    f"old={decl_old}, new={decl_new} but body has "
                    f"old={act_old}, new={act_new}"
                )

            file_hunks.append(
                ParsedHunk(
                    header_line=hdr,
                    old_start=old_start,
                    declared_old_count=decl_old,
                    new_start=new_start,
                    declared_new_count=decl_new,
                    lines=tuple(entries),
                    actual_old_count=act_old,
                    actual_new_count=act_new,
                )
            )

        if not file_hunks and not header_errors:
            structure_errors.append(f"{label} ({rel_path}): file diff contains 0 hunks")

        file_patches.append(
            ParsedFilePatch(
                old_path=old_rel,
                new_path=new_rel,
                rel_path=rel_path,
                hunks=tuple(file_hunks),
            )
        )

    return file_patches, header_errors, structure_errors


def _apply_parsed_patches_strict(
    repo_dir: Path,
    file_patches: List[ParsedFilePatch],
    label: str,
) -> Optional[str]:
    """Strictly apply parsed unified-diff hunks with zero offset, zero fuzz, exact counts."""
    if not file_patches:
        return f"No file diff segments parsed from {label}"

    repo_root = Path(os.path.abspath(str(repo_dir)))
    files_changed = 0

    for fpatch in file_patches:
        rel_path = fpatch.rel_path
        rel_obj = Path(rel_path)
        if rel_obj.name == "test_repro.py":
            return f"Reference solution in {label} must not modify test_repro.py"
        if "oracle" in rel_obj.parts:
            return f"Reference solution in {label} must not touch oracle/"

        target = Path(os.path.abspath(os.path.join(str(repo_root), rel_path)))
        if repo_root not in target.parents:
            return f"Diff target escapes repo/: {rel_path}"
        if not target.is_file():
            return f"Diff target does not exist in repo/: {rel_path}"
        if not fpatch.hunks:
            return f"No hunks found for {rel_path} in {label}"

        raw_original = target.read_text(encoding="utf-8").replace("\r\n", "\n")
        had_trailing_nl = raw_original.endswith("\n")
        orig_lines = raw_original.splitlines()
        working_lines = list(orig_lines)
        cursor_old = 0
        line_delta = 0
        result_trailing_nl = had_trailing_nl

        for hunk_idx, hunk in enumerate(fpatch.hunks):
            if (
                hunk.declared_old_count != hunk.actual_old_count
                or hunk.declared_new_count != hunk.actual_new_count
            ):
                return (
                    f"{label} ({rel_path}): hunk {hunk_idx} ({hunk.header_line}) "
                    f"declares old={hunk.declared_old_count}, new={hunk.declared_new_count} "
                    f"but body has old={hunk.actual_old_count}, new={hunk.actual_new_count}"
                )

            old_block = [text for kind, text in hunk.lines if kind in ("context", "removed")]
            new_block = [text for kind, text in hunk.lines if kind in ("context", "added")]
            if old_block == new_block:
                return f"No-op hunk {hunk_idx} for {rel_path} in {label}"

            if hunk.declared_old_count == 0:
                old_idx = hunk.old_start
                expected_new_start = (
                    (1 if hunk.old_start == 0 else hunk.old_start + 1) + line_delta
                )
            else:
                if hunk.old_start < 1:
                    return (
                        f"{label} ({rel_path}): hunk {hunk_idx} invalid "
                        f"old_start={hunk.old_start}"
                    )
                old_idx = hunk.old_start - 1
                expected_new_start = hunk.old_start + line_delta

            if hunk.new_start != expected_new_start:
                return (
                    f"{label} ({rel_path}): hunk {hunk_idx} ({hunk.header_line}) "
                    f"new_start={hunk.new_start} does not match exact expected "
                    f"line {expected_new_start} (offset search forbidden)"
                )

            if old_idx < cursor_old:
                return (
                    f"{label} ({rel_path}): hunk {hunk_idx} ({hunk.header_line}) "
                    f"overlaps or precedes previous hunk"
                )

            old_end = old_idx + hunk.declared_old_count
            if old_end > len(orig_lines):
                return (
                    f"{label} ({rel_path}): hunk {hunk_idx} ({hunk.header_line}) "
                    f"extends past EOF (need lines {hunk.old_start}..{old_end}, "
                    f"file has {len(orig_lines)} lines)"
                )

            actual_slice = orig_lines[old_idx:old_end]
            if actual_slice != old_block:
                mismatch_offset = 0
                for offset, (exp_line, got_line) in enumerate(zip(old_block, actual_slice)):
                    if exp_line != got_line:
                        mismatch_offset = offset
                        break
                return (
                    f"{label} ({rel_path}): hunk {hunk_idx} ({hunk.header_line}) "
                    f"mismatch at file line {hunk.old_start + mismatch_offset}: "
                    f"expected {old_block[mismatch_offset]!r}, "
                    f"found {actual_slice[mismatch_offset]!r}"
                )

            work_idx = old_idx + line_delta
            working_lines[work_idx : work_idx + hunk.declared_old_count] = new_block
            cursor_old = old_end
            line_delta += hunk.declared_new_count - hunk.declared_old_count

            if (
                old_end == len(orig_lines)
                and len(hunk.lines) >= 2
                and hunk.lines[-1][0] == "no_nl"
                and hunk.lines[-2][0] in ("added", "context")
            ):
                result_trailing_nl = False

        updated_text = "\n".join(working_lines)
        if result_trailing_nl and working_lines:
            updated_text += "\n"
        if updated_text == raw_original:
            return f"Applying diff left {rel_path} unchanged"
        target.write_text(updated_text, encoding="utf-8")
        files_changed += 1

    if files_changed <= 0:
        return f"Reference solution {label} modified 0 files"
    return None


def _inspect_and_apply_solution_diff(
    repo_dir: Path,
    solution_md: Path,
) -> SolutionPatchReport:
    """Parse every fenced patch in SOLUTION.md and strictly apply it to repo_dir."""
    label = f"{solution_md.parent.name}/{solution_md.name}"
    blocks, fence_err = _extract_diff_blocks(solution_md)
    if fence_err is not None:
        return SolutionPatchReport(
            fenced_patch_count=0,
            structure_errors=[fence_err],
            hunk_header_errors=[],
            apply_error=fence_err,
        )

    all_structure_errors: List[str] = []
    all_header_errors: List[str] = []
    parsed_blocks: List[List[ParsedFilePatch]] = []

    for block_idx, diff_text in enumerate(blocks):
        file_patches, header_errors, structure_errors = _parse_unified_diff_block(
            diff_text, label, block_idx
        )
        all_structure_errors.extend(structure_errors)
        all_header_errors.extend(header_errors)
        parsed_blocks.append(file_patches)

    if all_structure_errors:
        return SolutionPatchReport(
            fenced_patch_count=len(blocks),
            structure_errors=all_structure_errors,
            hunk_header_errors=all_header_errors,
            apply_error=all_structure_errors[0],
        )
    if all_header_errors:
        return SolutionPatchReport(
            fenced_patch_count=len(blocks),
            structure_errors=[],
            hunk_header_errors=all_header_errors,
            apply_error=all_header_errors[0],
        )

    for file_patches in parsed_blocks:
        apply_err = _apply_parsed_patches_strict(repo_dir, file_patches, label)
        if apply_err is not None:
            return SolutionPatchReport(
                fenced_patch_count=len(blocks),
                structure_errors=[],
                hunk_header_errors=[],
                apply_error=apply_err,
            )

    return SolutionPatchReport(
        fenced_patch_count=len(blocks),
        structure_errors=[],
        hunk_header_errors=[],
        apply_error=None,
    )


def _apply_solution_diff(repo_dir: Path, solution_md: Path) -> Optional[str]:
    """Strictly apply every fenced unified diff in SOLUTION.md to repo_dir."""
    return _inspect_and_apply_solution_diff(repo_dir, solution_md).apply_error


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
    repo_src = Path(os.path.join(str(fixture_dir), "repo"))
    oracle_src = Path(os.path.join(str(fixture_dir), "oracle"))
    solution_md = Path(os.path.join(str(fixture_dir), "SOLUTION.md"))
    task_json_path = Path(os.path.join(str(fixture_dir), "task.json"))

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
            if not isinstance(rel_file, str) or not os.path.isfile(
                os.path.join(str(repo_src), rel_file)
            ):
                missing_context_files.append(str(rel_file))

    raw_oracle_cmd = task_data.get("oracle_cmd")
    raw_visible_cmd = task_data.get("visible_test_cmd")
    oracle_cmd = raw_oracle_cmd if isinstance(raw_oracle_cmd, str) else ""
    visible_test_cmd = raw_visible_cmd if isinstance(raw_visible_cmd, str) else ""

    oracle_start_rc: Optional[int] = None
    oracle_start_output = ""
    visible_start_rc: Optional[int] = None
    visible_start_output = ""
    fenced_patch_count = 0
    patch_structure_errors: List[str] = []
    hunk_header_errors: List[str] = []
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
            # Starting-repo copy for checks (a) and (c).
            buggy_root = Path(os.path.join(tmp_str, "buggy"))
            buggy_repo = Path(os.path.join(str(buggy_root), "repo"))
            buggy_oracle = Path(os.path.join(str(buggy_root), "oracle"))
            shutil.copytree(repo_src, buggy_repo)
            shutil.copytree(oracle_src, buggy_oracle)

            oracle_start_rc, oracle_start_output = _run_cmd(
                oracle_cmd, cwd=buggy_root, repo_dir=buggy_repo
            )
            visible_start_rc, visible_start_output = _run_cmd(
                visible_test_cmd,
                cwd=buggy_repo,
                repo_dir=buggy_repo,
            )

            # Patched-repo copy for check (b) using strict zero-offset applier.
            fixed_root = Path(os.path.join(tmp_str, "fixed"))
            fixed_repo = Path(os.path.join(str(fixed_root), "repo"))
            fixed_oracle = Path(os.path.join(str(fixed_root), "oracle"))
            shutil.copytree(repo_src, fixed_repo)
            shutil.copytree(oracle_src, fixed_oracle)

            if not has_solution_md:
                patch_error = "missing SOLUTION.md"
            else:
                patch_report = _inspect_and_apply_solution_diff(fixed_repo, solution_md)
                fenced_patch_count = patch_report.fenced_patch_count
                patch_structure_errors = patch_report.structure_errors
                hunk_header_errors = patch_report.hunk_header_errors
                patch_error = patch_report.apply_error

            if patch_error is None:
                oracle_ref_rc, oracle_ref_output = _run_cmd(
                    oracle_cmd, cwd=fixed_root, repo_dir=fixed_repo
                )
                visible_ref_rc, visible_ref_output = _run_cmd(
                    visible_test_cmd,
                    cwd=fixed_repo,
                    repo_dir=fixed_repo,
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
        fenced_patch_count=fenced_patch_count,
        patch_structure_errors=patch_structure_errors,
        hunk_header_errors=hunk_header_errors,
        patch_error=patch_error,
        oracle_ref_rc=oracle_ref_rc,
        oracle_ref_output=oracle_ref_output,
        visible_ref_rc=visible_ref_rc,
        visible_ref_output=visible_ref_output,
    )


def _rewrite_first_hunk_header(
    solution_md: Path,
    line_offset: int = 0,
    new_count_delta: int = 0,
) -> None:
    """Mutate the first @@ hunk header in a temp copy of SOLUTION.md."""
    text = solution_md.read_text(encoding="utf-8").replace("\r\n", "\n")
    match = _FENCED_DIFF_RE.search(text)
    if match is None:
        return
    diff_lines = match.group(1).split("\n")
    rebuilt: List[str] = []
    mutated = False
    for line in diff_lines:
        if not mutated and line.startswith("@@"):
            hmatch = _HUNK_HEADER_RE.match(line)
            if hmatch is not None:
                old_start = int(hmatch.group(1)) + line_offset
                old_count = int(hmatch.group(2)) if hmatch.group(2) is not None else 1
                new_start = int(hmatch.group(3)) + line_offset
                new_count = (
                    int(hmatch.group(4)) if hmatch.group(4) is not None else 1
                ) + new_count_delta
                suffix = line[line.index("@@", 2) + 2 :]
                rebuilt.append(
                    f"@@ -{old_start},{old_count} +{new_start},{new_count} @@{suffix}"
                )
                mutated = True
                continue
        rebuilt.append(line)
    new_block = "```diff\n" + "\n".join(rebuilt) + "\n```"
    updated_md = text[: match.start()] + new_block + text[match.end() :]
    solution_md.write_text(updated_md, encoding="utf-8")


def _make_broken_fixture_copy(
    source_fixture: Path,
    tmp_path: Path,
    break_kind: str,
) -> Path:
    """Create a temp copy of source_fixture and inject one controlled defect."""
    dest = Path(os.path.join(str(tmp_path), break_kind, source_fixture.name))
    shutil.copytree(source_fixture, dest)

    if break_kind == "oracle_green_on_start":
        oracle_dir = Path(os.path.join(str(dest), "oracle"))
        oracle_tests = sorted(oracle_dir.glob("test_*.py"))
        for test_file in oracle_tests:
            test_file.write_text(
                "def test_passing_oracle() -> None:\n    assert 1 == 1\n",
                encoding="utf-8",
            )
    elif break_kind == "reference_fails_oracle":
        solution_md = Path(os.path.join(str(dest), "SOLUTION.md"))
        text = solution_md.read_text(encoding="utf-8").replace("\r\n", "\n")
        match = _FENCED_DIFF_RE.search(text)
        if match is not None:
            diff_lines = match.group(1).split("\n")
            rebuilt: List[str] = []
            mutated = False
            for line in diff_lines:
                if line.startswith(("---", "+++")):
                    rebuilt.append(line)
                elif line.startswith("@@"):
                    hmatch = _HUNK_HEADER_RE.match(line)
                    if hmatch is not None:
                        old_start = int(hmatch.group(1))
                        old_count = (
                            int(hmatch.group(2)) if hmatch.group(2) is not None else 1
                        )
                        suffix = line[line.index("@@", 2) + 2 :]
                        count_part = (
                            f",{old_count}" if hmatch.group(2) is not None else ""
                        )
                        rebuilt.append(
                            f"@@ -{old_start}{count_part} +{old_start}{count_part} @@{suffix}"
                        )
                    else:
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
        task_json_path = Path(os.path.join(str(dest), "task.json"))
        data = json.loads(task_json_path.read_text(encoding="utf-8"))
        data.pop("split", None)
        task_json_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    elif break_kind == "corrupt_hunk_count":
        solution_md = Path(os.path.join(str(dest), "SOLUTION.md"))
        _rewrite_first_hunk_header(solution_md, new_count_delta=1)
    elif break_kind == "offset_hunk_line":
        solution_md = Path(os.path.join(str(dest), "SOLUTION.md"))
        _rewrite_first_hunk_header(solution_md, line_offset=1)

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
def test_heldout_solution_patch_strict(
    fixture_dir: Optional[Path],
    tmp_path: Path,
) -> None:
    """Verify every fenced patch in SOLUTION.md has exact hunk counts and applies strictly."""
    assert fixture_dir is not None, (
        f"empty_heldout_dir [zero fixtures]: expected at least one fixture directory "
        f"under {HELDOUT_DIR.name}, found 0"
    )
    name = fixture_dir.name
    label = f"{name}/SOLUTION.md"
    solution_md = Path(os.path.join(str(fixture_dir), "SOLUTION.md"))
    repo_src = Path(os.path.join(str(fixture_dir), "repo"))

    assert solution_md.is_file(), f"{name} [solution patch strict]: missing SOLUTION.md"
    assert repo_src.is_dir(), f"{name} [solution patch strict]: missing repo/ directory"

    blocks, fence_err = _extract_diff_blocks(solution_md)
    assert fence_err is None, f"{name} [solution patch strict]: {fence_err}"
    assert len(blocks) >= 1, (
        f"{name} [solution patch strict]: expected at least one fenced diff block, found 0"
    )

    repo_copy = Path(os.path.join(str(tmp_path), name, "repo"))
    shutil.copytree(repo_src, repo_copy)

    for block_idx, diff_text in enumerate(blocks):
        file_patches, header_errors, structure_errors = _parse_unified_diff_block(
            diff_text, label, block_idx
        )
        assert structure_errors == [], (
            f"{name} [solution patch strict]: malformed unified diff: "
            f"{'; '.join(structure_errors)}"
        )
        assert header_errors == [], (
            f"{name} [solution patch strict]: hunk header line-count mismatch: "
            f"{'; '.join(header_errors)}"
        )
        assert len(file_patches) >= 1, (
            f"{name} [solution patch strict]: block {block_idx} contains 0 file patches"
        )
        for fpatch in file_patches:
            assert len(fpatch.hunks) >= 1, (
                f"{name} [solution patch strict]: {fpatch.rel_path} contains 0 hunks"
            )
            for hunk in fpatch.hunks:
                assert hunk.actual_old_count == hunk.declared_old_count, (
                    f"{name} [solution patch strict]: {fpatch.rel_path} {hunk.header_line} "
                    f"old count mismatch: declared {hunk.declared_old_count}, "
                    f"actual {hunk.actual_old_count}"
                )
                assert hunk.actual_new_count == hunk.declared_new_count, (
                    f"{name} [solution patch strict]: {fpatch.rel_path} {hunk.header_line} "
                    f"new count mismatch: declared {hunk.declared_new_count}, "
                    f"actual {hunk.actual_new_count}"
                )

        apply_err = _apply_parsed_patches_strict(repo_copy, file_patches, label)
        assert apply_err is None, (
            f"{name} [solution patch strict]: strict zero-offset apply failed: {apply_err}"
        )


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

    assert ev.fenced_patch_count >= 1, (
        f"{name} [solution patch strict]: expected at least one fenced diff block in "
        f"SOLUTION.md, found {ev.fenced_patch_count}"
    )
    assert ev.patch_structure_errors == [], (
        f"{name} [solution patch strict]: malformed unified diff in SOLUTION.md: "
        f"{'; '.join(ev.patch_structure_errors)}"
    )
    assert ev.hunk_header_errors == [], (
        f"{name} [solution patch strict]: hunk header line-count mismatch in SOLUTION.md: "
        f"{'; '.join(ev.hunk_header_errors)}"
    )
    assert ev.patch_error is None, (
        f"{name} [oracle green on reference]: failed applying SOLUTION.md diff strictly: "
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
        ("corrupt_hunk_count", "solution patch strict"),
        ("offset_hunk_line", "oracle green on reference"),
    ],
)
def test_heldout_control_rejects_broken_fixture(
    tmp_path: Path,
    break_kind: str,
    expected_control: str,
) -> None:
    """Prove in isolated temp copies that breaking a fixture makes controls fail."""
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

    if break_kind in ("corrupt_hunk_count", "offset_hunk_line"):
        strict_tmp = Path(os.path.join(str(tmp_path), f"strict_{break_kind}"))
        with pytest.raises(AssertionError) as strict_exc:
            test_heldout_solution_patch_strict(broken_dir, strict_tmp)
        assert "solution patch strict" in str(strict_exc.value), (
            f"Expected strict patch failure for {break_kind}, got: {strict_exc.value}"
        )
