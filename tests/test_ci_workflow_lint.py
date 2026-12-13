"""
Test suite for ci_workflow_lint.py

Tests verify that the linter correctly detects:
  1. npm ci steps without package-lock.json (the exact bug from wave-rc5)
  2. Test scripts defined in package.json but not invoked by workflows
  3. YAML parse errors
  4. File reference issues (best-effort)

Fixture-root isolated tests using tempfile to avoid pollution.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TOOLS_DIR = Path(__file__).resolve().parent.parent / "tools"
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import ci_workflow_lint


class CIWorkflowLintTest(unittest.TestCase):
    """Test ci_workflow_lint functionality."""

    def setUp(self):
        """Create isolated fixture root with .github/workflows directory."""
        self.fixture_root = Path(tempfile.mkdtemp(prefix="ci-lint-test-"))
        self.workflows_dir = self.fixture_root / ".github" / "workflows"
        self.workflows_dir.mkdir(parents=True)

    def tearDown(self):
        """Clean up fixture root."""
        if self.fixture_root.exists():
            shutil.rmtree(self.fixture_root)

    def _write_workflow(self, filename, content):
        """Write a workflow file to the fixtures directory."""
        workflow_path = self.workflows_dir / filename
        workflow_path.write_text(content, encoding='utf-8')
        return workflow_path

    def _write_package_json(self, subdir, data):
        """Write a package.json file to a subdirectory."""
        pkg_dir = self.fixture_root / subdir
        pkg_dir.mkdir(parents=True, exist_ok=True)
        pkg_file = pkg_dir / "package.json"
        pkg_file.write_text(json.dumps(data, indent=2), encoding='utf-8')
        return pkg_file

    def _write_package_lock(self, subdir):
        """Write an empty package-lock.json file."""
        pkg_dir = self.fixture_root / subdir
        pkg_dir.mkdir(parents=True, exist_ok=True)
        lock_file = pkg_dir / "package-lock.json"
        lock_file.write_text("{}\n", encoding='utf-8')
        return lock_file

    def test_npm_ci_without_lockfile_bug(self):
        """
        Reproduce the exact bug from wave-rc5: npm ci without package-lock.json.

        A workflow step runs "npm ci" at the repo root, but there's no
        package-lock.json at the root. This should be caught as a finding.
        """
        # Write the root package.json
        self._write_package_json(".", {"name": "test", "scripts": {}})

        # Write a workflow with npm ci but no package-lock.json at root
        workflow_content = """
name: CI

jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - name: Checkout
        uses: actions/checkout@v7

      - name: Install dependencies
        run: npm ci
"""
        self._write_workflow("ci.yml", workflow_content)

        # Run linter
        exit_code, findings = ci_workflow_lint.lint_workflows(str(self.fixture_root))

        # Should find the issue
        self.assertEqual(exit_code, 1)
        self.assertTrue(any("npm ci" in f for f in findings),
                       f"Expected npm ci finding, got: {findings}")
        self.assertTrue(any("package-lock.json" in f for f in findings),
                       f"Expected package-lock.json finding, got: {findings}")

    def test_npm_ci_with_lockfile_passes(self):
        """
        npm ci with package-lock.json present should pass.
        """
        # Write root package.json and package-lock.json
        self._write_package_json(".", {"name": "test", "scripts": {}})
        self._write_package_lock(".")

        # Write workflow with npm ci
        workflow_content = """
name: CI

jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - name: Checkout
        uses: actions/checkout@v7

      - name: Install
        run: npm ci
"""
        self._write_workflow("ci.yml", workflow_content)

        # Run linter
        exit_code, findings = ci_workflow_lint.lint_workflows(str(self.fixture_root))

        # Should pass (no npm ci findings)
        npm_ci_findings = [f for f in findings if "npm ci" in f and "package-lock" in f]
        self.assertFalse(npm_ci_findings, f"Should not find npm ci issues, got: {npm_ci_findings}")

    def test_npm_ci_with_working_directory(self):
        """
        npm ci with working-directory should check lockfile in that directory.
        """
        # Write root package.json (no lockfile)
        self._write_package_json(".", {"name": "root", "scripts": {}})

        # Write ui/web package.json and lockfile
        self._write_package_json("ui/web", {"name": "ui", "scripts": {}})
        self._write_package_lock("ui/web")

        # Write workflow with working-directory
        workflow_content = """
name: CI

jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - name: Build UI
        working-directory: ui/web
        run: npm ci
"""
        self._write_workflow("ci.yml", workflow_content)

        # Run linter
        exit_code, findings = ci_workflow_lint.lint_workflows(str(self.fixture_root))

        # Should pass because package-lock.json exists in ui/web
        npm_ci_findings = [f for f in findings if "npm ci" in f and "package-lock" in f]
        self.assertFalse(npm_ci_findings, f"Should not find npm ci issues, got: {npm_ci_findings}")

    def test_npm_ci_with_cd_in_run(self):
        """
        npm ci after cd should check lockfile in the cd directory.
        """
        # Write root and ui/web
        self._write_package_json(".", {"name": "root", "scripts": {}})
        self._write_package_json("ui/web", {"name": "ui", "scripts": {}})
        self._write_package_lock("ui/web")

        # Write workflow with cd in run
        workflow_content = """
name: CI

jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - name: Build UI
        run: |
          cd ui/web
          npm ci
"""
        self._write_workflow("ci.yml", workflow_content)

        # Run linter
        exit_code, findings = ci_workflow_lint.lint_workflows(str(self.fixture_root))

        # Should pass because package-lock.json exists in ui/web
        npm_ci_findings = [f for f in findings if "npm ci" in f and "package-lock" in f]
        self.assertFalse(npm_ci_findings, f"Should not find npm ci issues, got: {npm_ci_findings}")

    def test_test_script_not_invoked(self):
        """
        Test scripts in package.json but not run by workflows should be flagged.
        """
        # Write package.json with test:py
        self._write_package_json(".", {
            "name": "test",
            "scripts": {
                "test:py": "python -m unittest",
                "test:node": "node --test"
            }
        })

        # Write workflow that only runs test:node
        workflow_content = """
name: CI

jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - name: Run Node tests
        run: npm run test:node
"""
        self._write_workflow("ci.yml", workflow_content)

        # Run linter
        exit_code, findings = ci_workflow_lint.lint_workflows(str(self.fixture_root))

        # Should find that test:py is not invoked
        self.assertEqual(exit_code, 1)
        self.assertTrue(any("test:py" in f and "not invoked" in f for f in findings),
                       f"Expected test:py not invoked, got: {findings}")

    def test_all_test_scripts_invoked(self):
        """
        When all test scripts are invoked, linter should pass (for that check).
        """
        # Write package.json with test scripts
        self._write_package_json(".", {
            "name": "test",
            "scripts": {
                "test:py": "python -m unittest",
                "test:node": "node --test",
                "test:sh": "bash tests/test.sh"
            }
        })

        # Write workflow that runs all three
        workflow_content = """
name: CI

jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - name: Run Python tests
        run: python -m unittest discover

      - name: Run Node tests
        run: npm run test:node

      - name: Run Shell tests
        run: bash tests/test.sh
"""
        self._write_workflow("ci.yml", workflow_content)

        # Run linter
        exit_code, findings = ci_workflow_lint.lint_workflows(str(self.fixture_root))

        # No test coverage findings expected
        test_coverage_findings = [f for f in findings if "not invoked" in f]
        self.assertFalse(test_coverage_findings,
                        f"Should not find test coverage issues, got: {test_coverage_findings}")

    def test_yaml_parse_error(self):
        """
        Invalid YAML should be caught.
        """
        # Write invalid YAML (unmatched bracket in mapping)
        workflow_content = """
