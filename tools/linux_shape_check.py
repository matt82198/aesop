#!/usr/bin/env python3
"""
Linux shape checker -- detect platform-specific failures via WSL before push.
INDEX: Linux shape check (cross-platform test runner via WSL; ignores non-userland docker-desktop WSL utility VMs when probing distros)

Runs shell, Node, and workflow tests under WSL to catch platform-specific failures
locally before pushing (e.g., isolated-home USERPROFILE assumption, shell test failures
on Ubuntu).

Trigger rules:
  - If commit range touches: *.sh, hooks/*, tools/run_shell_tests.sh, .github/workflows/*.yml
    run: steps, or tests/**/*.test.mjs
  - Then: run owning test suites under WSL with timeout
  - Shell: wsl bash -lc 'cd <wsl-path> && bash tools/run_shell_tests.sh' (or hooks/pre-push-policy.sh --test)
  - Node: wsl bash -lc '... node --import ./tests/helpers/isolated-env.mjs --test <files>' + USERPROFILE unset

Exit contract:
  - Range without shell/node changes -> exit 0 (skipped)
  - Non-Windows host -> run_native_leg runs the suites natively; WSL is never probed
  - Windows, WSL probe error (wsl_status WSL_ERROR) -> exit 1 (fail closed)
  - With changes + WSL unavailable -> print NOTICE + exit 0 (CI remains gate)
  - With changes + WSL unavailable + AESOP_REQUIRE_LINUX_SHAPE=1 -> exit 1
  - With changes + WSL available + suite fails -> exit 1 (with Linux output)
  - Mocked/test invocation: honesty on success/failure

CLI:
  python tools/linux_shape_check.py [--range <base>..HEAD] [--require-wsl]
    --range: commit range to check (default: origin/main...HEAD, the branch's own change
             since its merge-base with origin/main)
    --require-wsl: fail closed if WSL unavailable (AESOP_REQUIRE_LINUX_SHAPE override)

Usage in hook:
  python tools/linux_shape_check.py --range <commit-range>

Design detail (moved here from the tools/CLAUDE.md entry):
  - Detection: commits touching shell/workflow/Node files. Native leg
    (run_native_leg) on a non-Windows host, where WSL is never probed; WSL leg on Windows
    (wsl_status tri-state; NOTICE skip when absent or no distro; probe error exits 1).
    Catches Windows-only CI reds (isolated-home USERPROFILE, Ubuntu shell failures).
  - Changed files: `git -c core.quotePath=false diff --name-only --no-renames -z`, split on NUL.
    --no-renames lists BOTH sides of a rename (a deleted covered path still counts); -z keeps
    non-ASCII, space and newline names intact. The pre-push coverage probe in
    hooks/pre-push-policy.sh (linux_shape_range_covered) calls get_changed_files, so the
    probe and the gate share one listing.
  - --range is repeatable: each range is evaluated; the changed-file union is checked. An
    empty value, a newline-joined value, or an unevaluable range raises RangeError (exit 1,
    never an empty file list). An unevaluable range is usually an orphan branch with no
    history in common with origin/main; the message says to rebase it onto origin/main.
  - The default range (no --range) is origin/main...HEAD (DEFAULT_RANGE): three dots, so only
    the branch's own changes are listed. Main-only additions made after the fork are not in the
    list; the WSL tree (a copy of HEAD) lacks them, so they must not count. An explicit
    --range keeps its exact meaning (origin/main..HEAD stays two-dot when passed).
  - Receipt part `linux-shape` (requires_wsl) is skipped when WSL is absent or has no
    distro; a probe error fails closed.
  - WSL shell cap: SHELL_SUITE_WSL_TIMEOUT_S (300 s); a timeout names the hung test.
  - Both legs build their suite through one shared builder (tripwired_argv), so Node and
    Shell suites run through test_isolation_tripwire.py as package.json test:node and
    test:sh do; a tripwire profile-drift finding fails the leg.
  - Tests: tests/test_linux_shape_check.py, tests/test_linux_shape_multi_range.py,
    tests/test_linux_shape_native_leg.py, tests/test_pre_push_linux_shape_main.sh.
"""

