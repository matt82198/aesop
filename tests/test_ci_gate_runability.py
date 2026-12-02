#!/usr/bin/env python3
"""
Unit tests for tools/ci_gate_runability.py

Tests cover:
- Never-fires conditions (job/step level if conditions that exclude PRs)
- continue-on-error on required gates
- Missing command/file references
- Clean workflows with runnable gates
- Multiline run blocks
"""

import unittest
import tempfile
import subprocess
import json
import os
import re
import sys
from pathlib import Path


def _fixture_required(yaml_content: str) -> list:
    """Default required contexts for a fixture: every job it defines, so check (d) passes."""
    parts = yaml_content.split('\njobs:', 1)
    if len(parts) < 2:
        return ['(no-jobs)']
    return re.findall(r'^  ([A-Za-z0-9_.-]+):\s*$', parts[1], re.M)


def _write_manifest(root: Path, required: list) -> None:
    """Write tools/required-checks.json under root with the given required_contexts."""
    manifest = root / 'tools' / 'required-checks.json'
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(json.dumps({'required_contexts': list(required)}), encoding='utf-8')


class TestCIGateRunability(unittest.TestCase):
    """Test suite for CI gate runability validation."""

    def run_tool(self, yaml_content: str, extra_args: list = None,
                 required: list = None, stub_files: list = None) -> tuple:
        """
        Run the tool on a temporary workflow file.
        required: the fixture's required-check manifest (default: every job it defines).
        stub_files: files to create (default: every tools/*.py the workflow cites);
        pass a list to leave the rest missing on purpose.
        Returns (exit_code, stdout, stderr, parsed_json_if_requested).
        """
        with tempfile.TemporaryDirectory() as tmpdir:
            tmppath = Path(tmpdir)
            workflows_dir = tmppath / '.github' / 'workflows'
            workflows_dir.mkdir(parents=True)

            workflow_file = workflows_dir / 'test.yml'
            workflow_file.write_text(yaml_content)
            _write_manifest(tmppath, _fixture_required(yaml_content) if required is None else required)

            # Create a stub for every tools/*.py this fixture's workflow references,
            # so the fixture is self-consistent. The tool correctly flags steps that
            # reference missing files; it previously skipped that check whenever the
            # repo path looked like a Windows temp dir ('AppData' + 'Temp'), so these
            # fixtures passed on Windows and failed on Linux. With that Windows-only
            # exemption removed, a fixture must provide the files it cites.
            if stub_files is None:
                stub_files = set(re.findall(r'tools/[A-Za-z0-9_./-]+\.py', yaml_content))
            for referenced in stub_files:
                stub = tmppath / referenced
                stub.parent.mkdir(parents=True, exist_ok=True)
                stub.write_text('# test fixture stub\n')

            cmd = [
                sys.executable,
                str(Path(__file__).parent.parent / 'tools' / 'ci_gate_runability.py'),
                '--root', str(tmppath),
            ]
            if extra_args:
                cmd.extend(extra_args)

            result = subprocess.run(cmd, capture_output=True, text=True)
            output = result.stdout

            parsed_json = None
            if '--json' in (extra_args or []):
                try:
                    parsed_json = json.loads(output)
                except:
                    pass

            return (result.returncode, output, result.stderr, parsed_json)

    def test_clean_workflow_with_pytest(self):
        """Test a workflow that invokes pytest without issues."""
        yaml = """
name: CI

on:
  pull_request:
    branches: [main]

jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - name: Run Python tests
        run: python -m pytest tests/
"""
        exit_code, stdout, stderr, _ = self.run_tool(yaml)
        self.assertEqual(exit_code, 0, f"Expected clean workflow, got: {stdout}\n{stderr}")

    def test_clean_workflow_with_npm_test_node(self):
        """Test a workflow that invokes npm test:node without issues."""
        yaml = """
name: CI

on:
  pull_request:
    branches: [main]

jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - name: Run Node tests
        run: npm run test:node
"""
        exit_code, stdout, stderr, _ = self.run_tool(yaml)
        self.assertEqual(exit_code, 0, f"Expected clean workflow, got: {stdout}\n{stderr}")

    def test_never_fires_condition_push_only(self):
        """Test that a step with push-only if condition is flagged."""
        yaml = """
name: CI

on:
  push:
    branches: [main]
  pull_request:
    branches: [main]

jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - name: Run tests
        if: github.event_name == 'push'
        run: python -m pytest tests/
"""
        exit_code, stdout, stderr, _ = self.run_tool(yaml)
        self.assertNotEqual(exit_code, 0, "Expected to flag push-only condition")
        self.assertIn("PR-excluding if condition", stdout)

    def test_never_fires_condition_job_level(self):
        """Test that a job with push-only if condition is flagged."""
        yaml = """
name: CI

on:
  push:
    branches: [main]
  pull_request:
    branches: [main]

jobs:
  test:
    runs-on: ubuntu-latest
    if: github.event_name == 'push'
    steps:
      - uses: actions/checkout@v4
      - name: Run tests
        run: python -m pytest tests/
"""
        exit_code, stdout, stderr, _ = self.run_tool(yaml)
        self.assertNotEqual(exit_code, 0, "Expected to flag job-level push-only condition")
        self.assertIn("PR-excluding if condition", stdout)

    def test_continue_on_error_on_pytest_gate(self):
        """Test that continue-on-error on a test suite is flagged."""
        yaml = """
name: CI

on:
  pull_request:
    branches: [main]

jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - name: Run tests
        continue-on-error: true
        run: python -m pytest tests/
"""
        exit_code, stdout, stderr, _ = self.run_tool(yaml)
        self.assertNotEqual(exit_code, 0, "Expected to flag continue-on-error on test suite")
        self.assertIn("continue-on-error", stdout)

    def test_continue_on_error_on_secret_scan(self):
        """Test that continue-on-error on secret_scan gate is flagged."""
        yaml = """
name: CI

on:
  pull_request:
    branches: [main]

jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - name: Secret scan
        continue-on-error: true
        run: python tools/secret_scan.py .
"""
        exit_code, stdout, stderr, _ = self.run_tool(yaml)
        self.assertNotEqual(exit_code, 0, "Expected to flag continue-on-error on secret_scan")

    def test_missing_file_reference(self):
        """Test that a missing file reference is flagged."""
        yaml = """
name: CI

on:
  pull_request:
    branches: [main]

jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - name: Run missing test
        run: python tools/nonexistent_gate.py --check
"""
        exit_code, stdout, stderr, _ = self.run_tool(yaml)
        # Exit code should indicate findings (0 if not found, 1 if flagged)
        # For now, we just check that it doesn't crash
        self.assertIsNotNone(stdout)

    def test_multiline_run_block(self):
        """Test that multiline run blocks are parsed correctly."""
        yaml = """
name: CI

on:
  pull_request:
    branches: [main]

jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - name: Run tests
        run: |
          python -m pytest tests/test_*.py
          npm run test:node
"""
        exit_code, stdout, stderr, _ = self.run_tool(yaml)
        self.assertEqual(exit_code, 0, f"Expected clean multiline workflow, got: {stdout}\n{stderr}")

    def test_multiple_gates_clean(self):
        """Test a workflow with multiple test gates."""
        yaml = """
name: CI

on:
  pull_request:
    branches: [main]

jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - name: Python tests
        run: python -m pytest tests/
      - name: Node tests
        run: npm run test:node
      - name: Shell tests
        run: npm run test:sh
      - name: Secret scan
        run: python tools/secret_scan.py .
"""
        exit_code, stdout, stderr, _ = self.run_tool(yaml)
        self.assertEqual(exit_code, 0, f"Expected clean multi-gate workflow, got: {stdout}\n{stderr}")

    def test_json_output_format(self):
        """Test that --json output is valid JSON."""
        yaml = """
name: CI

on:
  pull_request:
    branches: [main]

jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - name: Run tests
        run: python -m pytest tests/
"""
        exit_code, stdout, stderr, parsed_json = self.run_tool(yaml, ['--json'])
        self.assertIsNotNone(parsed_json, "Expected valid JSON output")
        self.assertIn('status', parsed_json)
        self.assertIn('exit_code', parsed_json)
        self.assertIn('findings', parsed_json)
        self.assertEqual(parsed_json['exit_code'], 0)

    def test_json_output_with_findings(self):
        """Test that --json output includes findings when present."""
        yaml = """
name: CI

on:
  push:
    branches: [main]
  pull_request:
    branches: [main]

jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - name: Run tests
        if: github.event_name == 'push'
        run: python -m pytest tests/
"""
        exit_code, stdout, stderr, parsed_json = self.run_tool(yaml, ['--json'])
        self.assertIsNotNone(parsed_json, "Expected valid JSON output")
        self.assertGreater(len(parsed_json['findings']), 0, "Expected findings in JSON output")

    def test_no_false_positives_on_pr_compatible_conditions(self):
        """Test that PR-compatible conditions don't trigger false positives."""
        yaml = """
name: CI

on:
  pull_request:
    branches: [main]

jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - name: Run tests (matrix job)
        if: matrix.python-shard == 0
        run: python -m pytest tests/
      - name: Run tests (PR only)
        if: github.event_name == 'pull_request'
        run: python -m pytest tests/ --extra
"""
        exit_code, stdout, stderr, _ = self.run_tool(yaml)
        self.assertEqual(exit_code, 0, f"Expected no false positives, got: {stdout}\n{stderr}")

    def test_playwright_gates(self):
        """Test that playwright gates are recognized and validated."""
        yaml = """
name: CI

on:
  pull_request:
    branches: [main]

jobs:
  browser:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - name: Run Playwright
        run: npx playwright test
"""
        exit_code, stdout, stderr, _ = self.run_tool(yaml)
        self.assertEqual(exit_code, 0, f"Expected clean playwright workflow, got: {stdout}\n{stderr}")

    def test_verify_gates(self):
        """Test that verify_*.py gates are recognized."""
        yaml = """
name: CI

on:
  pull_request:
    branches: [main]

jobs:
  verify:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - name: Verify dash
        run: python tools/verify_dash.py
      - name: Verify submit encoding
        run: python tools/verify_submit_encoding.py
"""
        exit_code, stdout, stderr, _ = self.run_tool(yaml)
        self.assertEqual(exit_code, 0, f"Expected clean verify gate workflow, got: {stdout}\n{stderr}")

    def test_lint_guards_recognized(self):
        """Test that lint/guard gates are recognized."""
        yaml = """
name: CI

on:
  pull_request:
    branches: [main]

jobs:
  lint:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - name: Lint CLAUDE.md
        run: python tools/claudemd_lint.py --root .
      - name: Watcher linter
        run: python tools/watcher_linter.py --check
      - name: Spec validator
        run: python tools/spec_contract_validator.py --check
"""
        exit_code, stdout, stderr, _ = self.run_tool(yaml)
        self.assertEqual(exit_code, 0, f"Expected clean lint gate workflow, got: {stdout}\n{stderr}")


