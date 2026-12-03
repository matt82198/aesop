#!/usr/bin/env python3
"""
Shard-aware Python test runner for CI.
INDEX: Shard-aware Python test runner (distributes tracked test files across N shards round-robin; spawn-safe with __main__ guard; used by ci and windows-shard jobs); added 60s timeout to git ls-files call (critical fix: no prior timeout)

Distributes tracked test files across N shards using round-robin or
timing-aware greedy bin-packing (when --timing-file is supplied).

Solves the multiprocessing spawn-loop problem on Windows: inline heredocs set
__main__ = "<string>", and spawn-mode children recursively re-import and re-execute
the script. A guarded __main__ block prevents re-execution in child processes.

Usage:
  python tools/ci_shard_runner.py 0 4
  python tools/ci_shard_runner.py 0 4 --timing-file .github/shard-timing.json
  python tools/ci_shard_runner.py 0 4 --emit-timing
  python tools/ci_shard_runner.py 0 4 --hang-dump-seconds 540  (0 disables; default 540; diagnostic only)

Exit codes:
  0: All tests passed
  1: Test failures, import failures, distribution errors, or no tests collected
"""
import argparse
import faulthandler
import inspect
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

# Unconditional top-level insert is the repo's sanctioned sibling-import guard
# (same form as auto_merge.py / tracker_autoclose.py / merge_queue.py) and the
# only form tools/sibling_import_check.py recognizes -- its AST walk only
# looks for a bare sys.path.insert(...) directly in the module body, applied
# file-wide, so main()'s own `from test_network_isolation import ...` (below)
# needs exactly this, not a guard nested inside main() itself. A module body
# executes once, so an unconditional insert cannot accumulate duplicate
# sys.path entries.
_REPO_ROOT = Path(__file__).resolve().parent.parent
_TOOLS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(_REPO_ROOT))
sys.path.insert(0, str(_TOOLS_DIR))

from receipt_common import SHARD_COUNT_PREFIX, judge_shard_count


def distribute_shards(test_files, shard_id, total_shards):
    """Distribute test files across shards using round-robin.

    Args:
        test_files: sorted list of test module names (stems, e.g., 'test_foo')
        shard_id: integer 0..total_shards-1
        total_shards: total number of shards

    Returns:
        list of test module names assigned to this shard
    """
    return [test_files[i] for i in range(len(test_files)) if i % total_shards == shard_id]


def distribute_shards_by_timing(test_files, total_shards, timing):
    """Distribute test files using greedy bin-packing by execution time.

    Assigns each test (heaviest first) to the shard with the smallest
    accumulated runtime, producing near-optimal balance.

    Args:
        test_files: list of test module names (stems)
        total_shards: number of shards
        timing: dict mapping stem -> seconds (missing entries get 1.0s default)

    Returns:
        list of lists, one per shard, containing assigned test stems
    """
    default_weight = 1.0
    weighted = [(timing.get(f, default_weight), f) for f in test_files]
    weighted.sort(reverse=True)

    buckets = [[] for _ in range(total_shards)]
    totals = [0.0] * total_shards

    for weight, name in weighted:
        lightest = totals.index(min(totals))
        buckets[lightest].append(name)
        totals[lightest] += weight

    return buckets


def load_timing_data(path):
    """Load timing data from a JSON file.

    The file maps full test paths (e.g. "tests/test_foo.py") to seconds.
    Returns a dict keyed by stem (e.g. "test_foo") or None on missing/malformed.
    """
    try:
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
    except (ValueError, OSError):
        return None

    if not isinstance(raw, dict):
        return None

    timing = {}
    for path, seconds in raw.items():
        if (not isinstance(seconds, (int, float)) or isinstance(seconds, bool)
                or not 0 <= seconds <= sys.float_info.max):
            continue  # Leave this test untimed; keep valid observations for the other tests.
        timing[Path(path).stem] = seconds
    return timing