import argparse
import os
import re
import shlex
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path
from typing import List, Tuple


def get_repo_root() -> Path:
    """Resolve repo root via git rev-parse or AESOP_ROOT."""
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            capture_output=True,
            timeout=5,
        )
        if result.returncode == 0:
            return Path(result.stdout.decode('utf-8', errors='replace').strip())
    except Exception:
        pass
    # Fallback to AESOP_ROOT env var or current directory
    return Path(os.environ.get("AESOP_ROOT", "."))


WSL_OK = "ok"                  # a distro is listed and `wsl -e true` exits 0
WSL_ABSENT = "absent"          # wsl.exe is not installed on this machine
WSL_NO_DISTRO = "no-distro"    # wsl.exe runs but lists no distribution (expected on a box without one)
WSL_ERROR = "error"            # WSL claims to be there but the probe itself failed: fail closed


_NON_USERLAND_WSL_DISTROS = frozenset({"docker-desktop", "docker-desktop-data"})


def _looks_like_distro_name(line: str) -> bool:
    # Distro names never contain whitespace; the "no installed distributions" message does.
    # Docker Desktop's internal WSL2 utility VMs (docker-desktop, docker-desktop-data) lack
    # bash/python/node and are not userland Linux distributions.
    return (
        bool(line)
        and not any(ch.isspace() for ch in line)
        and line.lower() not in _NON_USERLAND_WSL_DISTROS
    )


def wsl_status() -> str:
    """Tri-state WSL probe: returns WSL_OK, WSL_ABSENT, WSL_NO_DISTRO or WSL_ERROR.

    (a) wsl.exe -l -q: missing binary -> absent; non-zero exit or any exception -> error;
        no distro name in the UTF-16LE output -> no-distro.
    (b) wsl.exe -e true: a listed distro that cannot run it -> error; exit 0 -> ok.
    """
    try:
        result = subprocess.run(["wsl.exe", "-l", "-q"], capture_output=True, timeout=5)
    except FileNotFoundError:
        return WSL_ABSENT
    except Exception:
        return WSL_ERROR
    if result.returncode != 0:
        return WSL_ERROR
    # wsl.exe -l -q returns UTF-16LE (with BOM), not UTF-8: strip BOM and NULs
    output_text = result.stdout.decode('utf-16-le', errors='replace').replace("\ufeff", "").replace("\x00", "")
    distros = [d.strip() for d in output_text.splitlines() if _looks_like_distro_name(d.strip())]
    if not distros:
        return WSL_NO_DISTRO
    try:
        result = subprocess.run(["wsl.exe", "-e", "true"], capture_output=True, timeout=5)
    except Exception:
        return WSL_ERROR
    return WSL_OK if result.returncode == 0 else WSL_ERROR


def wsl_available() -> bool:
    """True only when wsl_status() is WSL_OK (a distro is listed and executable)."""
    return wsl_status() == WSL_OK


def host_is_windows() -> bool:
    """True on the Windows host, where the Linux shape is reached through WSL.

    On any other host (the ubuntu CI runner) the shape IS the host, so the leg
    runs natively and never probes for WSL.
    """
    return sys.platform == "win32"


def _decode(raw: bytes) -> str:
    return raw.decode("utf-8", errors="replace")


TRIPWIRE_SCRIPT = "tools/test_isolation_tripwire.py"


def node_suite_argv(test_files: List[str]) -> List[str]:
    """The Node suite argv, identical to the WSL leg and package.json test:node (before the wrap)."""
    return ["node", "--import", "./tests/helpers/isolated-env.mjs", "--test", *test_files]


def shell_suite_argv() -> List[str]:
    """The shell suite argv, identical to package.json test:sh (before the wrap)."""
    return ["bash", "tools/run_shell_tests.sh"]