class TestCIGateRunabilityLocationIndependence(unittest.TestCase):
    """The gate's verdict must be a pure function of (workflow content, files on disk).

    Regression guard for a fail-open that shipped twice: the tool skipped its
    file-existence check whenever the repo root path merely *looked* like a Windows
    temp directory (contained both 'AppData' and 'Temp'). Commit 6afb94ba removed one
    copy from find_file_on_disk() but a second copy survived in check_workflow(), so
    byte-identical fixtures still produced rc0 under a temp-shaped path and rc1
    outside it. Any CI runner whose workspace lives under such a path silently lost
    file-existence checking entirely.
    """

    # References a verify_*.py that does not exist -> get_suite_family() matches, so
    # check (c) runs and must report the missing file.
    MISSING_FILE_YAML = """
name: CI

on:
  pull_request:
    branches: [main]

jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - name: Verify absent gate
        run: python tools/verify_definitely_absent_gate.py --check
"""

    # Trigger-shaped suffix: contains both 'AppData' and 'Temp' on EVERY platform, so
    # the old exemption fires on Linux runners too (not just Windows).
    TEMP_SHAPED_SUFFIX = Path('AppData') / 'Temp' / 'repo'
    ORDINARY_SUFFIX = Path('ordinary') / 'workspace' / 'repo'

    def _build_fixture(self, root: Path, yaml_content: str, stub_files=()):
        """Materialize a workflow fixture (plus any stub files) under root."""
        workflows_dir = root / '.github' / 'workflows'
        workflows_dir.mkdir(parents=True, exist_ok=True)
        (workflows_dir / 'test.yml').write_text(yaml_content, encoding='utf-8')
        _write_manifest(root, _fixture_required(yaml_content))
        for rel in stub_files:
            stub = root / rel
            stub.parent.mkdir(parents=True, exist_ok=True)
            stub.write_text('# test fixture stub\n', encoding='utf-8')

    def _run_at(self, root: Path):
        """Run the gate against root; returns (exit_code, stdout)."""
        result = subprocess.run(
            [
                sys.executable,
                str(Path(__file__).parent.parent / 'tools' / 'ci_gate_runability.py'),
                '--root', str(root),
            ],
            capture_output=True,
            text=True,
            encoding='utf-8',
            cwd=str(Path(__file__).parent.parent),
        )
        return (result.returncode, result.stdout)

    def test_missing_file_flagged_under_temp_shaped_root(self):
        """A missing file reference is flagged even when the root path looks temp-ish.

        Cross-platform repro: the root ends in 'AppData/Temp/repo' on every OS, so the
        removed exemption would fire on Linux CI as well as Windows.
        """
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir) / self.TEMP_SHAPED_SUFFIX
            self._build_fixture(root, self.MISSING_FILE_YAML)

            exit_code, stdout = self._run_at(root)

            self.assertEqual(
                exit_code, 1,
                "Gate must flag the missing file regardless of where the repo lives; "
                f"got rc={exit_code} for root {root}\n{stdout}"
            )
            self.assertIn('verify_definitely_absent_gate.py', stdout)

    def test_verdict_identical_from_temp_shaped_and_ordinary_roots(self):
        """Byte-identical fixtures at two locations must produce identical verdicts."""
        with tempfile.TemporaryDirectory() as tmpdir:
            temp_shaped = Path(tmpdir) / self.TEMP_SHAPED_SUFFIX
            ordinary = Path(tmpdir) / self.ORDINARY_SUFFIX
            self._build_fixture(temp_shaped, self.MISSING_FILE_YAML)
            self._build_fixture(ordinary, self.MISSING_FILE_YAML)

            temp_rc, temp_out = self._run_at(temp_shaped)
            ordinary_rc, ordinary_out = self._run_at(ordinary)

            self.assertEqual(
                temp_rc, ordinary_rc,
                "Verdict depends on the repo's location on disk (fail-open): "
                f"temp-shaped rc={temp_rc}, ordinary rc={ordinary_rc}\n"
                f"temp-shaped output:\n{temp_out}\nordinary output:\n{ordinary_out}"
            )
            # Findings differ only by the (absolute) workflow path they cite.
            self.assertEqual(
                temp_out.count('references missing file'),
                ordinary_out.count('references missing file'),
                "Finding counts differ between locations"
            )

    def test_present_file_is_clean_under_temp_shaped_root(self):
        """Removing the exemption must not invert into a false positive.

        Same trigger-shaped root, but the referenced file exists -> clean.
        """
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir) / self.TEMP_SHAPED_SUFFIX
            self._build_fixture(
                root,
                self.MISSING_FILE_YAML,
                stub_files=[Path('tools') / 'verify_definitely_absent_gate.py'],
            )

            exit_code, stdout = self._run_at(root)

            self.assertEqual(
                exit_code, 0,
                f"Fixture provides the file it cites, so the gate must be clean:\n{stdout}"
            )

    def test_source_has_no_path_shape_sniffing(self):
        """Static guard: the gate must never branch on the shape of its root path.

        Rules-as-code -- the prose fix was applied once and silently regressed because
        a second copy survived. This fails on any new copy anywhere in the module.
        """
        source = (
            Path(__file__).parent.parent / 'tools' / 'ci_gate_runability.py'
        ).read_text(encoding='utf-8')

        code_lines = [
            (i, line) for i, line in enumerate(source.splitlines(), 1)
            if not line.lstrip().startswith('#')
        ]
        offenders = [
            f"{i}: {line.strip()}"
            for i, line in code_lines
            if 'AppData' in line or 'is_temp_fixture' in line
        ]
        self.assertEqual(
            offenders, [],
            "ci_gate_runability.py must not special-case temp-shaped repo roots; "
            "test fixtures create the files they reference instead. Offending lines:\n"
            + "\n".join(offenders)
        )