def build_pytest_args(shard_files, timeout=None, expected=None):
    """Build pytest command-line args for shard files.

    Args:
        shard_files: list of test module stems (e.g., ['test_foo', 'test_bar'])
        timeout: per-test timeout in seconds (int) or None/0 to disable
        expected: independent preflight count to verify against pytest collection

    Returns:
        list of command-line args suitable for subprocess.run
    """
    cmd = [sys.executable, "-m", "pytest", "-v"]
    if timeout:
        cmd.append(f"--timeout={timeout}")
    if expected is not None:
        cmd.extend(["-p", "tools.ci_shard_runner", f"--aesop-shard-expected={expected}"])
    cmd.extend(f"tests/{name}.py" for name in shard_files)
    return cmd


def pytest_addoption(parser):
    """These hooks are loaded only by the delegated pytest command."""
    parser.addoption("--aesop-shard-expected", type=int)


def pytest_collection_finish(session):
    expected = session.config.getoption("--aesop-shard-expected")
    collected = len(session.items)
    if expected is not None and session.testsfailed:
        # A collection that errored has no trustworthy item count; report the error itself.
        import pytest
        raise pytest.UsageError(f"pytest collection errored ({session.testsfailed} error(s)); "
                                f"shard expected {expected}, collected {collected}")
    if expected is not None and (not collected or collected != expected):
        import pytest
        raise pytest.UsageError(f"pytest collected {collected} tests; shard expected {expected}")
    junit_path = session.config.getoption("--junitxml")
    if expected is not None and junit_path:
        session.config.pluginmanager.register(_PytestCompletion(session.items, Path(junit_path)))


class _PytestCompletion:
    """Record completed items and subtest outcomes separately from JUnit's aggregate."""

    def __init__(self, items, junit_path):
        self.pending = {item.nodeid for item in items}
        self.path = junit_path.with_suffix(".counts")
        self.subtests_passed = 0
        self.subtests_skipped = 0

    def pytest_runtest_logfinish(self, nodeid):
        self.pending.remove(nodeid)

    def pytest_runtest_logreport(self, report):
        import pytest
        if isinstance(report, getattr(pytest, "SubtestReport", ())):
            self.subtests_passed += int(report.when == "call" and report.passed)
            self.subtests_skipped += int(report.skipped)

    def pytest_sessionfinish(self, session, exitstatus):
        if exitstatus == 0 and not self.pending:
            self.path.write_text(f"{self.subtests_passed} {self.subtests_skipped}", encoding="ascii")


DEFAULT_HANG_DUMP_SECONDS = 540


def _hang_dump_seconds_type(text):
    """argparse type for --hang-dump-seconds: a non-negative integer (0 disables)."""
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid integer value: {text!r}")
    if value < 0:
        raise argparse.ArgumentTypeError(f"must be 0 or greater, got {value}")
    return value


def _parse_hang_dump_seconds(text):
    """Validate one --hang-dump-seconds value through argparse (exit 2 on error)."""
    parser = argparse.ArgumentParser(prog="ci_shard_runner.py", add_help=False)
    parser.add_argument("--hang-dump-seconds", type=_hang_dump_seconds_type,
                        default=DEFAULT_HANG_DUMP_SECONDS)
    return parser.parse_args(["--hang-dump-seconds", text]).hang_dump_seconds


def _parse_args(argv):
    """Parse CLI arguments into (shard_id, total_shards, timing_file, emit_timing, hang_dump_seconds)."""
    positional = []
    timing_file = None
    emit_timing = False
    hang_dump_seconds = DEFAULT_HANG_DUMP_SECONDS

    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg in ("-h", "--help"):
            print("Usage: python tools/ci_shard_runner.py [shard_id total_shards] "
                  "[--timing-file PATH] [--emit-timing] [--hang-dump-seconds N]")
            sys.exit(0)
        elif arg == "--timing-file":
            if i + 1 >= len(argv):
                print("ERROR: --timing-file requires a path argument", file=sys.stderr)
                sys.exit(2)
            timing_file = argv[i + 1]
            i += 2
            continue
        elif arg == "--hang-dump-seconds":
            if i + 1 >= len(argv):
                print("ERROR: --hang-dump-seconds requires a value", file=sys.stderr)
                sys.exit(2)
            hang_dump_seconds = _parse_hang_dump_seconds(argv[i + 1])
            i += 2
            continue
        elif arg == "--emit-timing":
            emit_timing = True
        elif arg.startswith("-") and arg != "-":
            # Unrecognised flags previously fell through into `positional`, so
            # `--bogus` reported "expected 0 or 2 positional args" -- an error naming
            # the wrong problem, sending the reader to check shard numbers instead of
            # their typo.
            print(f"ERROR: unknown argument: {arg}", file=sys.stderr)
            sys.exit(2)
        else:
            positional.append(arg)
        i += 1

    if len(positional) == 2:
        try:
            shard_id = int(positional[0])
            total_shards = int(positional[1])
        except ValueError:
            print("ERROR: shard_id and total_shards must be integers", file=sys.stderr)
            sys.exit(1)
    elif len(positional) == 0:
        try:
            shard_id = int(os.environ.get("SHARD_ID", os.environ.get("MATRIX_PYTHON_SHARD", "0")))
            total_shards = int(os.environ.get("TOTAL_SHARDS", "4"))
        except ValueError:
            print("ERROR: SHARD_ID and TOTAL_SHARDS must be integers", file=sys.stderr)
            sys.exit(1)
    else:
        print(f"ERROR: expected 0 or 2 positional args, got {len(positional)}", file=sys.stderr)
        sys.exit(2)

    return shard_id, total_shards, timing_file, emit_timing, hang_dump_seconds