def tripwired_argv(suite_argv: List[str], interpreter: str) -> List[str]:
    """Wrap a suite in the test-isolation tripwire. Fails closed on any real-profile drift.

    The ONE command builder for both legs. Native and WSL differ only in the host prefix
    (direct exec vs `wsl.exe bash -lc`) and the interpreter token (sys.executable on the
    host, `python` inside WSL). Nothing else may differ.
    """
    return [interpreter, TRIPWIRE_SCRIPT, "--", *suite_argv]


def run_shell_tests_native(repo_root: Path, timeout: int = 120) -> Tuple[int, str]:
    """Run the shell test suites on the host (Linux shape without WSL), tripwire-wrapped."""
    try:
        result = subprocess.run(
            tripwired_argv(shell_suite_argv(), sys.executable),
            cwd=str(repo_root),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=timeout,
        )
        return result.returncode, _decode(result.stdout) + _decode(result.stderr)
    except subprocess.TimeoutExpired:
        return 124, f"Shell tests timed out after {timeout}s"
    except Exception as e:
        return 2, f"Error running shell tests: {e}"


def run_node_tests_native(repo_root: Path, test_files: List[str], timeout: int = 120) -> Tuple[int, str]:
    """Run Node test files on the host with USERPROFILE unset, tripwire-wrapped."""
    env = {k: v for k, v in os.environ.items() if k != "USERPROFILE"}
    try:
        result = subprocess.run(
            tripwired_argv(node_suite_argv(test_files), sys.executable),
            cwd=str(repo_root),
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=timeout,
        )
        return result.returncode, _decode(result.stdout) + _decode(result.stderr)
    except subprocess.TimeoutExpired:
        return 124, f"Node tests timed out after {timeout}s"
    except Exception as e:
        return 2, f"Error running Node tests: {e}"


def run_native_leg(repo_root: Path, changed_files: List[str]) -> int:
    """Linux host: run the owning suites natively. Failure of a suite is exit 1."""
    print("Running tests natively (Linux host; no WSL needed)")
    exit_code = 0
    if any(re.search(r"\.sh$|^hooks/|^tools/run_shell_tests\.sh$|^\.github/workflows/.*\.yml$", f)
           for f in changed_files):
        print("\nRunning shell tests...")
        rc, output = run_shell_tests_native(repo_root)
        if rc != 0:
            print(f"FAIL: Shell tests exited {rc}")
            print(output)
            exit_code = 1
        else:
            print("PASS: Shell tests")
    test_files = [f for f in changed_files if re.search(r"^tests/.*\.test\.mjs$", f)]
    if test_files:
        print(f"\nRunning Node tests ({len(test_files)} file(s))...")
        rc, output = run_node_tests_native(repo_root, test_files)
        if rc != 0:
            print(f"FAIL: Node tests exited {rc}")
            print(output)
            exit_code = 1
        else:
            print("PASS: Node tests")
    print("\nLinux shape check: PASS" if exit_code == 0 else "\nLinux shape check: FAIL (see output above)")
    return exit_code


def compute_wsl_path(windows_path: Path) -> str:
    """Convert Windows path to WSL path using wslpath -a."""
    try:
        result = subprocess.run(
            ["wsl.exe", "wslpath", "-a", str(windows_path)],
            capture_output=True,
            timeout=5,
        )
        if result.returncode == 0:
            # wslpath output is UTF-8 (unlike wsl.exe -l -q which is UTF-16LE)
            return result.stdout.decode('utf-8', errors='replace').strip()
    except Exception:
        pass
    # Fallback: rough /mnt/<drive>/... conversion. Parse the path TEXT directly
    # (never Path.resolve()/.parts) -- on a POSIX host, pathlib has no concept
    # of a Windows drive or backslash separator, so a WindowsPath-shaped string
    # like "C:\\Users\\example\\repo" resolves against the POSIX cwd instead of
    # being recognized as already absolute, producing a mangled result. This
    # repo's only caller always passes an already-absolute path (get_repo_root
    # via `git rev-parse --show-toplevel`), so no resolve() is needed here.
    normalized = str(windows_path).replace("\\", "/")
    match = re.match(r"^([A-Za-z]):/(.*)$", normalized)
    if match:
        drive = match.group(1).lower()
        rest = match.group(2)
        return f"/mnt/{drive}/{rest}"
    # Already POSIX-shaped or unrecognized; return the normalized string as-is.
    return normalized