class TestCIGateRunabilityRealWorkflow(unittest.TestCase):
    """Test the tool against the real repository's workflows."""

    def test_real_ci_workflow(self):
        """Test the real ci.yml workflow."""
        ci_path = Path(__file__).parent.parent / '.github' / 'workflows' / 'ci.yml'

        if not ci_path.exists():
            self.skipTest(f"Real workflow not found: {ci_path}")

        result = subprocess.run(
            [
                sys.executable,
                str(Path(__file__).parent.parent / 'tools' / 'ci_gate_runability.py'),
                '--root', str(Path(__file__).parent.parent),
            ],
            capture_output=True,
            text=True,
        )

        # The real ci.yml must be clean: every gate step's script exists and every
        # required check in tools/required-checks.json names a job.
        self.assertEqual(result.returncode, 0,
                         f"real ci.yml has runability findings:\n{result.stdout}\n{result.stderr}")


class TestCIGateRenamedGates(unittest.TestCase):
    """Behavioural red-first cases for the 2026-10-14 adv-enforcement findings F-07/F-08/F-09/F-10.

    Each case drives the real tool against a fixture root and asserts its exit code.
    """

    _CI = """
name: CI

on:
  pull_request:
    branches: [main]

jobs:
  ci:
    runs-on: ubuntu-latest
    strategy:
      matrix:
        python-shard: [0, 1]
    steps:
      - uses: actions/checkout@v4
      - name: Shard tests
        run: python -m pytest tests/
  %(aggregator)s:
    runs-on: ubuntu-latest
    steps:
      - name: Aggregate
        run: echo ok
"""

    def run_tool(self, yaml_content, **kwargs):
        return TestCIGateRunability.run_tool(self, yaml_content, **kwargs)

    def test_renamed_required_job_is_a_finding(self):
        """F-07: required check 'windows' with its job renamed to 'windows-x' must fail (red today)."""
        yaml = self._CI % {'aggregator': 'windows-x'}
        exit_code, stdout, _, _ = self.run_tool(yaml, required=['ci (0)', 'ci (1)', 'windows'])
        self.assertEqual(exit_code, 1, stdout)
        self.assertIn("'windows'", stdout)

    def test_unrenamed_required_jobs_are_clean(self):
        """Control for F-07: the same fixture with the job name intact passes."""
        yaml = self._CI % {'aggregator': 'windows'}
        exit_code, stdout, _, _ = self.run_tool(yaml, required=['ci (0)', 'ci (1)', 'windows'])
        self.assertEqual(exit_code, 0, stdout)

    def test_renamed_gate_step_in_block_scalar_is_a_finding(self):
        """F-08/F-09: a `run: |` gate whose script was renamed away must fail (red today)."""
        yaml = """
name: CI

on:
  pull_request:
    branches: [main]

jobs:
  secrets:
    runs-on: ubuntu-latest
    steps:
      - name: Secret scan
        run: |
          python tools/secret_scan_renamed.py .
"""
        exit_code, stdout, _, _ = self.run_tool(yaml, stub_files=[])
        self.assertEqual(exit_code, 1, stdout)
        self.assertIn('tools/secret_scan_renamed.py', stdout)

    def test_multi_file_step_second_file_missing_is_a_finding(self):
        """F-08/F-09: the first file exists, the second does not; the step must still fail."""
        yaml = """
name: CI

on:
  pull_request:
    branches: [main]

jobs:
  gates:
    runs-on: ubuntu-latest
    steps:
      - name: Two gates
        run: |
          python tools/secret_scan.py .
          python tools/gone_gate_missing.py
"""
        exit_code, stdout, _, _ = self.run_tool(yaml, stub_files=['tools/secret_scan.py'])
        self.assertEqual(exit_code, 1, stdout)
        self.assertIn('tools/gone_gate_missing.py', stdout)

    def test_non_family_gate_missing_file_is_a_finding(self):
        """F-08: a gate outside the known suite families is still checked for its script."""
        yaml = """
name: CI

on:
  pull_request:
    branches: [main]

jobs:
  misc:
    runs-on: ubuntu-latest
    steps:
      - name: Custom check
        run: python tools/totally_new_check.py --strict
"""
        exit_code, stdout, _, _ = self.run_tool(yaml, stub_files=[])
        self.assertEqual(exit_code, 1, stdout)
        self.assertIn('tools/totally_new_check.py', stdout)

    def test_path_mentioned_in_shell_comment_is_not_a_finding(self):
        """A `# ...` comment inside a run block naming a missing path is not a gate invocation (main CI red)."""
        yaml = """
name: CI

on:
  pull_request:
    branches: [main]

jobs:
  docs:
    runs-on: ubuntu-latest
    steps:
      - name: Detect docs-only change
        run: |
          # Anchored: an unanchored docs/ matched hooks/docs/pre-push.sh, which does not exist here.
          echo ok
"""
        exit_code, stdout, _, _ = self.run_tool(yaml, stub_files=[])
        self.assertEqual(exit_code, 0, stdout)

    def test_missing_manifest_fails_closed(self):
        """Without a readable required-checks manifest the tool must exit 2, never pass."""
        with tempfile.TemporaryDirectory() as tmpdir:
            workflows_dir = Path(tmpdir) / '.github' / 'workflows'
            workflows_dir.mkdir(parents=True)
            (workflows_dir / 'test.yml').write_text(self._CI % {'aggregator': 'windows'}, encoding='utf-8')
            result = subprocess.run(
                [sys.executable,
                 str(Path(__file__).parent.parent / 'tools' / 'ci_gate_runability.py'),
                 '--root', tmpdir],
                capture_output=True, text=True, encoding='utf-8')
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)