_ISOLATION_ARMED_ENV = "AESOP_CI_SHARD_TRIPWIRE_ARMED"
_RUN_ID_ENV = "AESOP_CI_SHARD_RUN_ID"
_TEST_LINE_RE = re.compile(r"^([A-Za-z_]\w*\s+\([^()\r\n]+\))", re.MULTILINE)


def shard_count_line(mode, expected, ran, skipped):
    """Format the final machine count record (mode is 'unittest' or 'pytest')."""
    return f"{SHARD_COUNT_PREFIX} mode={mode} expected={expected} ran={ran} skipped={skipped}"


def _pytest_native_names(module):
    """Names of tests in module that unittest.TestLoader cannot count.

    Covers module-level test functions and Test* classes that are not unittest.TestCase.
    Only objects defined in the module itself count (imports are not the module's tests).
    """
    names = []
    for name, obj in vars(module).items():
        if getattr(obj, "__module__", None) != module.__name__:
            continue
        if inspect.isfunction(obj) and name.startswith("test"):
            names.append(name)
        elif inspect.isclass(obj) and name.startswith("Test") and not issubclass(obj, unittest.TestCase):
            names.append(name)
    return names


def read_junit_counts(path):
    """Read completed pytest item counts, subtracting independently observed subtests."""
    try:
        root = ET.parse(path).getroot()
        observed = Path(path).with_suffix(".counts").read_text(encoding="ascii")
    except (OSError, UnicodeError, ET.ParseError):
        return None
    if root.tag == "testsuites" and len(root) == 1:
        root = root[0]
    if root.tag != "testsuite":
        return None
    fields = [root.get(key, "") for key in ("tests", "failures", "errors", "skipped")]
    extras = re.fullmatch(r"([0-9]+) ([0-9]+)", observed)
    if extras is None or not all(re.fullmatch("[0-9]+", field) for field in fields):
        return None
    try:
        tests, failures, errors, skipped = map(int, fields)
        sub_passed, sub_skipped = map(int, extras.groups())
    except ValueError:
        return None
    passed = tests - skipped - sub_passed
    skipped -= sub_skipped
    if failures != 0 or errors != 0 or passed <= 0 or skipped < 0:
        return None
    return passed, skipped


def last_started_test(output):
    """Return the last verbosity=2 unittest test header seen in output, or None."""
    matches = _TEST_LINE_RE.findall(output or "")
    return matches[-1] if matches else None


def judge_shard_output(output, exit_code, expected_count=None, *, pytest_mode=False, stderr=""):
    """Judge the outer result record. Test headers are diagnostic only."""
    if exit_code != 0:
        return exit_code, None
    _, reason, record = judge_shard_count(output, pytest_mode)
    if reason is None and expected_count is not None and record[1] != expected_count:
        reason = f"completion record disagrees with collection count {expected_count}"
    if reason:
        last_test = last_started_test(stderr) or last_started_test(output) or "unknown"
        return 1, f"{reason} (last test started: {last_test})"
    return 0, None