name: CI
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - name: Invalid YAML
        run: echo "hello"
        invalid: [unclosed bracket
"""
        self._write_workflow("ci.yml", workflow_content)

        # Run linter
        exit_code, findings = ci_workflow_lint.lint_workflows(str(self.fixture_root))

        # Should find parse error
        self.assertEqual(exit_code, 1)
        self.assertTrue(any("parse" in f.lower() or "YAML" in f for f in findings),
                       f"Expected YAML parse error, got: {findings}")

    def test_json_output(self):
        """
        JSON output format should include exit_code and findings.
        """
        # Write a simple workflow with an issue
        self._write_package_json(".", {
            "name": "test",
            "scripts": {"test:py": "python -m unittest"}
        })

        workflow_content = """
name: CI
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - name: No tests run
        run: echo "hello"
"""
        self._write_workflow("ci.yml", workflow_content)

        # Run linter with JSON output
        exit_code, findings = ci_workflow_lint.lint_workflows(str(self.fixture_root), json_output=True)

        # Check that findings are returned as strings (they're already formatted)
        self.assertEqual(exit_code, 1)
        self.assertTrue(len(findings) > 0)
        self.assertTrue(all(isinstance(f, str) for f in findings))

    def test_no_workflows_found(self):
        """
        If no workflows exist, should report this.
        """
        # Remove the workflows directory we created
        shutil.rmtree(self.workflows_dir.parent)

        # Run linter
        exit_code, findings = ci_workflow_lint.lint_workflows(str(self.fixture_root))

        # Should report no workflows
        self.assertEqual(exit_code, 1)
        self.assertTrue(any("No workflow files found" in f for f in findings))

    def test_no_package_json_no_error(self):
        """
        If no package.json exists, linter should still work (just check YAML).
        """
        # Write a valid workflow with no package.json
        workflow_content = """
name: CI
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - name: Checkout
        uses: actions/checkout@v7
"""
        self._write_workflow("ci.yml", workflow_content)

        # Run linter
        exit_code, findings = ci_workflow_lint.lint_workflows(str(self.fixture_root))

        # Should not crash, might have other findings but not about package.json
        # The only finding might be about test coverage
        self.assertIsInstance(exit_code, int)
        self.assertIsInstance(findings, list)


class GuardrailGateWiringTest(unittest.TestCase):
    """Meta-gate: the six guardrail tools must stay wired as REAL enforcement.

    An evidence audit (2026-07-29) found these tools existed with unit tests
    but were never invoked against the real repo from .github/workflows/ or
    hooks/ -- decorations, while README/#518 claimed enforcement. This class
    asserts each tool's check-mode invocation is present at its enforcement
    point, guarding against future unwiring.

    Enforcement points:
      - CI (.github/workflows/ci.yml): watcher_linter (G3),
        spec_contract_validator (G4), subprocess_guard (G6, ratchet),
        agent_prompt_hygiene, portability_check (ratchet).
      - Pre-push hook (hooks/pre-push-policy.sh): tracker_guard -- its
        subject (state/tracker.json) is git-ignored runtime state that a CI
        checkout never has, so a CI step would be permanently-green
        decoration; the hook runs where the real state lives.
    """

    REAL_REPO_ROOT = Path(__file__).resolve().parent.parent

    # Exact invocation substrings (not just tool names) so a commented-out or
    # renamed step cannot satisfy the check with a stray mention.
    CI_GATE_INVOCATIONS = [
        "python tools/watcher_linter.py --check",
        "python tools/spec_contract_validator.py --check",
        "python tools/subprocess_guard.py --check --baseline .subprocess-guard-baseline.json",
        "python tools/agent_prompt_hygiene.py .",
        "python tools/portability_check.py --root . --baseline .portability-baseline.json",
        # Orphan sweep (gate inventory, PR #709): these three shipped with unit
        # tests but were invoked by NOTHING -- tools that grade nothing.
        "python tools/sibling_import_check.py --check",
        "python tools/fixture_intent_check.py --root .",
        "python tools/port_fidelity_check.py --check --root .",
    ]

    # git_identity_check.py is deliberately NOT in the list above. Its subject is a
    # managed target repo's *local* git identity; a GitHub Actions checkout sets only
    # a --global identity, so the tool reports mismatch on every CI run (verified:
    # exit 1, "user.name mismatch: expected '...' but git has 'None'"). Wiring it as a
    # CI gate would be permanently red; wiring it with --mode warn or
    # continue-on-error would be the decoration this class exists to prevent. It stays
    # unwired until it has a real enforcement point (an aesop-managed repo), tracked
    # rather than softened.
    DELIBERATELY_UNWIRED = ["git_identity_check.py"]

    def _read(self, relative):
        path = self.REAL_REPO_ROOT / relative
        self.assertTrue(path.exists(), "%s missing from repo" % relative)
        return path.read_text(encoding="utf-8")

    def test_ci_workflow_invokes_guardrail_gates(self):
        """Each CI-enforced gate appears as a run command in ci.yml."""
        ci_yml = self._read(".github/workflows/ci.yml")
        for invocation in self.CI_GATE_INVOCATIONS:
            self.assertIn(
                invocation, ci_yml,
                "Guardrail gate unwired from ci.yml: expected '%s'" % invocation,
            )

    def test_ci_gate_steps_are_uncommented_run_commands(self):
        """The gate invocations live on `run:` lines, not comments."""
        ci_yml = self._read(".github/workflows/ci.yml")
        for invocation in self.CI_GATE_INVOCATIONS:
            found = False
            for line in ci_yml.splitlines():
                stripped = line.strip()
                if invocation in stripped:
                    self.assertFalse(
                        stripped.startswith("#"),
                        "Gate invocation is commented out in ci.yml: %s" % stripped,
                    )
                    self.assertTrue(
                        stripped.startswith("run:"),
                        "Gate invocation is not a run command in ci.yml: %s" % stripped,
                    )
                    found = True
            self.assertTrue(found, "Gate invocation missing from ci.yml: %s" % invocation)

    # Steps added by the orphan sweep, with the invocation each must carry.
    ORPHAN_SWEEP_STEPS = {
        "Sibling import guard (tools/ sys.path discipline)":
            "python tools/sibling_import_check.py --check",
        "Deliberately-broken fixture manifest gate":
            "python tools/fixture_intent_check.py --root .",
        "Port-task fidelity gate":
            "python tools/port_fidelity_check.py --check --root .",
    }

    def _ci_steps_by_name(self):
        import yaml
        path = self.REAL_REPO_ROOT / ".github" / "workflows" / "ci.yml"
        with open(path, "r", encoding="utf-8") as handle:
            workflow = yaml.safe_load(handle)
        ci_job = workflow["jobs"].get("ci")
        self.assertIsNotNone(ci_job, "ci job not found in ci.yml")
        return {s.get("name"): s for s in ci_job.get("steps", []) if s.get("name")}

    def test_orphan_sweep_steps_exist_with_expected_invocations(self):
        """Each newly-wired orphan gate is a named step running its check command."""
        steps = self._ci_steps_by_name()
        for name, invocation in self.ORPHAN_SWEEP_STEPS.items():
            with self.subTest(step=name):
                self.assertIn(name, steps, "ci step %r missing from ci.yml" % name)
                self.assertEqual(
                    str(steps[name].get("run", "")).strip(), invocation,
                    "ci step %r must run exactly %r" % (name, invocation),
                )

    def test_orphan_sweep_steps_are_real_enforcement(self):
        """Shard-0 scoped (they are shard-invariant) and never continue-on-error.

        continue-on-error would turn the gate back into decoration -- the exact
        failure mode the orphan sweep was fixing.
        """
        steps = self._ci_steps_by_name()
        for name in self.ORPHAN_SWEEP_STEPS:
            with self.subTest(step=name):
                step = steps[name]
                self.assertIn(
                    "matrix.python-shard == 0", str(step.get("if", "")),
                    "ci step %r is shard-invariant; gate it on shard 0" % name,
                )
                self.assertNotIn(
                    "continue-on-error", step,
                    "ci step %r must fail the build, not continue-on-error" % name,
                )

    def test_orphan_inventory_fully_accounted_for(self):
        """Every tool in the PR #709 orphan inventory is wired or explicitly excepted.

        Guards against a fourth orphan quietly reappearing: each of the four tools
        must be either invoked in ci.yml or named in DELIBERATELY_UNWIRED with the
        reason recorded above.
        """
        ci_yml = self._read(".github/workflows/ci.yml")
        inventory = [
            "sibling_import_check.py",
            "git_identity_check.py",
            "fixture_intent_check.py",
            "port_fidelity_check.py",
        ]
        for tool in inventory:
            with self.subTest(tool=tool):
                wired = ("python tools/%s" % tool) in ci_yml
                excepted = tool in self.DELIBERATELY_UNWIRED
                self.assertTrue(
                    wired or excepted,
                    "%s is neither wired into ci.yml nor listed in "
                    "DELIBERATELY_UNWIRED with a recorded reason" % tool,
                )
                self.assertFalse(
                    wired and excepted,
                    "%s is both wired and listed as deliberately unwired" % tool,
                )

    def test_pre_push_hook_invokes_tracker_guard(self):
        """tracker_guard --check is wired into the pre-push policy hook."""
        hook = self._read("hooks/pre-push-policy.sh")
        self.assertIn("tracker_guard.py", hook)
        self.assertIn("check_tracker_guard", hook)
        self.assertRegex(
            hook,
            r'"\$guard_script"\s+--check',
            "tracker_guard.py must be invoked with --check in the hook",
        )
        self.assertIn(
            "if ! check_tracker_guard; then", hook,
            "check_tracker_guard must gate main() fail-closed",
        )

    def test_ratchet_baseline_files_exist_and_parse(self):
        """Both ratchet baselines are committed, parse, and are non-trivial."""
        for name in (".subprocess-guard-baseline.json", ".portability-baseline.json"):
            raw = self._read(name)
            data = json.loads(raw)
            self.assertIsInstance(data.get("violations"), dict, "%s malformed" % name)
            for key, count in data["violations"].items():
                self.assertIn("@", key, "%s: baseline key '%s' not file@type" % (name, key))
                self.assertIsInstance(count, int, "%s: count for '%s' not int" % (name, key))
                self.assertGreater(count, 0, "%s: count for '%s' must be > 0" % (name, key))


class TestToolsImportable(unittest.TestCase):
    """Verify ci_workflow_lint is importable and callable."""

    def test_import_ci_workflow_lint(self):
        """ci_workflow_lint module should import without error."""
        # Already imported at module level above
        self.assertTrue(hasattr(ci_workflow_lint, 'lint_workflows'))
        self.assertTrue(callable(ci_workflow_lint.lint_workflows))

    def test_main_function_exists(self):
        """main function should exist."""
        self.assertTrue(hasattr(ci_workflow_lint, 'main'))
        self.assertTrue(callable(ci_workflow_lint.main))


class TestCIJobNoJobLevelIf(unittest.TestCase):
    """Safety test: ci job must never have a SKIPPABLE job-level if (PR #170 deadlock).

    The ci job is REQUIRED under branch protection. A job-level if condition that can
    evaluate false reports skipped status, which deadlocks PRs forever (skipped does
    not satisfy a required check). Originally this test forbade an `if:` key
    entirely -- but omitting `if:` is not actually safe: GitHub Actions implicitly
    ANDs success() onto a job's scheduling whenever it has a `needs:` entry, so with
    no `if:` at all, ci silently skips the instant its needs-parent (docs-only-gate)
    fails or is cancelled for ANY reason (script bug, runner/concurrency starvation,
    timeout) -- the same deadlock, reached a different way (root-caused 2026-10-05,
    ~8h of armed PRs stuck). `if: always()` is the one value that is both present and
    genuinely unconditional, which is why it alone is allowed here.
    """

    REAL_REPO_ROOT = Path(__file__).resolve().parent.parent

    def test_ci_job_has_no_job_level_if(self):
        """The ci job's if condition, when present, must be exactly always()."""
        ci_path = self.REAL_REPO_ROOT / '.github' / 'workflows' / 'ci.yml'
        self.assertTrue(ci_path.exists(), f"ci.yml not found at {ci_path}")

        import yaml
        with open(ci_path, 'r', encoding='utf-8') as f:
            workflow = yaml.safe_load(f)

        ci_job = workflow['jobs'].get('ci')
        self.assertIsNotNone(ci_job, "ci job not found in ci.yml")

        # ci job's 'if' key, if present at all, must be unconditionally always() --
        # anything else (including absent, which GitHub implicitly treats as
        # success()) can evaluate false and reports skipped, deadlocking the PR.
        condition = ci_job.get('if')
        self.assertEqual(condition, 'always()',
            "ci job's if condition must be exactly 'always()' (got %r). Any other "
            "value -- including no 'if:' key at all -- lets docs-only-gate's "
            "outcome skip-cascade into ci, which causes PR deadlock (skipped "
            "status). PR #170 documented the job-level-if version of this; the "
            "implicit-needs-success() version was root-caused 2026-10-05. Use "
            "step-level conditions for anything that actually needs to vary."
            % condition)


class TestWindowsAggregatorHandlesSkipped(unittest.TestCase):
    """Safety test: windows aggregator must treat skipped as pass.

    The windows-shard job is conditional (skipped on docs-only). The windows aggregator
    (required check) must handle needs.windows-shard.result == "skipped" and treat it as
    a pass, otherwise the aggregator fails when windows-shard is skipped.
    """

    REAL_REPO_ROOT = Path(__file__).resolve().parent.parent

    def test_windows_aggregator_accepts_skipped(self):
        """The windows aggregator must accept skipped result from windows-shard."""
        ci_path = self.REAL_REPO_ROOT / '.github' / 'workflows' / 'ci.yml'
        self.assertTrue(ci_path.exists(), f"ci.yml not found at {ci_path}")

        with open(ci_path, 'r', encoding='utf-8') as f:
            content = f.read()

        # Check that windows aggregator explicitly handles skipped
        # The check should look for: != "success" AND != "skipped" to fail
        self.assertIn('needs.windows-shard.result', content,
            "windows aggregator must reference needs.windows-shard.result")

        # Look for the pattern that accepts both success and skipped
        self.assertIn('skipped', content.split('windows:')[1].split('ps1-syntax-check:')[0],
            "windows aggregator must explicitly handle skipped result")


class TestVerifyTestSuiteCountOnceInCI(unittest.TestCase):
    """Safety test: verify_test_suite_count --check appears exactly once in ci job.

    C1 removed the duplicate verify_test_suite_count step (it appeared twice).
    Must stay exactly once to avoid redundant runs and drift confusion.
    """

    REAL_REPO_ROOT = Path(__file__).resolve().parent.parent

    def test_verify_test_suite_count_appears_once(self):
        """verify_test_suite_count --check must appear exactly once in ci.yml."""
        ci_path = self.REAL_REPO_ROOT / '.github' / 'workflows' / 'ci.yml'
        self.assertTrue(ci_path.exists(), f"ci.yml not found at {ci_path}")

        with open(ci_path, 'r', encoding='utf-8') as f:
            content = f.read()

        # Count occurrences of the verify_test_suite_count --check command
        count = content.count('python tools/verify_test_suite_count.py --check')

        self.assertEqual(count, 1,
            f"verify_test_suite_count --check must appear exactly once in ci.yml, found {count} times. "
            "Duplicate steps cause redundant runs and confusion about actual drift state.")


class TestMainFullConcurrencyNotSelfCancelling(unittest.TestCase):
    """main-full.yml must never cancel a previous merge's post-merge verification.

    main-full is the POST-MERGE drift guard: it runs the full sequential suite on the
    merged commit. It triggered on `push: branches: [main]` while grouping concurrency
    on `github.ref` -- which on a push to main is ALWAYS `refs/heads/main`. Combined
    with `cancel-in-progress: true`, every merge killed the previous merge's
    verification run. Measured 2026-08-02: 8 of the last 12 main-full runs CANCELLED,
    i.e. the post-merge net was off 67% of the time, worst exactly during merge bursts
    when drift is most likely.

    The group must be per-COMMIT (github.sha / run id), and cancellation must be off.
    """

    REAL_REPO_ROOT = Path(__file__).resolve().parent.parent

    def _load_main_full(self):
        import yaml
        path = self.REAL_REPO_ROOT / '.github' / 'workflows' / 'main-full.yml'
        self.assertTrue(path.exists(), f"main-full.yml not found at {path}")
        with open(path, 'r', encoding='utf-8') as f:
            return yaml.safe_load(f), path.read_text(encoding='utf-8')

    def test_main_full_has_concurrency_block(self):
        workflow, _ = self._load_main_full()
        self.assertIn('concurrency', workflow,
            "main-full.yml must declare a concurrency block")

    def test_main_full_cancel_in_progress_is_false(self):
        """cancel-in-progress must be false: every merged commit gets verified."""
        workflow, _ = self._load_main_full()
        cancel = workflow['concurrency'].get('cancel-in-progress')
        self.assertIs(cancel, False,
            "main-full.yml has cancel-in-progress != false. main-full is the post-merge "
            "drift guard, not a merge gate -- cancelling it means merged commits ship "
            "unverified. Measured 8/12 runs CANCELLED before this fix.")

    def test_main_full_concurrency_group_is_per_commit(self):
        """The group key must vary per commit, not be constant on refs/heads/main."""
        workflow, _ = self._load_main_full()
        group = str(workflow['concurrency'].get('group', ''))
        self.assertTrue(
            'github.sha' in group or 'github.run_id' in group,
            f"main-full concurrency group {group!r} is not per-commit. Grouping on "
            "github.ref collapses every push to main into one group, so consecutive "
            "merges contend for the same slot.")

    def test_main_full_concurrency_group_not_bare_github_ref(self):
        """Regression pin: the exact pre-fix group must not come back."""
        workflow, _ = self._load_main_full()
        group = str(workflow['concurrency'].get('group', ''))
        self.assertNotIn('github.ref', group,
            "main-full concurrency group still keys on github.ref, which is always "
            "refs/heads/main for push-to-main events.")


class TestCIDoesNotDuplicateMainFull(unittest.TestCase):
    """ci.yml must not re-run the full suite on push to main.

    main-full.yml exists precisely because main is already protected by PR checks
    (its own header comment says so). Leaving `push: branches: [main]` on ci.yml made
    every merge pay ~30 job-minutes twice -- once via ci, once via main-full -- for
    a commit whose ci run already passed on the PR.
    """

    REAL_REPO_ROOT = Path(__file__).resolve().parent.parent

    def _load_ci(self):
        import yaml
        path = self.REAL_REPO_ROOT / '.github' / 'workflows' / 'ci.yml'
        self.assertTrue(path.exists(), f"ci.yml not found at {path}")
        with open(path, 'r', encoding='utf-8') as f:
            return yaml.safe_load(f)

    def _triggers(self, workflow):
        # PyYAML parses the bare key `on:` as the boolean True.
        return workflow.get('on', workflow.get(True, {}))

    def test_ci_has_no_push_to_main_trigger(self):
        workflow = self._load_ci()
        triggers = self._triggers(workflow)
        push = triggers.get('push')
        if push is None:
            return  # no push trigger at all -- correct
        branches = (push or {}).get('branches', []) or []
        self.assertNotIn('main', branches,
            "ci.yml still triggers on push to main, duplicating main-full.yml's full "
            "run on every merge. main is protected by PR checks; post-merge "
            "verification is main-full's job.")

    def test_ci_still_triggers_on_pull_request(self):
        """Removing push must NOT remove the PR trigger -- ci is the required gate."""
        workflow = self._load_ci()
        triggers = self._triggers(workflow)
        self.assertIn('pull_request', triggers,
            "ci.yml must still run on pull_request -- it is the required merge gate")

    def test_main_full_still_covers_push_to_main(self):
        """Post-merge coverage must not be lost -- main-full keeps the push trigger."""
        import yaml
        path = self.REAL_REPO_ROOT / '.github' / 'workflows' / 'main-full.yml'
        with open(path, 'r', encoding='utf-8') as f:
            workflow = yaml.safe_load(f)
        triggers = workflow.get('on', workflow.get(True, {}))
        branches = (triggers.get('push') or {}).get('branches', []) or []
        self.assertIn('main', branches,
            "main-full.yml must trigger on push to main -- it is the only post-merge net")


class TestUIBuildStepsShardScoped(unittest.TestCase):
    """The ui/web build chain must run once, not identically on all 4 ci shards.

    The React build + tsc + dist-drift + vitest steps are shard-invariant: all four
    ubuntu shards did the same npm ci + build + type-check + vitest work, ~3x wasted.
    Gating them is STEP-level on purpose. A JOB-level `if:` on `ci` makes the matrix
    report `ci (N)` as skipped, and a skipped required check never satisfies branch
    protection -- PR #170 deadlocked forever that way. Never move this to job level.
    """

    REAL_REPO_ROOT = Path(__file__).resolve().parent.parent
    SHARD_ZERO = 'matrix.python-shard == 0'

    # Step names that must carry the shard-0 condition.
    SHARD_SCOPED_STEPS = [
        'Build React dashboard (ui/web/)',
        'TypeScript type check (ui/web/)',
        'Dist drift gate (committed ui/web/dist must match fresh build)',
        'Run React component tests (vitest)',
    ]

    def _ci_job_steps(self):
        import yaml
        path = self.REAL_REPO_ROOT / '.github' / 'workflows' / 'ci.yml'
        with open(path, 'r', encoding='utf-8') as f:
            workflow = yaml.safe_load(f)
        ci_job = workflow['jobs'].get('ci')
        self.assertIsNotNone(ci_job, "ci job not found in ci.yml")
        return ci_job, {s.get('name'): s for s in ci_job.get('steps', []) if s.get('name')}

    def test_ui_build_steps_are_shard_zero_only(self):
        _, steps = self._ci_job_steps()
        for name in self.SHARD_SCOPED_STEPS:
            with self.subTest(step=name):
                self.assertIn(name, steps, f"ci step {name!r} not found in ci.yml")
                condition = str(steps[name].get('if', ''))
                self.assertIn(self.SHARD_ZERO, condition,
                    f"ci step {name!r} runs on all 4 shards but is shard-invariant; "
                    f"gate it with `if: {self.SHARD_ZERO}`.")

    def test_ci_job_has_no_job_level_if_still(self):
        """Shard scoping must stay step-level; job-level if must stay always()."""
        ci_job, _ = self._ci_job_steps()
        condition = ci_job.get('if')
        self.assertEqual(condition, 'always()',
            "ci job's job-level if condition must stay exactly 'always()' (got %r). "
            "A SKIPPABLE job-level if deadlocks PRs (PR #170); conditions that vary "
            "by context belong on steps, not on this job. Removing 'if:' entirely "
            "is also unsafe: GitHub implicitly ANDs success() onto a needs-gated "
            "job with no if:, which skip-cascades on any docs-only-gate failure "
            "(root-caused 2026-10-05)." % condition)

    def test_python_shard_matrix_still_four_way(self):
        """Sanity: the shard-0 condition only makes sense with a shard matrix."""
        ci_job, _ = self._ci_job_steps()
        shards = ci_job.get('strategy', {}).get('matrix', {}).get('python-shard')
        self.assertEqual(shards, [0, 1, 2, 3],
            "ci python-shard matrix changed; revisit the shard-0 step conditions")


if __name__ == "__main__":
    unittest.main()


class TestGitHubSemantics(unittest.TestCase):
    """GAP 2026-10-06 -- valid YAML is not a valid workflow.

    PR #850 (merge f8c898de) put `exclude:` as a SIBLING of `matrix:` under
    `strategy:` and used `shell: ${{ runner.os ... }}`. PyYAML parsed it, this
    linter said OK, and GitHub rejected the file on every push to main (run
    37504613105: "Invalid workflow file: (Line: 36, Col: 7): Unexpected value
    'exclude', (Line: 92, Col: 16): Unrecognized named-value: 'runner'"), so
    main-full produced ZERO jobs for ~10 merges. These tests drive
    lint_workflows() over fixtures reproducing each rejection class.
    """

    def setUp(self):
        self.fixture_root = Path(tempfile.mkdtemp(prefix="ci-lint-sem-"))
        self.workflows_dir = self.fixture_root / ".github" / "workflows"
        self.workflows_dir.mkdir(parents=True)

    def tearDown(self):
        if self.fixture_root.exists():
            shutil.rmtree(self.fixture_root)

    def _lint(self, content, name="main-full.yml"):
        (self.workflows_dir / name).write_text(content, encoding="utf-8")
        return ci_workflow_lint.lint_workflows(str(self.fixture_root))

    # Exact shape of the #850 defect, minimised.
    EXCLUDE_SIBLING_OF_MATRIX = """
name: main-full
on:
  push:
    branches: [main]
jobs:
  main-full-verify:
    runs-on: ${{ matrix.os }}
    strategy:
      matrix:
        os: [ubuntu-latest, windows-latest]
        python-shard: [0, 1, 2, 3]
      exclude:
        - os: ubuntu-latest
          python-shard: 1
    steps:
      - run: echo ${{ matrix.python-shard }}
"""

    def test_exclude_as_sibling_of_matrix_is_rejected(self):
        exit_code, findings = self._lint(self.EXCLUDE_SIBLING_OF_MATRIX)
        self.assertEqual(exit_code, 1, findings)
        hits = [f for f in findings if "unexpected key `exclude` for strategy" in f]
        self.assertEqual(len(hits), 1, findings)
        self.assertIn("main-full.yml > main-full-verify", hits[0])
        self.assertIn("put it inside matrix:", hits[0])

    def test_exclude_inside_matrix_passes(self):
        fixed = self.EXCLUDE_SIBLING_OF_MATRIX.replace(
            "        python-shard: [0, 1, 2, 3]\n      exclude:\n        - os: ubuntu-latest\n          python-shard: 1\n",
            "        python-shard: [0, 1, 2, 3]\n        exclude:\n          - os: ubuntu-latest\n            python-shard: 1\n",
        )
        self.assertNotEqual(fixed, self.EXCLUDE_SIBLING_OF_MATRIX)
        exit_code, findings = self._lint(fixed)
        self.assertEqual(exit_code, 0, findings)

    def test_exclude_key_that_is_not_a_matrix_variable_is_rejected(self):
        wf = """
on: push
jobs:
  j:
    runs-on: ubuntu-latest
    strategy:
      matrix:
        os: [ubuntu-latest]
        exclude:
          - shard: 1
    steps:
      - run: true
"""
        exit_code, findings = self._lint(wf)
        self.assertEqual(exit_code, 1, findings)
        self.assertTrue(any("matrix.exclude key `shard` is not a matrix variable" in f for f in findings), findings)

    def test_runner_context_in_shell_is_rejected(self):
        wf = """
on: push
jobs:
  j:
    runs-on: ubuntu-latest
    steps:
      - name: Run Python tests
        shell: ${{ runner.os == 'Windows' && 'bash' || 'sh' }}
        run: python -m unittest
"""
        exit_code, findings = self._lint(wf)
        self.assertEqual(exit_code, 1, findings)
        hits = [f for f in findings if "`shell` uses runner" in f]
        self.assertEqual(len(hits), 1, findings)
        self.assertIn("j > Run Python tests", hits[0])
        self.assertIn("GitHub allows: NONE", hits[0])

    def test_literal_shell_passes(self):
        wf = """
on: push
jobs:
  j:
    runs-on: ubuntu-latest
    steps:
      - shell: bash
        run: python -m unittest
"""
        exit_code, findings = self._lint(wf)
        self.assertEqual(exit_code, 0, findings)

    def test_needs_target_must_exist(self):
        wf = """
on: push
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - run: true
  deploy:
    needs: [build, windows-shard]
    runs-on: ubuntu-latest
    steps:
      - run: true
"""
        exit_code, findings = self._lint(wf)
        self.assertEqual(exit_code, 1, findings)
        hits = [f for f in findings if "needs target does not exist" in f and "`windows-shard`" in f]
        self.assertEqual(len(hits), 1, findings)

    def test_needs_reference_must_be_declared_dependency(self):
        wf = """
on: push
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - run: true
  gate:
    runs-on: ubuntu-latest
    steps:
      - run: test "${{ needs.build.result }}" = success
"""
        exit_code, findings = self._lint(wf)
        self.assertEqual(exit_code, 1, findings)
        self.assertTrue(any("needs.build referenced but `build` is not in needs" in f for f in findings), findings)
        # Declaring the dependency resolves it.
        exit_code, findings = self._lint(wf.replace("  gate:\n", "  gate:\n    needs: build\n"))
        self.assertEqual(exit_code, 0, findings)

    def test_matrix_reference_must_resolve(self):
        wf = """
on: push
jobs:
  j:
    runs-on: ${{ matrix.os }}
    strategy:
      matrix:
        os: [ubuntu-latest]
        include:
          - os: ubuntu-latest
            extra: yes
    steps:
      - run: echo ${{ matrix.extra }} ${{ matrix.python-shard }}
"""
        exit_code, findings = self._lint(wf)
        self.assertEqual(exit_code, 1, findings)
        hits = [f for f in findings if "matrix.python-shard does not resolve" in f]
        self.assertEqual(len(hits), 1, findings)
        # `extra` came from include and `os` from the matrix: neither is flagged.
        self.assertFalse(any("matrix.extra" in f or "matrix.os " in f for f in findings), findings)

    def test_matrix_reference_without_strategy_is_rejected(self):
        wf = """
on: push
jobs:
  j:
    runs-on: ubuntu-latest
    steps:
      - run: echo ${{ matrix.os }}
"""
        exit_code, findings = self._lint(wf)
        self.assertEqual(exit_code, 1, findings)
        self.assertTrue(any("referenced but job has no strategy.matrix" in f for f in findings), findings)

    def test_expression_matrix_is_not_flagged(self):
        wf = """
on: push
jobs:
  j:
    runs-on: ubuntu-latest
    strategy:
      matrix: ${{ fromJSON(needs.plan.outputs.matrix) }}
    needs: plan
    steps:
      - run: echo ${{ matrix.anything }}
  plan:
    runs-on: ubuntu-latest
    steps:
      - run: true
"""
        exit_code, findings = self._lint(wf)
        self.assertEqual(exit_code, 0, findings)

    def test_runs_on_rules(self):
        base = """
on: push
jobs:
  j:
    runs-on: %s
    steps:
      - run: true
"""
        for literal in ("ubuntu-latest", "[self-hosted, linux]", "{ group: default }"):
            exit_code, findings = self._lint(base % literal)
            self.assertEqual(exit_code, 0, (literal, findings))
        exit_code, findings = self._lint(base % "${{ runner.os }}")
        self.assertEqual(exit_code, 1, findings)
        self.assertTrue(any("`runs-on` uses runner" in f for f in findings), findings)
        exit_code, findings = self._lint(base % "${{ github.event.inputs.os }}")
        self.assertEqual(exit_code, 0, findings)
        exit_code, findings = self._lint(base % "42")
        self.assertEqual(exit_code, 1, findings)
        self.assertTrue(any("runs-on must be a string, list, or group map" in f for f in findings), findings)
        exit_code, findings = self._lint(base.replace("    runs-on: %s\n", ""))
        self.assertEqual(exit_code, 1, findings)
        self.assertTrue(any("runs-on is required" in f for f in findings), findings)

    def test_job_level_if_cannot_use_runner_context(self):
        wf = """
on: push
jobs:
  j:
    runs-on: ubuntu-latest
    if: runner.os == 'Linux'
    steps:
      - if: runner.os == 'Linux'
        run: true
"""
        # `if:` is an implicit expression; wrap so the context scanner sees it.
        wf = wf.replace("if: runner.os == 'Linux'", "if: ${{ runner.os == 'Linux' }}")
        exit_code, findings = self._lint(wf)
        self.assertEqual(exit_code, 1, findings)
        job_hits = [f for f in findings if "main-full.yml > j: `if` uses runner" in f]
        self.assertEqual(len(job_hits), 1, findings)
        # The step-level `if` MAY use runner; only the job-level one is flagged.
        self.assertEqual(len([f for f in findings if "uses runner" in f]), 1, findings)

    def test_real_repo_workflows_have_no_semantic_findings(self):
        repo_root = Path(__file__).resolve().parent.parent
        for path in ci_workflow_lint.find_workflow_files(repo_root):
            data = ci_workflow_lint.load_yaml_file(path)
            self.assertEqual(ci_workflow_lint.check_github_semantics(path, data), [], path.name)


class TestActionlintIntegration(unittest.TestCase):
    """actionlint runs when available and its findings fail the gate; when it is
    missing the gate fails closed only if required (CI sets
    CI_WORKFLOW_LINT_REQUIRE_ACTIONLINT=1), and the structural checks above run
    regardless. A fake actionlint driven by sys.executable keeps this hermetic.
    """

    FAKE = (
        "import sys\n"
        "mode = open(sys.argv[0] + '.mode', encoding='utf-8').read().strip()\n"
        "open(sys.argv[0] + '.argv', 'w', encoding='utf-8').write(' '.join(sys.argv[1:]))\n"
        "if mode == 'fail':\n"
        "    print('wf.yml:36:7: unexpected key \"exclude\" for \"strategy\" section [syntax-check]')\n"
        "    print('   |')\n"
        "    print('36 |       exclude:')\n"
        "    sys.exit(1)\n"
        "sys.exit(0)\n"
    )

    def setUp(self):
        self.fixture_root = Path(tempfile.mkdtemp(prefix="ci-lint-al-"))
        self.workflows_dir = self.fixture_root / ".github" / "workflows"
        self.workflows_dir.mkdir(parents=True)
        self.wf = self.workflows_dir / "wf.yml"
        self.wf.write_text("on: push\njobs:\n  j:\n    runs-on: ubuntu-latest\n    steps:\n      - run: true\n", encoding="utf-8")
        self.fake = self.fixture_root / "fake_actionlint.py"
        self.fake.write_text(self.FAKE, encoding="utf-8")
        self._env = dict(os.environ)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._env)
        if self.fixture_root.exists():
            shutil.rmtree(self.fixture_root)

    def _set_mode(self, mode):
        (self.fixture_root / "fake_actionlint.py.mode").write_text(mode, encoding="utf-8")

    def _fake_binary(self):
        """An actually-executable wrapper so find_actionlint()/ACTIONLINT_BIN work end to end."""
        if os.name == "nt":
            wrapper = self.fixture_root / "actionlint.cmd"
            wrapper.write_text(
                '@echo off\r\n"%s" "%s" %%*\r\nexit /b %%ERRORLEVEL%%\r\n' % (sys.executable, self.fake),
                encoding="utf-8",
            )
        else:
            wrapper = self.fixture_root / "actionlint"
            wrapper.write_text('#!/bin/sh\nexec "%s" "%s" "$@"\n' % (sys.executable, self.fake), encoding="utf-8")
            wrapper.chmod(0o755)
        return wrapper

    def test_findings_surface_and_excerpt_lines_are_dropped(self):
        self._set_mode("fail")
        findings = ci_workflow_lint.run_actionlint([self.wf], binary=[sys.executable, str(self.fake)])
        self.assertEqual(findings, ['actionlint: wf.yml:36:7: unexpected key "exclude" for "strategy" section [syntax-check]'])
        argv = (self.fixture_root / "fake_actionlint.py.argv").read_text(encoding="utf-8")
        self.assertIn("-no-color", argv)
        self.assertIn("-shellcheck=", argv)
        self.assertIn(str(self.wf), argv)

    def test_clean_run_yields_no_findings(self):
        self._set_mode("ok")
        self.assertEqual(ci_workflow_lint.run_actionlint([self.wf], binary=[sys.executable, str(self.fake)]), [])

    def test_missing_binary_fails_closed_only_when_required(self):
        os.environ["ACTIONLINT_BIN"] = str(self.fixture_root / "does-not-exist")
        self.assertIsNone(ci_workflow_lint.find_actionlint())
        required = ci_workflow_lint.run_actionlint([self.wf], required=True)
        self.assertEqual(len(required), 1, required)
        self.assertIn("fail-closed", required[0])
        self.assertEqual(ci_workflow_lint.run_actionlint([self.wf], required=False), [])
        os.environ["CI_WORKFLOW_LINT_REQUIRE_ACTIONLINT"] = "1"
        self.assertEqual(len(ci_workflow_lint.run_actionlint([self.wf])), 1)

    def test_lint_workflows_opt_in_runs_actionlint(self):
        self._set_mode("fail")
        os.environ["ACTIONLINT_BIN"] = str(self._fake_binary())
        exit_code, findings = ci_workflow_lint.lint_workflows(str(self.fixture_root))
        self.assertEqual((exit_code, findings), (0, []), "default must stay hermetic for fixture tests")
        exit_code, findings = ci_workflow_lint.lint_workflows(str(self.fixture_root), use_actionlint=True)
        self.assertEqual(exit_code, 1, findings)
        self.assertTrue(any(f.startswith("[1] actionlint: wf.yml:36:7") for f in findings), findings)

    def test_cli_runs_actionlint_by_default_and_honours_no_actionlint(self):
        import subprocess
        self._set_mode("fail")
        env = dict(os.environ)
        env["ACTIONLINT_BIN"] = str(self._fake_binary())
        tool = str(TOOLS_DIR / "ci_workflow_lint.py")
        proc = subprocess.run(
            [sys.executable, tool, "--root", str(self.fixture_root)],
            capture_output=True, encoding="utf-8", errors="replace", env=env,
        )
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("actionlint: wf.yml:36:7", proc.stdout)
        proc = subprocess.run(
            [sys.executable, tool, "--root", str(self.fixture_root), "--no-actionlint"],
            capture_output=True, encoding="utf-8", errors="replace", env=env,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)


class WindowsAggregatorBehaviourTest(unittest.TestCase):
    """Drive the REAL `windows` aggregator run-script from .github/workflows/ci.yml.

    Regression (main CI run 38538275152, 2026-10-14, event=schedule, HEAD=docs-only #942):
    docs-only-gate succeeded with is_docs_only=true, so windows-shard's own if: skipped it,
    and the aggregator treated that deliberate skip as a failure (exit 1). The only skip
    the aggregator may accept is the docs-only-gate success + is_docs_only=true path.
    """

    ROOT = Path(__file__).resolve().parent.parent
    WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"
    STEP_NAME = "Resolve Windows run result"
    EXPR_RE = re.compile(r"\$\{\{\s*(.+?)\s*\}\}")

    def _aggregator_script(self):
        import yaml
        text = self.WORKFLOW.read_text(encoding="utf-8").replace("\r\n", "\n")
        jobs = yaml.safe_load(text)["jobs"]
        for step in jobs["windows"]["steps"]:
            if step.get("name") == self.STEP_NAME:
                return step["run"]
        self.fail("aggregator step not found in ci.yml")

    @staticmethod
    def _working_bash():
        """Return a bash that actually executes a command, or None.

        On Windows, shutil.which("bash") can resolve to the WSL launcher in System32,
        which fails with "Windows Subsystem for Linux has no installed distributions".
        Probe each candidate and keep the first one that really runs.
        """
        candidates = [shutil.which("bash"),
                      r"C:\Program Files\Git\bin\bash.exe",
                      r"C:\Program Files\Git\usr\bin\bash.exe"]
        for candidate in candidates:
            if not candidate or not os.path.exists(candidate):
                continue
            try:
                probe = subprocess.run(
                    [candidate, "-c", "echo aesop-bash-probe"],
                    capture_output=True, encoding="utf-8", errors="replace", timeout=30,
                )
            except OSError:
                continue
            if probe.returncode == 0 and "aesop-bash-probe" in probe.stdout:
                return candidate
        return None

    def test_wsl_launcher_without_distro_is_not_chosen(self):
        # Windows shard regression: bash on PATH was the WSL launcher with no distro.
        # The probe must reject it (non-zero exit, no probe echo) and never pick it.
        from unittest import mock
        wsl = r"C:\Windows\System32\bash.exe"
        wsl_error = subprocess.CompletedProcess(
            [wsl], 1,
            stdout="",
            stderr="W i n d o w s  S u b s y s t e m  f o r  L i n u x  h a s  n o  i n s t a l l e d  d i s t r i b u t i o n s .",
        )
        with mock.patch("shutil.which", return_value=wsl), \
                mock.patch("os.path.exists", return_value=True), \
                mock.patch("subprocess.run", return_value=wsl_error):
            self.assertIsNone(self._working_bash())

    def _run(self, event, windows_touched, shard_result, docs_result, is_docs_only,
             detector_result="success", node_result=None):
        bash = self._working_bash()
        if bash is None:
            self.skipTest("no working bash interpreter on this host")
        if node_result is None:
            node_result = shard_result
        values = {
            "github.event_name": event,
            "needs.windows-sensitive-paths.result": detector_result,
            "needs.windows-sensitive-paths.outputs.windows_touched": windows_touched,
            "needs.windows-shard.result": shard_result,
            "needs.windows-node.result": node_result,
            "needs.docs-only-gate.result": docs_result,
            "needs.docs-only-gate.outputs.is_docs_only": is_docs_only,
        }

        def render(match):
            key = match.group(1).strip()
            self.assertIn(key, values, f"unexpected expression in aggregator: {key}")
            return values[key]

        script = self.EXPR_RE.sub(render, self._aggregator_script())
        proc = subprocess.run(
            [bash, "-c", script], cwd=str(self.ROOT),
            capture_output=True, encoding="utf-8", errors="replace", timeout=60,
        )
        return proc.returncode, proc.stdout + proc.stderr

    def test_schedule_docs_only_skip_is_green(self):
        # The exact main-CI failure: docs-only HEAD on a schedule run.
        rc, out = self._run("schedule", "true", "skipped", "success", "true")
        self.assertEqual(rc, 0, out)

    def test_schedule_windows_success_is_green(self):
        rc, out = self._run("schedule", "true", "success", "success", "false")
        self.assertEqual(rc, 0, out)

    def test_schedule_windows_failure_is_red(self):
        rc, out = self._run("schedule", "true", "failure", "success", "false")
        self.assertEqual(rc, 1, out)
        self.assertIn("One or more Windows shards failed", out)

    def test_schedule_code_change_with_windows_skipped_is_red(self):
        # Windows-sensitive code landed but windows-shard never ran: must not be green.
        rc, out = self._run("schedule", "true", "skipped", "success", "false")
        self.assertEqual(rc, 1, out)

    def test_upstream_docs_gate_failed_skip_is_red(self):
        # Fail-closed: a skip caused by docs-only-gate not concluding success is a
        # Windows run that never happened, not a deliberate docs-only skip.
        rc, out = self._run("schedule", "true", "skipped", "failure", "")
        self.assertEqual(rc, 1, out)

    def test_pull_request_untouched_skip_is_green(self):
        rc, out = self._run("pull_request", "false", "skipped", "success", "true")
        self.assertEqual(rc, 0, out)

    def test_pull_request_detector_failed_skip_is_red(self):
        # F-01 (2026-10-14): paths detector crashed, so windows_touched is empty and
        # windows-shard was skipped by its own if:. Windows never ran: must be red.
        rc, out = self._run("pull_request", "", "skipped", "success", "true",
                            detector_result="failure")
        self.assertEqual(rc, 1, out)
        self.assertIn("failing closed", out)

    def test_pull_request_detector_no_output_skip_is_red(self):
        # Detector reported success but produced no windows_touched value: fail closed.
        rc, out = self._run("pull_request", "", "skipped", "success", "false")
        self.assertEqual(rc, 1, out)
        self.assertIn("no usable windows_touched output", out)

    def test_pull_request_windows_touched_docs_classified_skip_is_red(self):
        # F-02 (2026-10-14): a Windows-sensitive change (hooks/) that the docs classifier
        # marked docs-only must not be accepted as a deliberate skip on a pull request.
        rc, out = self._run("pull_request", "true", "skipped", "success", "true")
        self.assertEqual(rc, 1, out)

    def test_pull_request_windows_touched_shard_success_is_green(self):
        # Control: the Windows-sensitive change ran Windows and it passed.
        rc, out = self._run("pull_request", "true", "success", "success", "true")
        self.assertEqual(rc, 0, out)

    def test_pull_request_windows_node_failure_is_red(self):
        # Split Windows Node job failing must fail the required windows aggregator check.
        rc, out = self._run("pull_request", "true", "success", "success", "false",
                            node_result="failure")
        self.assertEqual(rc, 1, out)

    def test_schedule_windows_node_failure_is_red(self):
        rc, out = self._run("schedule", "true", "success", "success", "false",
                            node_result="failure")
        self.assertEqual(rc, 1, out)

    def test_pull_request_windows_touched_node_skipped_is_red(self):
        # If windows-shard ran green but windows-node skipped when Windows was required, fail closed.
        rc, out = self._run("pull_request", "true", "success", "success", "false",
                            node_result="skipped")
        self.assertEqual(rc, 1, out)

    def test_pull_request_untouched_node_not_skipped_is_red(self):
        # On untouched PR skip path, a cancelled/failed windows-node must not pass as skipped.
        rc, out = self._run("pull_request", "false", "skipped", "success", "true",
                            node_result="cancelled")
        self.assertEqual(rc, 1, out)


class DocsOnlyClassifierBehaviourTest(unittest.TestCase):
    """Drive the REAL docs-only classifier and windows detector run-scripts from ci.yml.

    F-02 (2026-10-14): the docs-only regex was unanchored, so hooks/docs/pre-push.sh was
    classified docs-only although hooks/ is Windows-sensitive. The `git diff` call is
    replaced with a fixture file list (AESOP_FIXTURE_CHANGED); the classification logic
    itself is the workflow's own shell.
    """

    ROOT = Path(__file__).resolve().parent.parent
    WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"
    EXPR_RE = re.compile(r"\$\{\{\s*(.+?)\s*\}\}")
    GIT_DIFF_RE = re.compile(r"\$\(git diff [^)]*\)")
    FIXTURE_CMD = '$(printf \'%s\\n\' "$AESOP_FIXTURE_CHANGED")'

    def _step_script(self, job, step_name):
        import yaml
        text = self.WORKFLOW.read_text(encoding="utf-8").replace("\r\n", "\n")
        for step in yaml.safe_load(text)["jobs"][job]["steps"]:
            if step.get("name") == step_name:
                return step["run"]
        self.fail(f"step {step_name!r} not found in job {job!r}")

    def _classify(self, job, step_name, event, changed):
        bash = WindowsAggregatorBehaviourTest._working_bash()
        if bash is None:
            self.skipTest("no working bash interpreter on this host")
        values = {"github.event_name": event, "github.base_ref": "main"}

        def render(match):
            key = match.group(1).strip()
            self.assertIn(key, values, f"unexpected expression in {step_name}: {key}")
            return values[key]

        script = self.EXPR_RE.sub(render, self._step_script(job, step_name))
        script = self.GIT_DIFF_RE.sub(lambda _m: self.FIXTURE_CMD, script)
        with tempfile.TemporaryDirectory() as tmp:
            out_path = Path(tmp) / "github_output"
            out_path.write_text("", encoding="utf-8")
            env = dict(os.environ)
            env["GITHUB_OUTPUT"] = out_path.as_posix()
            env["AESOP_FIXTURE_CHANGED"] = "\n".join(changed)
            proc = subprocess.run(
                [bash, "-c", script], cwd=str(self.ROOT), env=env,
                capture_output=True, encoding="utf-8", errors="replace", timeout=60,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            pairs = [line.split("=", 1) for line in out_path.read_text(encoding="utf-8").splitlines()
                     if "=" in line]
            return dict(pairs)

    def _is_docs_only(self, event, changed):
        out = self._classify("docs-only-gate", "Detect docs-only change", event, changed)
        self.assertIn("is_docs_only", out)
        return out["is_docs_only"]

    def test_hooks_docs_path_is_not_docs_only(self):
        # F-02 repro: a docs/ directory under hooks/ must NOT be classified docs-only.
        self.assertEqual(self._is_docs_only("pull_request", ["hooks/docs/pre-push.sh"]), "false")

    def test_hooks_docs_path_marks_windows_touched(self):
        out = self._classify("windows-sensitive-paths", "Detect Windows-sensitive changes",
                             "pull_request", ["hooks/docs/pre-push.sh"])
        self.assertEqual(out.get("windows_touched"), "true", out)

    def test_top_level_docs_change_is_docs_only(self):
        # Control: legitimate docs change on a pull request stays docs-only.
        self.assertEqual(self._is_docs_only("pull_request", ["docs/guide.md", "README.md"]), "true")

    def test_top_level_docs_change_on_schedule_is_docs_only(self):
        # Control: legitimate docs change on a schedule run stays docs-only (still green).
        self.assertEqual(self._is_docs_only("schedule", ["docs/guide.md"]), "true")

    def test_code_change_is_not_docs_only(self):
        self.assertEqual(self._is_docs_only("pull_request", ["tools/foo.py"]), "false")


class PullRequestWindowsTouchedDetectorTest(unittest.TestCase):
    """Drive the REAL "Detect Windows-sensitive changes" run-script from ci.yml.

    Regression (2026-10-14): tests/init_project_worktree_test.py renamed into the collected
    tests/test_*.py pattern (PR #956) and tests/test_worktree_ownership_guard.py (PR #967) were
    first run on Windows only AFTER merge to main, turning main-full red. Both PRs skipped
    windows-shard because the detector only marked windows_touched for a fixed path set.
    A PR that ADDS or RENAMES-IN a test file must now get its first Windows run before merge.
    """

    ROOT = Path(__file__).resolve().parent.parent
    WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"
    STEP_NAME = "Detect Windows-sensitive changes"

    def _detector_script(self):
        import yaml
        text = self.WORKFLOW.read_text(encoding="utf-8").replace("\r\n", "\n")
        jobs = yaml.safe_load(text)["jobs"]
        for step in jobs["windows-sensitive-paths"]["steps"]:
            if step.get("name") == self.STEP_NAME:
                return step["run"]
        self.fail("detector step not found in ci.yml")

    def _run_detector(self, base_files, branch_changes, branch_deletes=(),
                      publish_base_ref=True):
        bash = WindowsAggregatorBehaviourTest._working_bash()
        if bash is None:
            self.skipTest("no working bash interpreter on this host")
        git_env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
                       GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid")

        def git(repo, *args):
            return subprocess.run(["git", "-c", "core.autocrlf=false", *args], cwd=str(repo),
                                  env=git_env, check=True, capture_output=True,
                                  encoding="utf-8", errors="replace")

        def write(repo, rel, content):
            target = repo / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            git(repo, "init", "-q")
            for rel, content in base_files.items():
                write(repo, rel, content)
            git(repo, "add", "-A")
            git(repo, "commit", "-q", "-m", "base")
            base_sha = git(repo, "rev-parse", "HEAD").stdout.strip()
            if publish_base_ref:
                git(repo, "update-ref", "refs/remotes/origin/main", base_sha)
            git(repo, "checkout", "-q", "-b", "feature")
            for rel in branch_deletes:
                git(repo, "rm", "-q", rel)
            for rel, content in branch_changes.items():
                write(repo, rel, content)
            git(repo, "add", "-A")
            git(repo, "commit", "-q", "-m", "change")

            out_file = Path(tmp) / "github_output"
            out_file.write_text("", encoding="utf-8")
            script = (self._detector_script()
                      .replace("${{ github.event_name }}", "pull_request")
                      .replace("${{ github.base_ref }}", "main"))
            env = dict(os.environ, GITHUB_OUTPUT=out_file.as_posix())
            # bash -e mirrors the GitHub Actions default shell for run: steps.
            proc = subprocess.run([bash, "-e", "-c", script], cwd=str(repo), env=env,
                                  capture_output=True, encoding="utf-8",
                                  errors="replace", timeout=120)
            outputs = out_file.read_text(encoding="utf-8")
        return proc.returncode, outputs + proc.stdout + proc.stderr

    BASE = {"README.md": "# repo\n", "docs/notes.md": "notes\n",
            "tests/test_old.py": "def test_old():\n    pass\n"}

    def _assert_touched(self, rc, out, expected):
        self.assertEqual(rc, 0, out)
        self.assertIn(f"windows_touched={expected}", out, out)

    def test_added_python_test_file_marks_windows_touched(self):
        rc, out = self._run_detector(self.BASE,
                                     {"tests/test_new.py": "def test_new():\n    pass\n"})
        self._assert_touched(rc, out, "true")

    def test_renamed_in_python_test_file_marks_windows_touched(self):
        # Shape of PR #956: a non-collected name renamed into the collected tests/test_*.py.
        base = dict(self.BASE, **{"tests/init_project_worktree_test.py": "def test_x():\n    pass\n"})
        rc, out = self._run_detector(
            base,
            {"tests/test_init_project_worktree.py": "def test_x():\n    pass\n"},
            branch_deletes=["tests/init_project_worktree_test.py"])
        self._assert_touched(rc, out, "true")

    def test_added_node_test_file_marks_windows_touched(self):
        rc, out = self._run_detector(self.BASE,
                                     {"tests/new-thing.test.mjs": "export {};\n"})
        self._assert_touched(rc, out, "true")

    def test_added_shell_test_file_marks_windows_touched(self):
        rc, out = self._run_detector(self.BASE,
                                     {"tests/new-thing.sh": "#!/bin/sh\ntrue\n"})
        self._assert_touched(rc, out, "true")

    def test_docs_only_change_stays_untouched(self):
        # Control: a docs-only change must not gain Windows coverage.
        rc, out = self._run_detector(self.BASE, {"docs/new.md": "new doc\n"})
        self._assert_touched(rc, out, "false")

    def test_modified_existing_test_file_stays_untouched(self):
        # Control: only ADDED or RENAMED-IN test files are forced; a plain edit is not.
        rc, out = self._run_detector(
            self.BASE, {"tests/test_old.py": "def test_old():\n    assert True\n"})
        self._assert_touched(rc, out, "false")

    def test_undeterminable_diff_fails_closed_as_touched(self):
        # The base ref cannot be resolved, so the diff cannot be computed: treat as touched.
        rc, out = self._run_detector(self.BASE, {"docs/new.md": "new doc\n"},
                                     publish_base_ref=False)
        self._assert_touched(rc, out, "true")


class PipInstallSingleSourceTest(unittest.TestCase):
    """requirements-ci.txt is the single source for CI Python test dependencies.

    Drift class: main-full.yml went red repeatedly because its inline `pip install`
    list lagged ci.yml (missing pyflakes, then missing cryptography==50.0.2). A workflow
    pip step that lists a requirements-ci.txt package inline must fail the lint.
    """

    REQUIREMENTS = "pyyaml\npytest\npytest-timeout\npyflakes\ncryptography==50.0.2\n"

    def setUp(self):
        self.fixture_root = Path(tempfile.mkdtemp(prefix="ci-pip-single-source-"))
        self.workflows_dir = self.fixture_root / ".github" / "workflows"
        self.workflows_dir.mkdir(parents=True)
        (self.fixture_root / "requirements-ci.txt").write_text(self.REQUIREMENTS, encoding="utf-8")

    def tearDown(self):
        shutil.rmtree(self.fixture_root, ignore_errors=True)

    def _lint_run(self, run):
        """Lint one workflow whose only step runs `run`; return (exit_code, all findings)."""
        workflow = {
            "name": "CI",
            "on": "push",
            "permissions": {"contents": "read"},
            "jobs": {"deps": {"runs-on": "ubuntu-latest",
                              "steps": [{"name": "Install", "run": run}]}},
        }
        (self.workflows_dir / "wf.yml").write_text(json.dumps(workflow), encoding="utf-8")
        return ci_workflow_lint.lint_workflows(str(self.fixture_root))

    def test_full_inline_list_of_shared_packages_fails(self):
        exit_code, findings = self._lint_run("pip install pyyaml pytest pytest-timeout pyflakes cryptography==50.0.2")
        self.assertEqual(exit_code, 1, findings)
        self.assertEqual(len(findings), 1, findings)
        self.assertIn("wf.yml", findings[0])
        self.assertIn("requirements-ci.txt", findings[0])

    def test_partial_inline_list_drift_fails(self):
        # The exact drift shape: an inline list that lags the single source (no pyflakes).
        exit_code, findings = self._lint_run("pip install pyyaml pytest")
        self.assertEqual(exit_code, 1, findings)
        self.assertEqual(len(findings), 1, findings)
        self.assertIn("requirements-ci.txt", findings[0])

    def test_pinned_inline_shared_package_fails(self):
        exit_code, findings = self._lint_run("pip install cryptography==50.0.2")
        self.assertEqual(exit_code, 1, findings)
        self.assertIn("requirements-ci.txt", findings[0])

    def test_python_dash_m_pip_inline_shared_package_fails(self):
        exit_code, findings = self._lint_run("python -m pip install pyflakes")
        self.assertEqual(exit_code, 1, findings)
        self.assertIn("requirements-ci.txt", findings[0])

    def test_inline_shared_package_on_later_line_of_multiline_run_fails(self):
        exit_code, findings = self._lint_run("echo start\npip install pyyaml\necho done")
        self.assertEqual(exit_code, 1, findings)
        self.assertIn("requirements-ci.txt", findings[0])

    def test_single_source_reference_passes(self):
        # Control: the compliant form must produce no finding at all.
        exit_code, findings = self._lint_run("pip install -r requirements-ci.txt")
        self.assertEqual((exit_code, findings), (0, []))

    def test_unrelated_package_install_passes(self):
        # Control: packages outside requirements-ci.txt (playwright) stay inline by design.
        exit_code, findings = self._lint_run("pip install playwright && playwright install chromium")
        self.assertEqual((exit_code, findings), (0, []))


class Ps1SyntaxCheckGateStrengthTest(unittest.TestCase):
    """ps1-syntax-check in ci.yml must invoke the real PowerShell AST parser via pwsh.

    tools/check-ps1-syntax.sh is a local non-gating convenience for POSIX hosts without
    PowerShell; substituting it into the windows-latest CI gate weakens a gate under an
    unchanged name.
    """

    ROOT = Path(__file__).resolve().parent.parent
    CI_YML = ROOT / ".github" / "workflows" / "ci.yml"
    PS1_PARSER = ROOT / "tools" / "check-ps1-syntax.ps1"

    # Executable form only: a line that starts with `&` (after indentation) and names the
    # parser script. Callers strip PowerShell comments before matching.
    _PS1_PARSER_INVOKE = re.compile(
        r'^\s*&\s+["\']?(?:\./)?tools/check-ps1-syntax\.ps1["\']?(?:\s|$)',
        re.MULTILINE,
    )

    @staticmethod
    def _strip_ps_comments(text):
        """Drop PowerShell block comments (<# #>) and line comments (# ...) from text.

        Fail-closed: stripping only ever removes text, so an invocation that is
        truncated or commented out cannot match afterwards.
        """
        text = re.sub(r"<#.*?#>", "", text, flags=re.DOTALL)
        return "\n".join(re.sub(r"(^|\s)#.*$", "", line) for line in text.splitlines())

    @staticmethod
    def _validate_ps1_syntax_job(ci_doc, ps1_source):
        job = (ci_doc.get("jobs") or {}).get("ps1-syntax-check")
        if not isinstance(job, dict):
            return "jobs.ps1-syntax-check missing"
        if job.get("runs-on") != "windows-latest":
            return f"expected runs-on 'windows-latest', got {job.get('runs-on')!r}"
        if job.get("continue-on-error"):
            return "ps1-syntax-check must not set continue-on-error"
        # This validator does not evaluate expressions. Any if: on the job is refused,
        # because a literal false (or any expression) can disable the gate silently.
        if "if" in job:
            return "jobs.ps1-syntax-check must not set if: (validator does not evaluate conditions)"
        steps = [s for s in (job.get("steps") or []) if s.get("name") == "Check PowerShell syntax"]
        if len(steps) != 1:
            return f"expected 1 'Check PowerShell syntax' step, got {len(steps)}"
        step = steps[0]
        if step.get("shell") != "pwsh":
            return f"expected shell 'pwsh', got {step.get('shell')!r}"
        if step.get("continue-on-error"):
            return "step must not set continue-on-error"
        if "if" in step:
            return "'Check PowerShell syntax' step must not set if: (validator does not evaluate conditions)"
        run_norm = Ps1SyntaxCheckGateStrengthTest._strip_ps_comments(step.get("run") or "").replace("\\", "/")
        if not Ps1SyntaxCheckGateStrengthTest._PS1_PARSER_INVOKE.search(run_norm):
            return f"expected executable tools/check-ps1-syntax.ps1 invocation, got {step.get('run')!r}"
        if "check-ps1-syntax.sh" in run_norm:
            return "must not substitute check-ps1-syntax.sh for PowerShell AST parser"
        parser_source = Ps1SyntaxCheckGateStrengthTest._strip_ps_comments(ps1_source)
        if "[System.Management.Automation.Language.Parser]::ParseInput" not in parser_source:
            return "tools/check-ps1-syntax.ps1 missing executable PowerShell AST Parser::ParseInput"
        return None

    def test_ci_ps1_syntax_check_invokes_pwsh_ast_parser(self):
        import yaml
        ci_doc = yaml.safe_load(self.CI_YML.read_text(encoding="utf-8", errors="replace"))
        self.assertTrue(self.PS1_PARSER.is_file(), "tools/check-ps1-syntax.ps1 missing")
        ps1_source = self.PS1_PARSER.read_text(encoding="utf-8", errors="replace")
        err = self._validate_ps1_syntax_job(ci_doc, ps1_source)
        self.assertIsNone(err, f"ps1-syntax-check gate weakened: {err}")

    def test_validator_rejects_bash_approximation_substitution(self):
        import yaml
        ci_doc = yaml.safe_load(self.CI_YML.read_text(encoding="utf-8", errors="replace"))
        ps1_source = self.PS1_PARSER.read_text(encoding="utf-8", errors="replace")
        mutated = json.loads(json.dumps(ci_doc))
        for step in mutated["jobs"]["ps1-syntax-check"]["steps"]:
            if step.get("name") == "Check PowerShell syntax":
                step["shell"] = "bash"
                step["run"] = "bash ./tools/check-ps1-syntax.sh .\n"
        err = self._validate_ps1_syntax_job(mutated, ps1_source)
        self.assertIsNotNone(err)
        self.assertIn("pwsh", err)

    def _ps1_source(self):
        return self.PS1_PARSER.read_text(encoding="utf-8", errors="replace")

    def _mutated_ci_doc(self, mutate):
        import yaml
        doc = yaml.safe_load(self.CI_YML.read_text(encoding="utf-8", errors="replace"))
        mutate(doc)
        return doc

    @staticmethod
    def _ps1_step(doc):
        job = doc["jobs"]["ps1-syntax-check"]
        return next(s for s in job["steps"] if s.get("name") == "Check PowerShell syntax")

    def test_validator_rejects_commented_out_parser_invocation(self):
        """Mutant: the parser line is commented out; the script path must not count as an invocation."""
        import yaml
        text = self.CI_YML.read_text(encoding="utf-8", errors="replace")
        line = r'          & ".\tools\check-ps1-syntax.ps1" -RepoRoot "."'
        self.assertIn(line, text, "real ci.yml invocation line not found; mutant would be a no-op")
        mutated = yaml.safe_load(text.replace(line, "          # " + line.lstrip()))
        err = self._validate_ps1_syntax_job(mutated, self._ps1_source())
        self.assertIsNotNone(err)
        self.assertIn("invocation", err)

    def test_validator_rejects_commented_out_parser_in_block_comment(self):
        """Mutant: the parser line sits inside a PowerShell block comment."""
        doc = self._mutated_ci_doc(lambda d: None)
        step = self._ps1_step(doc)
        step["run"] = "<#\n& \"./tools/check-ps1-syntax.ps1\" -RepoRoot \".\"\n#>\n"
        err = self._validate_ps1_syntax_job(doc, self._ps1_source())
        self.assertIsNotNone(err)
        self.assertIn("invocation", err)

    def test_validator_rejects_commented_out_parseinput_in_script(self):
        """Mutant: the AST ParseInput call is commented out inside the parser script."""
        ps1 = self._ps1_source()
        call = "[System.Management.Automation.Language.Parser]::ParseInput"
        self.assertIn(call, ps1, "real parser script call not found; mutant would be a no-op")
        doc = self._mutated_ci_doc(lambda d: None)
        err = self._validate_ps1_syntax_job(doc, ps1.replace(call, "# " + call))
        self.assertIsNotNone(err)
        self.assertIn("ParseInput", err)

    def test_validator_rejects_false_if_on_job(self):
        """Mutant: job disabled with if: false (GitHub skips the job entirely)."""
        for value in (False, "false", "${{ false }}"):
            with self.subTest(value=value):
                def mutate(d, value=value):
                    d["jobs"]["ps1-syntax-check"]["if"] = value
                err = self._validate_ps1_syntax_job(self._mutated_ci_doc(mutate), self._ps1_source())
                self.assertIsNotNone(err)
                self.assertIn("if:", err)

    def test_validator_rejects_false_if_on_parser_step(self):
        """Mutant: the parser step disabled with if: false."""
        for value in (False, "false", "${{ false }}"):
            with self.subTest(value=value):
                def mutate(d, value=value):
                    self._ps1_step(d)["if"] = value
                err = self._validate_ps1_syntax_job(self._mutated_ci_doc(mutate), self._ps1_source())
                self.assertIsNotNone(err)
                self.assertIn("if:", err)