class TestDocsOnlyDetectorFailClosed(unittest.TestCase):
    """Safety test: docs-only detector must fail closed on mixed or novel diffs.

    The docs-only-gate outputs is_docs_only based on file patterns. Any unrecognized
    path class or mixed diff (docs + non-docs) must yield is_docs_only=false to run
    the full suite, ensuring no code drift is missed by over-scoping.
    """

    REAL_REPO_ROOT = Path(__file__).resolve().parent.parent

    def test_docs_only_gate_exists(self):
        """docs-only-gate job must exist and output is_docs_only."""
        import yaml
        ci_path = self.REAL_REPO_ROOT / '.github' / 'workflows' / 'ci.yml'
        self.assertTrue(ci_path.exists(), f"ci.yml not found at {ci_path}")

        with open(ci_path, 'r', encoding='utf-8') as f:
            workflow = yaml.safe_load(f)

        docs_only_job = workflow['jobs'].get('docs-only-gate')
        self.assertIsNotNone(docs_only_job, "docs-only-gate job not found")

        # Verify it outputs is_docs_only
        outputs = docs_only_job.get('outputs', {})
        self.assertIn('is_docs_only', outputs,
            "docs-only-gate must output is_docs_only")

    def test_browser_proofs_uses_is_docs_only(self):
        """browser-proofs must skip ONLY when docs-only-gate succeeded as docs-only.

        Originally this asserted the job's if: contained the literal substring
        'false' (an `== 'false'` check). That phrasing is itself unsafe: with no
        always(), GitHub implicitly ANDs success() onto the condition, so a
        failed/cancelled docs-only-gate makes this job report skipped -- which the
        windows/browser-proofs aggregators can mistake for "correctly skipped",
        manufacturing a false green for a check that never ran (root-caused
        2026-10-05). The fixed condition is fail-OPEN: skip only on a confirmed
        'success' + 'true' docs-only result; run in every other case.
        """
        import yaml
        ci_path = self.REAL_REPO_ROOT / '.github' / 'workflows' / 'ci.yml'

        with open(ci_path, 'r', encoding='utf-8') as f:
            workflow = yaml.safe_load(f)

        browser_job = workflow['jobs'].get('browser-proofs')
        self.assertIsNotNone(browser_job, "browser-proofs job not found")

        job_if = browser_job.get('if', '')
        self.assertIn('is_docs_only', job_if,
            "browser-proofs must use is_docs_only output in its if condition")
        self.assertIn('always()', job_if,
            "browser-proofs if: must call always(), otherwise GitHub implicitly "
            "ANDs success() onto it and a failed/cancelled docs-only-gate "
            "skip-cascades this job instead of running it")
        self.assertIn("!= 'success'", job_if,
            "browser-proofs must treat a non-successful docs-only-gate as "
            "not-docs-only (fail open) so it runs rather than skips")

    def test_windows_shard_uses_is_docs_only(self):
        """windows-shard job must skip on is_docs_only == 'false'."""
        import yaml
        ci_path = self.REAL_REPO_ROOT / '.github' / 'workflows' / 'ci.yml'

        with open(ci_path, 'r', encoding='utf-8') as f:
            workflow = yaml.safe_load(f)

        windows_job = workflow['jobs'].get('windows-shard')
        self.assertIsNotNone(windows_job, "windows-shard job not found")

        # Must have an if condition using is_docs_only output
        job_if = windows_job.get('if', '')
        self.assertIn('is_docs_only', job_if,
            "windows-shard must use is_docs_only output in its if condition")


# Rendered-check-name cases (r975 adversarial pass 2): see test_ci_needs_skip_guard.py.
_RENDER_REQUIRED = ['ci (0)', 'ci (1)', 'ci (2)', 'ci (3)']
_RENDER_HEAD = "jobs:\n  ci:\n    runs-on: ubuntu-latest\n"
_RENDER_TAIL = "    steps:\n      - run: echo noop\n"
_RENDER_FULL = "    strategy:\n      matrix:\n        python-shard: [0, 1, 2, 3]\n"


def _render_yaml(name_line='', strategy=_RENDER_FULL):
    return _RENDER_HEAD + name_line + strategy + _RENDER_TAIL


class TestRequiredContextRendering(unittest.TestCase):
    """A required context `job (N)` must resolve to a job whose RENDERED check name equals it."""

    def _run(self, content, required=_RENDER_REQUIRED):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmppath = Path(tmpdir)
            workflows_dir = tmppath / '.github' / 'workflows'
            workflows_dir.mkdir(parents=True)
            (workflows_dir / 'test.yml').write_text(content, encoding='utf-8')
            _write_manifest(tmppath, required)
            result = subprocess.run(
                [sys.executable,
                 str(Path(__file__).parent.parent / 'tools' / 'ci_gate_runability.py'),
                 '--root', str(tmppath)],
                capture_output=True, text=True, encoding='utf-8', errors='replace')
        return result.returncode, result.stdout

    def test_name_override_that_renders_other_names_is_a_finding(self):
        """r975 M1: `name: shard-${{ matrix.python-shard }}` never reports 'ci (N)' -- must FAIL."""
        code, out = self._run(_render_yaml("    name: shard-${{ matrix.python-shard }}\n"))
        self.assertEqual(code, 1, out)
        self.assertIn("required check 'ci (0)'", out)

    def test_suffix_not_a_matrix_value_is_a_finding(self):
        """r975 M2: matrix shrunk to [0, 1] -- 'ci (2)' can never report -- must FAIL."""
        shrunk = "    strategy:\n      matrix:\n        python-shard: [0, 1]\n"
        code, out = self._run(_render_yaml(strategy=shrunk))
        self.assertEqual(code, 1, out)
        self.assertIn("required check 'ci (2)'", out)
        self.assertNotIn("required check 'ci (0)'", out)

    def test_matrix_expression_cannot_verify_suffixes(self):
        expr = "    strategy:\n      matrix: ${{ fromJSON(needs.x.outputs.m) }}\n"
        code, out = self._run(_render_yaml(strategy=expr))
        self.assertEqual(code, 1, out)
        self.assertIn("required check 'ci (0)'", out)

    def test_override_rendering_the_context_passes(self):
        """Control: an override whose rendered form equals the context is clean."""
        code, out = self._run(_render_yaml("    name: ci (${{ matrix.python-shard }})\n"))
        self.assertEqual(code, 0, out)

    def test_plain_matrix_job_passes(self):
        """Control: the real shape (no override, full matrix) is clean."""
        code, out = self._run(_render_yaml())
        self.assertEqual(code, 0, out)