def _count_tests_by_scope(suite):
    """Return (class_counts, module_counts) for tests in a unittest.TestSuite."""
    class_counts = {}
    module_counts = {}
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            sub_cls, sub_mod = _count_tests_by_scope(item)
            for k, v in sub_cls.items():
                class_counts[k] = class_counts.get(k, 0) + v
            for k, v in sub_mod.items():
                module_counts[k] = module_counts.get(k, 0) + v
        else:
            cls = item.__class__
            cls_key = f"{cls.__module__}.{cls.__qualname__}"
            class_counts[cls_key] = class_counts.get(cls_key, 0) + 1
            module_counts[cls.__module__] = module_counts.get(cls.__module__, 0) + 1
    return class_counts, module_counts


def _pump_stream(pipe, dest, chunks):
    """Stream lines from pipe to dest while recording them in chunks."""
    try:
        for line in iter(pipe.readline, ""):
            chunks.append(line)
            dest.write(line)
            dest.flush()
    finally:
        pipe.close()


def _arm_isolation_tripwire(target_argv):
    """Re-run target_argv under tools/test_isolation_tripwire.py (fail closed).

    Without this, a Python test writing to the live fleet-state heartbeats or
    the real home profile passed every CI shard silently (the tripwire only
    wrapped the Node and shell suites). The child is marked armed via env so it
    never re-wraps itself. Also enforces complete unittest summary output so a
    silent mid-shard exit 0 never reads as green.
    """
    if os.environ.get(_ISOLATION_ARMED_ENV):
        # Consume the run ID before importing tests. A nested shard cannot
        # accidentally supply this invocation's completion record.
        return os.environ.pop(_RUN_ID_ENV, "")
    env = dict(os.environ)
    env[_ISOLATION_ARMED_ENV] = "1"
    run_id = secrets.token_hex(16)
    env[_RUN_ID_ENV] = run_id
    tripwire = _TOOLS_DIR / "test_isolation_tripwire.py"
    proc = subprocess.Popen(
        [sys.executable, str(tripwire), "--", *target_argv],
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        encoding="utf-8",
        errors="replace",
    )
    out_chunks = []
    err_chunks = []
    t_out = threading.Thread(target=_pump_stream, args=(proc.stdout, sys.stdout, out_chunks), daemon=True)
    t_err = threading.Thread(target=_pump_stream, args=(proc.stderr, sys.stderr, err_chunks), daemon=True)
    t_out.start()
    t_err.start()
    rc = proc.wait()
    t_out.join()
    t_err.join()
    if rc:
        sys.exit(rc)
    last_line = "".join(out_chunks).rstrip().rsplit("\n", 1)[-1]
    prefix = run_id + " "
    record = last_line[len(prefix):] if last_line.startswith(prefix) else ""
    _, reason = judge_shard_output(record, rc, pytest_mode="PYTEST_TIMEOUT" in env,
                                   stderr="".join(err_chunks))
    if reason:
        print(f"ERROR: {reason}", file=sys.stderr, flush=True)
        sys.exit(1)
    print(record, flush=True)
    sys.exit(0)


def main():
    """Run Python tests for the assigned shard."""
    # sys.path already carries _REPO_ROOT/_TOOLS_DIR from module import time
    # (see the module-level guard above).
    shard_id, total_shards, timing_file, emit_timing, hang_dump_seconds = _parse_args(sys.argv[1:])
    run_id = _arm_isolation_tripwire([sys.executable, str(Path(__file__).resolve()), *sys.argv[1:]])
    # A directly invoked armed child (and in-process callers) uses the public format.
    prefix = f"{run_id} " if run_id else ""

    # Defense-in-depth: tests/__init__.py already applies this on first import of
    # the `tests` package (the universal hook, reached by every path below), but
    # setting it explicitly here too documents the intent at this entry point and
    # means it is active even before any test module is imported. Idempotent
    # per-process. See tools/test_network_isolation.py (incident 2026-10-05: an
    # unmocked merge_train/merge_queue subprocess test pushed real branches).
    from test_network_isolation import apply_test_isolation_env
    apply_test_isolation_env()

    # Diagnostic only: after hang_dump_seconds, faulthandler writes every thread's
    # stack to stderr once and the run continues (exit=False). Armed in THIS process,
    # the one that runs the tests (see _run_shard), so the dump covers the in-process
    # unittest run. Cancelled in finally so a failing run also disarms it.
    if hang_dump_seconds:
        faulthandler.dump_traceback_later(hang_dump_seconds, exit=False, file=sys.stderr)
    try:
        _run_shard(shard_id, total_shards, timing_file, emit_timing, prefix)
    finally:
        faulthandler.cancel_dump_traceback_later()