class RangeError(Exception):
    """A --range that cannot be evaluated. The gate must fail on it, never read it as no files."""


# Three dots: the diff from the merge-base to HEAD, i.e. only what THIS branch changed. Two dots
# (origin/main..HEAD) compares the two tips, so every commit main gained since the fork is listed
# as changed and the WSL copy of HEAD, which lacks those files, fails the gate.
DEFAULT_RANGE = "origin/main...HEAD"


def get_changed_files(commit_range: str, repo_root: Path) -> List[str]:
    """Changed files in ONE commit range.

    Raises RangeError when the value is empty, holds more than one range (one range per
    --range flag), or git cannot evaluate it. An unevaluable range must never come back as an
    empty list: an empty list reads as "nothing to check" and skips the gate silently.
    """
    if not commit_range or not commit_range.strip():
        raise RangeError("empty --range value (the caller passed no commit range)")
    if "\n" in commit_range:
        raise RangeError(
            f"--range takes one range per flag, got a newline-joined value: {commit_range!r}"
        )
    # -z: NUL-terminated, unquoted names (a newline, quote or non-ASCII byte in a path is
    # otherwise C-quoted or split, and the coverage rule then misses it). --no-renames: a rename
    # lists BOTH sides (the deleted covered path counts), not only the new name.
    try:
        result = subprocess.run(
            ["git", "-c", "core.quotePath=false", "diff", "--name-only", "--no-renames", "-z", commit_range],
            cwd=repo_root,
            capture_output=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RangeError(f"git could not evaluate range {commit_range!r}: {exc}") from exc
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", errors="replace").strip() or f"exit {result.returncode}"
        raise RangeError(
            f"git could not evaluate range {commit_range!r}: {detail}. If this push is an orphan "
            "branch (no history in common with origin/main), the gate cannot diff it: rebase the "
            "branch onto origin/main (or re-create it from origin/main and re-apply the commits), "
            "then push again."
        )
    # surrogateescape keeps any non-UTF-8 name byte-exact instead of replacing it.
    output = result.stdout.decode("utf-8", errors="surrogateescape")
    return [path for path in output.split("\0") if path]


def changed_files_for_ranges(commit_ranges: List[str], repo_root: Path) -> List[str]:
    """Union of changed files over EVERY range (one --range per pushed ref), order kept."""
    union: List[str] = []
    seen = set()
    for commit_range in commit_ranges:
        for path in get_changed_files(commit_range, repo_root):
            if path not in seen:
                seen.add(path)
                union.append(path)
    return union


def should_check_linux_shape(changed_files: List[str]) -> bool:
    """Determine if any changes trigger Linux shape check."""
    patterns = [
        r"\.sh$",  # Any shell script
        r"^hooks/",  # hooks directory
        r"^tools/run_shell_tests\.sh$",  # Shell test runner
        r"^\.github/workflows/.*\.yml$",  # Workflow files
        r"^tests/.*\.test\.mjs$",  # Node tests
    ]
    for file_path in changed_files:
        for pattern in patterns:
            if re.search(pattern, file_path):
                return True
    return False


# 300 s, measured 2026-11-23 on the whole WSL shell leg (not one file; no single file hangs):
#   - 174 s wall, rc=0, full leg from a linked worktree with the WSL copy prelude (local run,
#     `python3 tools/linux_shape_check.py --range origin/main..HEAD`);
#   - 167.9 s, the linux-shape shard in the pre-push gate on push of 584dd5b2 (rc=0).
# The old 120 s cap was below both (the earlier lane measured 179 s; that run and the gate's
# 302.4 s timeout are the evidence for raising it). 300 s is ~1.7x the 174 s local figure.
# A timeout still fails closed (exit 124) and names the test that was running.
SHELL_SUITE_WSL_TIMEOUT_S = 300


def wsl_copy_snippet(wsl_src: str, dest: str) -> str:
    """Bash for the tree copy, as one fail-closed group.

    A bare `tar | tar` returns the status of the last tar only, so a failed read of the
    source left rc 0 and the suite ran on a partial copy. pipefail makes either side's
    failure the pipeline's status, and the group's handler names the copy step and exits 1.
    """
    return (
        f"{{ set -o pipefail && (cd '{wsl_src}' && tar --exclude=./.git -cf - .) | (cd {dest} && tar -xf -)"
        f" || {{ echo 'linux-shape: WSL copy step failed (tree copy {wsl_src} -> {dest})' >&2; exit 1; }}; }}"
    )


def wsl_worktree_prelude(repo_root: Path, wsl_path: str) -> Tuple[str, str]:
    """Bash prelude that gives WSL git a resolvable context for a linked worktree.

    A linked worktree's .git is a file holding a Windows gitdir path
    ("gitdir: <drive>:<repo>/.git/worktrees/<name>"). WSL git reads that as a relative
    path and every git call in the tree fails ("Not in a git repository"), so
    test_waveguard.sh could never pass from a worktree. The worktree's own .git
    file is never rewritten. Instead the leg clones the shared object store into
    a mktemp dir inside WSL, copies the working tree over, and points HEAD at the
    worktree's branch and commit. Writes land in the temp clone, not the primary.
    A primary checkout (.git is a directory) returns "" and runs in place.
    """
    dotgit = repo_root / ".git"
    if not dotgit.is_file():
        return "", ""
    def _git(*args: str) -> str:
        out = subprocess.run(["git", *args], cwd=repo_root, capture_output=True, timeout=30)
        return out.stdout.decode("utf-8", errors="replace").strip()
    common = _git("rev-parse", "--path-format=absolute", "--git-common-dir")
    sha = _git("rev-parse", "HEAD")
    branch = _git("rev-parse", "--abbrev-ref", "HEAD")
    wsl_common = compute_wsl_path(Path(common))
    # No shell variables and no double quotes: `$T` expanded to empty through wsl.exe
    # (measured: "/repo" clone target). The copy dir is a uuid chosen here and removed
    # by a separate wsl.exe call in run_shell_tests_wsl.
    parent = f"/tmp/aesop-shell-leg-{uuid.uuid4().hex[:12]}"
    dest = f"{parent}/repo"
    steps = [
        f"mkdir -p {parent}",
        f"git clone -q --no-checkout '{wsl_common}' {dest}",
        wsl_copy_snippet(wsl_path, dest),
    ]
    if branch and branch != "HEAD":
        steps.append(f"git -C {dest} update-ref refs/heads/{shlex.quote(branch)} {sha}")
        steps.append(f"git -C {dest} symbolic-ref HEAD refs/heads/{shlex.quote(branch)}")
    else:
        steps.append(f"git -C {dest} update-ref --no-deref HEAD {sha}")
    steps.append(f"git -C {dest} reset -q {sha}")
    steps.append(f"cd {dest}")
    # One line joined with &&: a failing step stops the chain, so the suite never runs on a partial copy.
    return " && ".join(steps) + " && ", parent


_RUNNING_MARKER = re.compile(r"^\[TEST\] Running: (\S+)", re.MULTILINE)
# The only shape wsl_worktree_prelude creates. Cleanup refuses anything else.
_WSL_COPY_DIR = re.compile(r"/tmp/aesop-shell-leg-[0-9a-f]{12}")


def _hung_test_name(output: str) -> str:
    """The test the runner announced last ("[TEST] Running: <file>"), or "" if none was seen."""
    found = _RUNNING_MARKER.findall(output)
    return found[-1] if found else ""


def _cleanup_wsl_copy(parent: str) -> None:
    """Stop anything still running in the WSL-side copy, then remove it. Best effort.

    Only processes whose command line names this run's unique copy dir are matched. The
    pattern is written "[a]esop" so the pkill shell itself does not match. The worktree is
    never touched.
    """
    # Guard before any command: an empty or foreign path must never reach pkill or rm.
    # `pkill -f ''` matches every process in the distro, so an empty parent is the worst case.
    if not _WSL_COPY_DIR.fullmatch(parent or ""):
        return
    pattern = parent.replace("/tmp/aesop", "/tmp/[a]esop", 1)
    for cmd in (f"pkill -f '{pattern}' || true", f"rm -rf {parent}"):
        try:
            subprocess.run(["wsl.exe", "bash", "-lc", cmd], capture_output=True, timeout=60)
        except Exception:
            pass


def run_shell_tests_wsl(repo_root: Path, wsl_path: str, timeout: int = SHELL_SUITE_WSL_TIMEOUT_S) -> Tuple[int, str]:
    """Run shell tests under WSL, tripwire-wrapped (same builder as the native leg).

    stdin is closed (DEVNULL) so no test can block on the parent's pipe, and output goes to a
    temp file rather than a pipe a stuck child could hold open. On timeout the runner's last
    "[TEST] Running:" line names the test that hung.
    """
    suite = shlex.join(tripwired_argv(shell_suite_argv(), "python"))
    with tempfile.TemporaryFile() as out:
        timed_out = False
        parent = ""
        try:
            # The prelude runs git and creates the copy, so it is inside the fail-closed path too.
            prelude, parent = wsl_worktree_prelude(repo_root, wsl_path)
            cmd = prelude + suite if prelude else f"cd '{wsl_path}' && " + suite
            rc = subprocess.run(
                ["wsl.exe", "bash", "-lc", cmd],
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=subprocess.STDOUT,
                timeout=timeout,
            ).returncode
        except subprocess.TimeoutExpired:
            rc, timed_out = 124, True
        except Exception as e:
            return 2, f"Error running shell tests: {e}"
        finally:
            if parent:
                _cleanup_wsl_copy(parent)
        out.seek(0)
        # Decode output with UTF-8 (WSL bash output is UTF-8, not UTF-16LE)
        output = out.read().decode("utf-8", errors="replace")
    if timed_out:
        hung = _hung_test_name(output)
        where = f"hung test: {hung}" if hung else "no test had started"
        return 124, f"Shell tests timed out after {timeout}s ({where})\n{output}"
    return rc, output


def run_node_tests_wsl(repo_root: Path, wsl_path: str, test_files: List[str], timeout: int = 120) -> Tuple[int, str]:
    """Run Node tests under WSL with USERPROFILE unset, tripwire-wrapped (same builder as native)."""
    cmd = (
        f"cd '{wsl_path}' && "
        f"unset USERPROFILE && "
        + shlex.join(tripwired_argv(node_suite_argv(test_files), "python"))
    )
    try:
        result = subprocess.run(
            ["wsl.exe", "bash", "-lc", cmd],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=timeout,
        )
        # Decode output with UTF-8 (WSL bash output is UTF-8, not UTF-16LE)
        stdout = result.stdout.decode('utf-8', errors='replace')
        stderr = result.stderr.decode('utf-8', errors='replace')
        output = stdout + stderr
        return result.returncode, output
    except subprocess.TimeoutExpired:
        return 124, f"Node tests timed out after {timeout}s"
    except Exception as e:
        return 2, f"Error running Node tests: {e}"


def main():
    parser = argparse.ArgumentParser(
        description="Check shell/Node tests on Linux shape (via WSL) before push"
    )
    parser.add_argument(
        "--range",
        action="append",
        help="Commit range to check; repeat the flag once per range (default: origin/main...HEAD, "
        "this branch's own change since its merge-base with origin/main)",
    )
    parser.add_argument(
        "--require-wsl",
        action="store_true",
        help="Fail closed if WSL unavailable (AESOP_REQUIRE_LINUX_SHAPE override)",
    )
    args = parser.parse_args()
    ranges = args.range if args.range is not None else [DEFAULT_RANGE]

    repo_root = get_repo_root()
    try:
        changed_files = changed_files_for_ranges(ranges, repo_root)
    except RangeError as exc:
        print(f"ERROR: {exc} (fail closed)")
        return 1

    # Check if any files trigger Linux shape check
    if not should_check_linux_shape(changed_files):
        print("SKIP: No shell/workflow/Node-test changes detected")
        return 0

    print(f"TRIGGER: {len(changed_files)} changed file(s) include shell/workflow/Node changes")

    if not host_is_windows():
        # Ubuntu/Linux host: the Linux shape is the host itself. Never probe for WSL here.
        return run_native_leg(repo_root, changed_files)

    require_wsl = args.require_wsl or os.environ.get("AESOP_REQUIRE_LINUX_SHAPE") == "1"
    status = wsl_status()
    if status == WSL_ERROR:
        # The probe itself failed: we cannot tell whether the Linux shape was tested. Fail closed.
        print("ERROR: WSL probe failed; cannot verify the Linux shape (fail closed)")
        return 1

    if status != WSL_OK:
        if require_wsl:
            print("ERROR: WSL required (AESOP_REQUIRE_LINUX_SHAPE=1) but unavailable")
            print("  WSL present but no distro installed? Run: wsl --install -d Ubuntu")
            print("  WSL not present? Run: wsl --install")
            return 1
        else:
            print("NOTICE: WSL unavailable; Linux shape check skipped (CI gate remains)")
            print("  WSL present but no distro installed? Run: wsl --install -d Ubuntu")
            print("  WSL not present? Run: wsl --install")
            print("  To enforce local Linux testing: export AESOP_REQUIRE_LINUX_SHAPE=1")
            return 0

    # Convert repo path to WSL path
    wsl_repo_path = compute_wsl_path(repo_root)
    print(f"Running tests under WSL: {wsl_repo_path}")

    # Determine which suites to run
    has_shell_changes = any(
        re.search(r"\.sh$|^hooks/|^tools/run_shell_tests\.sh$|^\.github/workflows/.*\.yml$", f)
        for f in changed_files
    )
    has_node_changes = any(re.search(r"^tests/.*\.test\.mjs$", f) for f in changed_files)

    exit_code = 0

    # Run shell tests if relevant
    if has_shell_changes:
        print("\nRunning shell tests...")
        rc, output = run_shell_tests_wsl(repo_root, wsl_repo_path)
        if rc != 0:
            print(f"FAIL: Shell tests exited {rc}")
            print("--- WSL Output ---")
            print(output)
            print("--- End Output ---")
            exit_code = 1
        else:
            print("PASS: Shell tests")

    # Run Node tests if relevant
    if has_node_changes:
        # Find changed test files
        test_files = [f for f in changed_files if re.search(r"^tests/.*\.test\.mjs$", f)]
        if test_files:
            print(f"\nRunning Node tests ({len(test_files)} file(s))...")
            rc, output = run_node_tests_wsl(repo_root, wsl_repo_path, test_files)
            if rc != 0:
                print(f"FAIL: Node tests exited {rc}")
                print("--- WSL Output ---")
                print(output)
                print("--- End Output ---")
                exit_code = 1
            else:
                print("PASS: Node tests")

    if exit_code == 0:
        print("\nLinux shape check: PASS")
    else:
        print("\nLinux shape check: FAIL (see output above)")

    return exit_code


if __name__ == "__main__":
    sys.exit(main())