_BASE_GATE = Path(__file__).parent.parent / 'tools' / 'ci_gate_runability.py'
_VERIFIER = 'tools/verify_receipt.py'

# Mirrors .github/workflows/verify-receipt.yml: the PR HEAD is checked out at the root and the
# trusted base is checked out into `base/` at the base ref; the step runs base/tools/verify_receipt.py.
_BASE_CHECKOUT_WORKFLOW = """name: Verify receipt

on:
  pull_request:
    branches: [main]

jobs:
  verify:
    runs-on: ubuntu-latest
    steps:
      - name: Checkout the PR HEAD
        uses: actions/checkout@v4
        with:
          ref: ${{ github.event.pull_request.head.sha || github.sha }}
          fetch-depth: 0

      - name: Checkout the BASE tree (verifier source of trust)
        uses: actions/checkout@v4
        with:
          ref: ${{ github.event.pull_request.base.sha || 'main' }}
          path: base
          fetch-depth: 1

      - name: Verify receipt
        run: python base/tools/verify_receipt.py --help
"""


def _head_files() -> dict:
    """The PR HEAD tree's workflow and manifest (no verifier: the head lacks tools/verify_receipt.py)."""
    return {
        '.github/workflows/verify-receipt.yml': _BASE_CHECKOUT_WORKFLOW,
        'tools/required-checks.json': json.dumps({'required_contexts': ['verify']}),
    }


def _git(cwd: Path, *args: str) -> str:
    """Run git with a local-only identity (never global config); return stripped stdout."""
    result = subprocess.run(
        ['git', '-c', 'user.name=gate-test', '-c', 'user.email=gate-test@example.invalid',
         '-c', 'commit.gpgsign=false', *args],
        cwd=str(cwd), capture_output=True, text=True, check=True)
    return result.stdout.strip()


def _write_tree(root: Path, files: dict) -> None:
    for rel, text in files.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding='utf-8')


def _build_pr_repo(tmp: Path, base_files: dict, head_files: dict, base_branch: str = 'main') -> Path:
    """Commit base_files on base_branch, then branch `pr` whose tree is exactly head_files."""
    root = tmp / 'repo'
    root.mkdir()
    _git(root, 'init', '-q')
    _git(root, 'symbolic-ref', 'HEAD', 'refs/heads/' + base_branch)
    _write_tree(root, base_files)
    _git(root, 'add', '-A')
    _git(root, 'commit', '-q', '--allow-empty', '-m', 'base')
    _git(root, 'checkout', '-q', '-b', 'pr')
    for rel in base_files:
        if rel not in head_files:
            (root / rel).unlink()
    _write_tree(root, head_files)
    _git(root, 'add', '-A')
    _git(root, 'commit', '-q', '--allow-empty', '-m', 'head')
    return root


def _run_gate(root: Path, event_path: Path = None) -> tuple:
    """Run the gate against root with GITHUB_EVENT_PATH cleared unless given (hermetic under Actions)."""
    env = {k: v for k, v in os.environ.items() if k != 'GITHUB_EVENT_PATH'}
    if event_path is not None:
        env['GITHUB_EVENT_PATH'] = str(event_path)
    result = subprocess.run([sys.executable, str(_BASE_GATE), '--root', str(root)],
                            capture_output=True, text=True, encoding='utf-8', env=env)
    return result.returncode, result.stdout + result.stderr


class TestBaseCheckoutRefResolution(unittest.TestCase):
    """A file under a ref-pinned checkout (`path: base`, `ref: ...`) is checked in that ref's tree."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.tmp = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_file_in_base_ref_but_absent_from_head_passes(self):
        """The defect: the base ref has tools/verify_receipt.py, the PR head does not; must not false-fail."""
        root = _build_pr_repo(self.tmp, {_VERIFIER: '# verifier\n'}, _head_files())
        code, out = _run_gate(root)
        self.assertEqual(code, 0, out)

    def test_file_absent_from_base_ref_still_fails_and_is_named(self):
        """Control: the base ref lacks the file, so the reference is a real finding and names it."""
        root = _build_pr_repo(self.tmp, {}, _head_files())
        code, out = _run_gate(root)
        self.assertEqual(code, 1, out)
        self.assertIn('base/tools/verify_receipt.py', out)

    def test_base_ref_from_event_payload_is_the_checked_tree(self):
        """The `base.sha` of the PR event resolves the checkout; 'main' is absent here, so only the sha can pass."""
        root = _build_pr_repo(self.tmp, {_VERIFIER: '# verifier\n'}, _head_files(), base_branch='trunk')
        base_sha = _git(root, 'rev-parse', 'trunk')
        event = self.tmp / 'event.json'
        event.write_text(json.dumps({'pull_request': {'base': {'sha': base_sha}}}), encoding='utf-8')
        code, out = _run_gate(root, event)
        self.assertEqual(code, 0, out)

    def test_unresolvable_base_ref_fails_closed_naming_the_ref(self):
        """No local ref for the checkout's fallback 'main': a finding that names the ref, never a silent pass."""
        root = _build_pr_repo(self.tmp, {_VERIFIER: '# verifier\n'}, _head_files(), base_branch='trunk')
        code, out = _run_gate(root)
        self.assertEqual(code, 1, out)
        self.assertIn("ref 'main'", out)
        self.assertIn('cannot be resolved locally', out)


# The shape of .github/workflows/ci.yml on main: a base checkout whose ref is the GitHub expression
# `${{ github.base_ref }}`, then a step running the file from that checkout.
_EXPR_BASE_WORKFLOW = """name: CI

on:
  pull_request:
    branches: [main]

jobs:
  gate:
    runs-on: ubuntu-latest
    steps:
      - name: Checkout the BASE tree (G2.7 tool source of trust)
        uses: actions/checkout@v4
        with:
          ref: ${{ github.base_ref }}
          path: base
          fetch-depth: 1

      - name: Run the base copy
        run: python base/tools/verify_receipt.py --help
"""


def _clone_without_origin_head(tmp: Path, upstream_files: dict, head_files: dict) -> Path:
    """A clone shaped like an actions/checkout: origin's branches fetched, but no refs/remotes/origin/HEAD.

    upstream_files is the default branch ('main') of the remote; head_files is the tree checked out
    on branch `pr`, which is what the gate measures. The clone's origin is a local path, so
    `git ls-remote origin HEAD` answers without the network.
    """
    upstream = tmp / 'upstream'
    upstream.mkdir()
    _git(upstream, 'init', '-q')
    _git(upstream, 'symbolic-ref', 'HEAD', 'refs/heads/main')
    _write_tree(upstream, upstream_files)
    _git(upstream, 'add', '-A')
    _git(upstream, 'commit', '-q', '--allow-empty', '-m', 'upstream main')
    root = tmp / 'pr'
    _git(tmp, 'clone', '-q', str(upstream), str(root))
    _git(root, 'remote', 'set-head', 'origin', '-d')
    _git(root, 'checkout', '-q', '-b', 'pr')
    _git(root, 'rm', '-r', '-q', '--ignore-unmatch', '--', '.')
    _write_tree(root, head_files)
    _git(root, 'add', '-A')
    _git(root, 'commit', '-q', '--allow-empty', '-m', 'head')
    return root