def _run_shard(shard_id, total_shards, timing_file, emit_timing, prefix):
    """Collect, distribute and run this shard's tests. Exits via sys.exit."""
    try:
        result = subprocess.run(
            ["git", "ls-files", "tests/test_*.py"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding='utf-8', errors='replace',
            timeout=60,
            check=True,
        )
        tracked_files = result.stdout.strip().split("\n") if result.stdout.strip() else []
        test_files = sorted(set(Path(f).stem for f in tracked_files if f))
    except Exception as e:
        print(f"ERROR: Failed to get tracked test files: {e}", file=sys.stderr)
        sys.exit(1)

    timing = None
    if timing_file:
        timing = load_timing_data(timing_file)

    if timing:
        buckets = distribute_shards_by_timing(test_files, total_shards, timing)
        shard_files = buckets[shard_id] if shard_id < len(buckets) else []
        print(f"Shard {shard_id}: timing-aware distribution")
    else:
        shard_files = distribute_shards(test_files, shard_id, total_shards)
        print(f"Shard {shard_id}: round-robin distribution")

    if not shard_files:
        print(
            f"ERROR: No tests assigned to shard {shard_id} (total test files: {len(test_files)})",
            file=sys.stderr,
        )
        print("This indicates a configuration error in the shard distribution.", file=sys.stderr)
        sys.exit(1)

    print(f"Shard {shard_id}: running {len(shard_files)} tests")

    pytest_timeout = os.environ.get("PYTEST_TIMEOUT")
    if pytest_timeout is not None:
        timeout = int(pytest_timeout) if pytest_timeout else 0
        # Check pytest's actual collection and completed JUnit outcomes against
        # the shard's independently counted suite.
        expected = 0
        pytest_files = []
        count_loader = unittest.TestLoader()
        for test_name in shard_files:
            try:
                module = __import__(f"tests.{test_name}", fromlist=[test_name])
            except unittest.SkipTest:
                continue
            except Exception as e:
                print(f"ERROR: Failed to import tests.{test_name}: {e}", file=sys.stderr)
                sys.exit(1)
            # unittest.TestLoader cannot see pytest-native tests, so the expected count would be
            # wrong. Refuse (RED) rather than judge a pytest run against an undercounted total.
            native = _pytest_native_names(module)
            if native:
                print(
                    f"ERROR: tests.{test_name} has pytest-native tests the expected count cannot "
                    f"include ({', '.join(native)}); refusing pytest mode for shard {shard_id}",
                    file=sys.stderr,
                )
                sys.exit(1)
            expected += count_loader.loadTestsFromModule(module).countTestCases()
            pytest_files.append(test_name)
        if not expected:
            sys.exit(f"ERROR: no tests collected for shard {shard_id}")
        print(f"Shard {shard_id}: expected {expected} test(s)", flush=True)
        cmd = build_pytest_args(pytest_files, timeout=timeout or None, expected=expected)
        print(f"  pytest mode: {' '.join(cmd)}")
        with tempfile.TemporaryDirectory(prefix="shard-junit-") as junit_dir:
            junit_path = Path(junit_dir) / "junit.xml"
            proc = subprocess.run([*cmd, f"--junitxml={junit_path}"], stdin=subprocess.DEVNULL)
            counts = read_junit_counts(junit_path)
        if proc.returncode:
            sys.exit(proc.returncode)
        if counts is None or sum(counts) != expected:
            print(f"ERROR: pytest report does not account for {expected} expected tests: {counts}",
                  file=sys.stderr, flush=True)
            sys.exit(1)
        print(prefix + shard_count_line("pytest", expected, *counts), flush=True)
        sys.exit(0)

    loader = unittest.TestLoader()
    suite = unittest.TestSuite()
    timed_suites = {}
    failed_imports = []

    skipped_modules = []

    for test_name in shard_files:
        try:
            module = __import__(f"tests.{test_name}", fromlist=[test_name])
            module_suite = loader.loadTestsFromModule(module)
            suite.addTest(module_suite)
            timed_suites[test_name] = module_suite
        except unittest.SkipTest as e:
            # A module-level raise unittest.SkipTest is a deliberate, self-documenting
            # skip -- pytest and `unittest discover` both honor it. It subclasses
            # Exception, so the generic handler below used to record it as an import
            # FAILURE and fail the shard. Report it as skipped and keep going.
            skipped_modules.append((test_name, str(e)))
            print(f"SKIP: {test_name}: {e}", file=sys.stderr)
        except Exception as e:
            failed_imports.append((test_name, str(e)))
            print(f"ERROR: Failed to load {test_name}: {e}", file=sys.stderr)

    if skipped_modules:
        print(
            f"\n{len(skipped_modules)} test module(s) skipped at import:",
            file=sys.stderr,
        )
        for name, reason in skipped_modules:
            print(f"  - {name}: {reason}", file=sys.stderr)

    if failed_imports:
        print(
            f"\n{len(failed_imports)} test module(s) failed to import:",
            file=sys.stderr,
        )
        for name, error in failed_imports:
            print(f"  - {name}: {error}", file=sys.stderr)
        sys.exit(1)

    expected_count = suite.countTestCases()
    if expected_count == 0:
        print(
            f"ERROR: No tests were collected for shard {shard_id}",
            file=sys.stderr,
        )
        sys.exit(1)

    class_counts, module_counts = _count_tests_by_scope(suite)
    state = {"last_started": None}

    class _TrackingResult(unittest.TextTestResult):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.class_skipped = 0
            self.method_skipped = 0
            self._current_test = None

        def startTest(self, test):
            state["last_started"] = str(test)
            self._current_test = test
            super().startTest(test)
            # Flush the test header immediately so a hard exit (e.g. os._exit)
            # still leaves the last started test visible in parent output.
            self.stream.flush()

        def addSkip(self, test, reason):
            desc = str(test)
            if desc.startswith("setUpClass (") and desc.endswith(")"):
                self.class_skipped += class_counts.get(desc[len("setUpClass ("):-1], 0)
            elif desc.startswith("setUpModule (") and desc.endswith(")"):
                self.class_skipped += module_counts.get(desc[len("setUpModule ("):-1], 0)
            elif test is self._current_test:
                # A @skip'd method still gets startTest(), so unittest counts it in
                # testsRun. Subtract it from ran and count it as skipped instead.
                self.method_skipped += 1
            super().addSkip(test, reason)

    print(f"Shard {shard_id}: expected {expected_count} test(s)", flush=True)
    runner = unittest.TextTestRunner(verbosity=2, resultclass=_TrackingResult)
    ran = skipped = 0
    test_timings = {f"tests/{name}.py": 0.0 for name, _ in skipped_modules}
    for name, group in (timed_suites.items() if emit_timing else [(None, suite)]):
        started = time.monotonic()
        try:
            result = runner.run(group)
        except SystemExit as exc:
            print(
                f"ERROR: shard {shard_id} aborted via SystemExit({exc.code}) before test summary "
                f"(last test started: {state['last_started'] or 'unknown'})",
                file=sys.stderr,
                flush=True,
            )
            sys.exit(1)
        if not result.wasSuccessful():
            sys.exit(1)
        ran += result.testsRun - result.method_skipped
        skipped += result.class_skipped + result.method_skipped
        if emit_timing:
            test_timings[f"tests/{name}.py"] = round(time.monotonic() - started, 3)
    if skipped:
        print(f"Shard {shard_id}: class_skipped={skipped}", flush=True)
    if not ran or ran + skipped != expected_count:
        print(
            f"ERROR: shard {shard_id} ran {ran} (+{skipped} class-skipped) "
            f"of {expected_count} expected tests (last test started: {state['last_started'] or 'unknown'})",
            file=sys.stderr,
            flush=True,
        )
        sys.exit(1)
    if emit_timing:
        timing_out = f"shard-{shard_id}-timing.json"
        with open(timing_out, "w", encoding="utf-8") as f:
            json.dump(test_timings, f, indent=2)
        print(f"Timing written to {timing_out}")
    print(prefix + shard_count_line("unittest", expected_count, ran, skipped), flush=True)
    sys.exit(0)


if __name__ == "__main__":
    main()