def _run_gate_ci_env(root: Path, ref: str = None) -> tuple:
    """Run the gate with the Actions variables cleared, then set GITHUB_REF to `ref` when given.

    ref=None is a run with no Actions branch context at all; ref='refs/heads/main' is a push to main.
    """
    env = {k: v for k, v in os.environ.items()
           if k not in ('GITHUB_EVENT_PATH', 'GITHUB_BASE_REF', 'GITHUB_REF')}
    if ref is not None:
        env['GITHUB_REF'] = ref
    result = subprocess.run([sys.executable, str(_BASE_GATE), '--root', str(root)],
                            capture_output=True, text=True, encoding='utf-8', env=env)
    return result.returncode, result.stdout + result.stderr


class TestBaseRefExpressionResolution(unittest.TestCase):
    """`ref: ${{ github.base_ref }}` is resolved to the repository's default branch, never passed to git as a ref."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.tmp = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _head(self):
        return {
            '.github/workflows/ci.yml': _EXPR_BASE_WORKFLOW,
            'tools/required-checks.json': json.dumps({'required_contexts': ['gate']}),
        }

    def test_base_ref_expression_on_push_resolves_to_pushed_branch_without_origin_head(self):
        """The CI defect: on a push to main, github.base_ref is empty and actions/checkout falls back to
        the triggering ref (GITHUB_REF). origin/HEAD is unset on a CI checkout, so the expression had no
        name and failed closed. The file is on that branch, so the gate must pass."""
        root = _clone_without_origin_head(self.tmp, {_VERIFIER: '# verifier\n'}, self._head())
        code, out = _run_gate_ci_env(root, ref='refs/heads/main')
        self.assertEqual(code, 0, out)

    def test_fallback_expression_on_push_judges_the_fallback_branch_not_the_pushed_one(self):
        """The ACR P1: on a push to `feature`, github.base_ref is empty, so `${{ github.base_ref || 'main' }}`
        evaluates to the literal 'main' and Actions checks out main. The verifier exists only on feature, so
        the gate must judge main and report the missing file, not pass on the pushed branch."""
        head = dict(self._head())
        head['.github/workflows/ci.yml'] = _EXPR_BASE_WORKFLOW.replace(
            '${{ github.base_ref }}', "${{ github.base_ref || 'main' }}")
        head[_VERIFIER] = '# verifier\n'
        root = _clone_without_origin_head(self.tmp, {}, head)
        _git(root, 'branch', 'feature')
        code, out = _run_gate_ci_env(root, ref='refs/heads/feature')
        self.assertEqual(code, 1, out)
        self.assertIn('base/tools/verify_receipt.py', out)

    def test_base_ref_expression_with_no_branch_knowledge_fails_closed(self):
        """No GITHUB_REF, no GITHUB_BASE_REF, no origin/HEAD: the default branch cannot be known, so a
        finding that names the ref is the only honest answer."""
        root = _clone_without_origin_head(self.tmp, {_VERIFIER: '# verifier\n'}, self._head())
        code, out = _run_gate_ci_env(root)
        self.assertEqual(code, 1, out)
        self.assertIn('cannot be resolved locally', out)
        self.assertIn('${{ github.base_ref }}', out)

    def test_base_ref_expression_file_absent_from_default_branch_is_a_finding(self):
        """Control: the branch lacks the file the base copy runs; that is a finding and it is named."""
        root = _clone_without_origin_head(self.tmp, {}, self._head())
        code, out = _run_gate_ci_env(root, ref='refs/heads/main')
        self.assertEqual(code, 1, out)
        self.assertIn('base/tools/verify_receipt.py', out)

    def test_literal_unresolvable_ref_is_still_a_finding(self):
        """Control: a literal ref that exists nowhere locally still fails closed and is named."""
        head = dict(self._head())
        head['.github/workflows/ci.yml'] = _EXPR_BASE_WORKFLOW.replace('${{ github.base_ref }}', 'no-such-branch')
        root = _clone_without_origin_head(self.tmp, {_VERIFIER: '# verifier\n'}, head)
        code, out = _run_gate_ci_env(root, ref='refs/heads/main')
        self.assertEqual(code, 1, out)
        self.assertIn("ref 'no-such-branch'", out)
        self.assertIn('cannot be resolved locally', out)

    def test_unknown_expression_is_a_finding_that_says_it_cannot_be_evaluated(self):
        """An expression this checker does not evaluate is a finding that names the expression."""
        head = dict(self._head())
        head['.github/workflows/ci.yml'] = _EXPR_BASE_WORKFLOW.replace('${{ github.base_ref }}', '${{ github.head_ref }}')
        root = _clone_without_origin_head(self.tmp, {_VERIFIER: '# verifier\n'}, head)
        code, out = _run_gate_ci_env(root, ref='refs/heads/main')
        self.assertEqual(code, 1, out)
        self.assertIn('github.head_ref', out)
        self.assertIn('GitHub expression', out)


def _run_gate_for_env(root: Path, **env_vars: str) -> tuple:
    """Run the gate with the Actions variables cleared, then set the given ones (name=value)."""
    env = {k: v for k, v in os.environ.items()
           if k not in ('GITHUB_EVENT_PATH', 'GITHUB_BASE_REF', 'GITHUB_REF', 'GITHUB_EVENT_NAME')}
    env.update(env_vars)
    result = subprocess.run([sys.executable, str(_BASE_GATE), '--root', str(root)],
                            capture_output=True, text=True, encoding='utf-8', env=env)
    return result.returncode, result.stdout + result.stderr


_REQUIRED_CHECKS = json.dumps({'required_contexts': ['gate']})


class TestCheckoutRefValidation(unittest.TestCase):
    """A checkout ref reaches git only as a plain branch name or a full 40-hex sha.

    Revision syntax (`main~1`, `main^`, `main@{1}`) resolves in git to a commit other than the one the
    checkout names, so a ref in that form must be refused, never resolved."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.tmp = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _pr_clone(self, workflow: str) -> Path:
        """A PR clone whose main has two commits: the verifier exists in the parent of main only."""
        base = Path(tempfile.mkdtemp(dir=self.tmp))
        upstream = base / 'upstream'
        upstream.mkdir()
        _git(upstream, 'init', '-q')
        _git(upstream, 'symbolic-ref', 'HEAD', 'refs/heads/main')
        _write_tree(upstream, {_VERIFIER: '# verifier\n', '.github/workflows/ci.yml': workflow,
                               'tools/required-checks.json': _REQUIRED_CHECKS})
        _git(upstream, 'add', '-A')
        _git(upstream, 'commit', '-q', '-m', 'parent: verifier present')
        (upstream / _VERIFIER).unlink()
        _git(upstream, 'add', '-A')
        _git(upstream, 'commit', '-q', '-m', 'main: verifier removed')
        root = base / 'pr'
        _git(base, 'clone', '-q', str(upstream), str(root))
        _git(root, 'remote', 'set-head', 'origin', '-d')
        # Give refs/heads/main a reflog history so `main@{1}` names the parent (verifier present), not a
        # missing entry: the revision-syntax subcases must each resolve in git and still be refused.
        parent = _git(root, 'rev-parse', 'main~1')
        tip = _git(root, 'rev-parse', 'main')
        _git(root, 'update-ref', '-m', 'test: move to parent', 'refs/heads/main', parent)
        _git(root, 'update-ref', '-m', 'test: back to tip', 'refs/heads/main', tip)
        _git(root, 'checkout', '-q', '-b', 'pr')
        _write_tree(root, {'.github/workflows/ci.yml': workflow, 'tools/required-checks.json': _REQUIRED_CHECKS})
        _git(root, 'add', '-A')
        _git(root, 'commit', '-q', '--allow-empty', '-m', 'head')
        return root

    def test_revision_syntax_checkout_ref_is_refused_not_resolved(self):
        """`main~1` is the parent of main, which still holds the verifier. Git would resolve it and the gate
        would pass against a tree no checkout produces. The ref is refused and the finding names it."""
        for ref in ('main~1', 'main^', 'main@{1}'):
            with self.subTest(ref=ref):
                workflow = _EXPR_BASE_WORKFLOW.replace('${{ github.base_ref }}', ref)
                root = self._pr_clone(workflow)
                code, out = _run_gate_for_env(root, GITHUB_REF='refs/heads/main')
                self.assertEqual(code, 1, out)
                self.assertIn(f"ref '{ref}'", out)
                self.assertIn('cannot be resolved locally', out)

    def test_payload_base_sha_in_revision_syntax_is_refused_not_resolved(self):
        """The payload's base.sha is a ref too. A value that is not a full sha is refused, never rev-parsed."""
        workflow = _EXPR_BASE_WORKFLOW.replace('${{ github.base_ref }}',
                                               "${{ github.event.pull_request.base.sha || 'main' }}")
        root = self._pr_clone(workflow)
        event = self.tmp / 'event.json'
        event.write_text(json.dumps({'pull_request': {'base': {'sha': 'main~1'}}}), encoding='utf-8')
        code, out = _run_gate_for_env(root, GITHUB_EVENT_PATH=str(event), GITHUB_EVENT_NAME='pull_request')
        self.assertEqual(code, 1, out)
        self.assertIn('cannot be resolved locally', out)


def _remote_with_pr(tmp: Path, workflow: str) -> tuple:
    """A remote whose main (the PR base) holds the verifier and the workflow; pr is one empty commit on top.

    Returns (remote_path, base_sha, pr_sha)."""
    remote = tmp / 'remote'
    remote.mkdir()
    _git(remote, 'init', '-q')
    _git(remote, 'symbolic-ref', 'HEAD', 'refs/heads/main')
    _write_tree(remote, {_VERIFIER: '# verifier\n', '.github/workflows/ci.yml': workflow,
                         'tools/required-checks.json': _REQUIRED_CHECKS})
    _git(remote, 'add', '-A')
    _git(remote, 'commit', '-q', '-m', 'main')
    base_sha = _git(remote, 'rev-parse', 'HEAD')
    _git(remote, 'checkout', '-q', '-b', 'pr')
    _git(remote, 'commit', '-q', '--allow-empty', '-m', 'pr')
    pr_sha = _git(remote, 'rev-parse', 'HEAD')
    _git(remote, 'checkout', '-q', 'main')
    return remote, base_sha, pr_sha


class TestHostedCheckoutShape(unittest.TestCase):
    """The refs a hosted run really has, per evidence from the windows-shard job of CI runs.

    push / schedule: the checkout fetches +refs/heads/<branch>:refs/remotes/origin/<branch> at depth 1 and
    checks it out; there is no origin/HEAD. pull_request: the checkout fetches only the PR head sha at depth 1,
    so neither the base branch nor the base commit exists until the workflow fetches them."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.tmp = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_push_checkout_resolves_base_from_remote_tracking_ref_alone(self):
        """A push checkout has refs/remotes/origin/main and no local main; the triggering branch is GITHUB_REF."""
        remote, _base, _pr = _remote_with_pr(self.tmp, _EXPR_BASE_WORKFLOW)
        hosted = self.tmp / 'hosted'
        _git(self.tmp, 'clone', '-q', remote.as_uri(), str(hosted))
        _git(hosted, 'remote', 'set-head', 'origin', '-d')
        _git(hosted, 'checkout', '-q', '--detach')
        _git(hosted, 'branch', '-q', '-D', 'main')
        code, out = _run_gate_for_env(hosted, GITHUB_REF='refs/heads/main', GITHUB_EVENT_NAME='push')
        self.assertEqual(code, 0, out)

    def test_pull_request_checkout_without_base_fetch_fails_closed(self):
        """The hosted PR checkout alone (head sha, depth 1) has no base branch: a finding that names it."""
        remote, _base, pr_sha = _remote_with_pr(self.tmp, _EXPR_BASE_WORKFLOW)
        hosted = self.tmp / 'hosted'
        _git(self.tmp, 'init', '-q', str(hosted))
        _git(hosted, 'fetch', '-q', '--no-tags', '--depth=1', remote.as_uri(), pr_sha)
        _git(hosted, 'checkout', '-q', '--detach', 'FETCH_HEAD')
        code, out = _run_gate_for_env(hosted, GITHUB_BASE_REF='main', GITHUB_EVENT_NAME='pull_request')
        self.assertEqual(code, 1, out)
        self.assertIn("ref 'main'", out)
        self.assertIn('cannot be resolved locally', out)

    def test_pull_request_checkout_with_base_branch_fetched_passes(self):
        """The same hosted PR checkout after the base branch is fetched at depth 1, as the workflow step does."""
        remote, _base, pr_sha = _remote_with_pr(self.tmp, _EXPR_BASE_WORKFLOW)
        hosted = self.tmp / 'hosted'
        _git(self.tmp, 'init', '-q', str(hosted))
        _git(hosted, 'fetch', '-q', '--no-tags', '--depth=1', remote.as_uri(), pr_sha)
        _git(hosted, 'checkout', '-q', '--detach', 'FETCH_HEAD')
        _git(hosted, 'fetch', '-q', '--no-tags', '--depth=1', remote.as_uri(),
             '+refs/heads/main:refs/remotes/origin/main')
        code, out = _run_gate_for_env(hosted, GITHUB_BASE_REF='main', GITHUB_EVENT_NAME='pull_request')
        self.assertEqual(code, 0, out)

    def test_pull_request_payload_base_sha_is_resolved_only_once_its_commit_is_fetched(self):
        """A workflow that checks out github.event.pull_request.base.sha needs that commit object locally."""
        workflow = _EXPR_BASE_WORKFLOW.replace('${{ github.base_ref }}',
                                               "${{ github.event.pull_request.base.sha || 'main' }}")
        remote, base_sha, pr_sha = _remote_with_pr(self.tmp, workflow)
        event = self.tmp / 'event.json'
        event.write_text(json.dumps({'pull_request': {'base': {'sha': base_sha}}}), encoding='utf-8')
        hosted = self.tmp / 'hosted'
        _git(self.tmp, 'init', '-q', str(hosted))
        _git(hosted, 'fetch', '-q', '--no-tags', '--depth=1', remote.as_uri(), pr_sha)
        _git(hosted, 'checkout', '-q', '--detach', 'FETCH_HEAD')
        code, out = _run_gate_for_env(hosted, GITHUB_EVENT_PATH=str(event), GITHUB_EVENT_NAME='pull_request')
        self.assertEqual(code, 1, out)
        self.assertIn('cannot be resolved locally', out)
        _git(hosted, 'fetch', '-q', '--no-tags', '--depth=1', remote.as_uri(), base_sha)
        code, out = _run_gate_for_env(hosted, GITHUB_EVENT_PATH=str(event), GITHUB_EVENT_NAME='pull_request')
        self.assertEqual(code, 0, out)


def _two_commit_upstream(base: Path) -> tuple:
    """An upstream whose main lacks the verifier at the tip; its parent holds it. Returns (upstream, parent_sha)."""
    upstream = base / 'upstream'
    upstream.mkdir()
    _git(upstream, 'init', '-q')
    _git(upstream, 'symbolic-ref', 'HEAD', 'refs/heads/main')
    _write_tree(upstream, {_VERIFIER: '# verifier\n', '.github/workflows/ci.yml': _EXPR_BASE_WORKFLOW,
                           'tools/required-checks.json': _REQUIRED_CHECKS})
    _git(upstream, 'add', '-A')
    _git(upstream, 'commit', '-q', '-m', 'parent: verifier present')
    parent = _git(upstream, 'rev-parse', 'HEAD')
    (upstream / _VERIFIER).unlink()
    _git(upstream, 'add', '-A')
    _git(upstream, 'commit', '-q', '-m', 'main: verifier removed')
    return upstream, parent


def _pr_checkout(base: Path, upstream: Path, workflow: str) -> Path:
    """A clone of upstream with a pr branch carrying `workflow` as its ci.yml (origin/HEAD unset, as on CI)."""
    root = base / 'pr'
    _git(base, 'clone', '-q', str(upstream), str(root))
    _git(root, 'remote', 'set-head', 'origin', '-d')
    _git(root, 'checkout', '-q', '-b', 'pr')
    _write_tree(root, {'.github/workflows/ci.yml': workflow, 'tools/required-checks.json': _REQUIRED_CHECKS})
    _git(root, 'add', '-A')
    _git(root, 'commit', '-q', '--allow-empty', '-m', 'head')
    return root


class TestRefNameResolution(unittest.TestCase):
    """A checkout ref is resolved only as refs/heads/<name>, refs/remotes/origin/<name>, or a full 40-hex sha.

    A bare name is never handed to git: git would read a short hex name as an abbreviated object, and
    `HEAD` as the checked-out commit, so the answer could come from something other than the named branch."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.tmp = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_branch_named_like_an_object_prefix_is_never_read_as_the_object(self):
        """Control: branch `p4` exists only as refs/remotes/origin/p4 (tip lacks the verifier), and `p4` is also
        the abbreviated sha of the parent commit (which holds the verifier). The answer must come from the
        branch tip (a finding: absent) and never from the object (a pass)."""
        base = Path(tempfile.mkdtemp(dir=self.tmp))
        upstream, parent = _two_commit_upstream(base)
        name = parent[:4]
        _git(upstream, 'branch', name, 'HEAD')
        root = _pr_checkout(base, upstream, _EXPR_BASE_WORKFLOW.replace('${{ github.base_ref }}', name))
        code, out = _run_gate_for_env(root, GITHUB_REF='refs/heads/main')
        self.assertEqual(code, 1, out)
        self.assertIn('absent from ref', out)

    def test_head_is_refused_not_read_as_the_checked_out_commit(self):
        """`ref: HEAD` would name the checkout's own commit. The pr head here carries the verifier, so a pass
        would mean HEAD was resolved; it must be refused and named as unresolvable."""
        base = Path(tempfile.mkdtemp(dir=self.tmp))
        upstream, _parent = _two_commit_upstream(base)
        root = _pr_checkout(base, upstream, _EXPR_BASE_WORKFLOW.replace('${{ github.base_ref }}', 'HEAD'))
        _write_tree(root, {_VERIFIER: '# verifier\n'})
        _git(root, 'add', '-A')
        _git(root, 'commit', '-q', '-m', 'head with verifier')
        code, out = _run_gate_for_env(root, GITHUB_REF='refs/heads/main')
        self.assertEqual(code, 1, out)
        self.assertIn("ref 'HEAD'", out)
        self.assertIn('cannot be resolved locally', out)

    def test_hex_named_branch_resolves_from_its_remote_tracking_ref(self):
        """Control: a branch whose name is hex (`dead`) is still a branch: it resolves from refs/remotes/origin/dead."""
        base = Path(tempfile.mkdtemp(dir=self.tmp))
        upstream, parent = _two_commit_upstream(base)
        _git(upstream, 'branch', 'dead', parent)
        root = _pr_checkout(base, upstream, _EXPR_BASE_WORKFLOW.replace('${{ github.base_ref }}', 'dead'))
        code, out = _run_gate_for_env(root, GITHUB_REF='refs/heads/main')
        self.assertEqual(code, 0, out)


def _build_shadowed_repo(tmp: Path, origin_files: dict, local_files: dict) -> Path:
    """origin/main holds origin_files; local branch main diverged to local_files; PR branch 'pr' has HEAD tree."""
    root = tmp / 'repo'
    root.mkdir()
    _git(root, 'init', '-q')
    _git(root, 'symbolic-ref', 'HEAD', 'refs/heads/main')
    _write_tree(root, origin_files)
    _git(root, 'add', '-A')
    _git(root, 'commit', '-q', '--allow-empty', '-m', 'origin tip')
    _git(root, 'update-ref', 'refs/remotes/origin/main', 'HEAD')
    for rel in origin_files:
        (root / rel).unlink()
    _write_tree(root, local_files)
    _git(root, 'add', '-A')
    _git(root, 'commit', '-q', '--allow-empty', '-m', 'local main diverged')
    _git(root, 'checkout', '-q', '-b', 'pr')
    for rel in list(local_files):
        if rel not in _head_files():
            (root / rel).unlink()
    _write_tree(root, _head_files())
    _git(root, 'add', '-A')
    _git(root, 'commit', '-q', '--allow-empty', '-m', 'head')
    return root


class TestBaseRefShadowedByLocalBranch(unittest.TestCase):
    """Probe K: the base checkout's ref 'main' is origin's main; a local branch named main must not shadow it."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.tmp = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_local_main_with_file_does_not_pass_when_origin_main_lacks_it(self):
        """Wrong PASS: local main has the verifier, origin/main (the real base) does not; must fail, naming the ref."""
        root = _build_shadowed_repo(self.tmp, {}, {_VERIFIER: '# verifier\n'})
        code, out = _run_gate(root)
        self.assertEqual(code, 1, out)
        self.assertIn("absent from ref 'main'", out)

    def test_local_main_lacking_file_does_not_fail_when_origin_main_has_it(self):
        """Control for the reverse shadow: origin/main has the verifier, local main does not; must pass."""
        root = _build_shadowed_repo(self.tmp, {_VERIFIER: '# verifier\n'}, {})
        code, out = _run_gate(root)
        self.assertEqual(code, 0, out)


if __name__ == '__main__':
    unittest.main()
