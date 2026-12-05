"""stats-refresh pushes, opens, edits, and arms its PR with STATS_REFRESH_PR_TOKEN.

A PR opened or updated with the Actions GITHUB_TOKEN does not trigger
pull_request workflow runs: PRs opened by github-actions[bot] sit in
action_required with zero jobs (PR #1560), and a synchronize push by
GITHUB_TOKEN to an existing open refresh PR starts no workflow runs at all.
The refresh must authenticate checkout/push, PR creation/edits, and auto-merge
arming with STATS_REFRESH_PR_TOKEN, and must fail before checkout or push when
that secret is unset.

Behavioural: the preflight step's run script is executed under bash with the
secret set and unset, and checkout/push/PR step credentials are checked against
the parsed workflow.

Run: python -m unittest tests.test_stats_refresh_pr_auth -v
"""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).parent))
from test_stats_refresh_pr_footer import _resolve_bash  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "stats-refresh.yml"
PREFLIGHT_STEP = "Require STATS_REFRESH_PR_TOKEN"
CHECKOUT_STEP = "Checkout main branch"
PR_STEP = "Create or update pull request"
AUTO_MERGE_STEP = "Enable auto-merge on PR"
PUSH_STEP = "Push branch"
TOKEN_VALUE = "${{ secrets.STATS_REFRESH_PR_TOKEN }}"
PUSH_AND_PR_STEPS = (CHECKOUT_STEP, PUSH_STEP, PR_STEP, AUTO_MERGE_STEP)
PUSH_AND_PR_COMMANDS = ("git push", "gh pr create", "gh pr edit", "gh pr merge")


def _steps():
    with WORKFLOW.open(encoding="utf-8") as handle:
        workflow = yaml.safe_load(handle)
    return workflow["jobs"]["refresh-stats"]["steps"]


def _step(name):
    matches = [step for step in _steps() if step.get("name") == name]
    if len(matches) != 1:
        raise AssertionError(f"expected one step named {name!r}, found {len(matches)}")
    return matches[0]


def _step_reads_default_github_token(step):
    default_tokens = ("secrets.GITHUB_TOKEN", "github.token")
    for mapping_key in ("env", "with"):
        mapping = step.get(mapping_key) or {}
        for value in mapping.values():
            text = str(value)
            if any(tok in text for tok in default_tokens):
                return True
    run_script = step.get("run") or ""
    for line in run_script.splitlines():
        if line.lstrip().startswith("#"):
            continue
        if any(tok in line for tok in default_tokens):
            return True
    return False


class StatsRefreshPrTokenTest(unittest.TestCase):

    def _run_preflight(self, token):
        script = _step(PREFLIGHT_STEP)["run"]
        with tempfile.TemporaryDirectory(prefix="stats-token-") as tmp:
            script_path = Path(tmp) / "preflight.sh"
            script_path.write_text(script, encoding="utf-8")
            env = dict(os.environ)
            env["STATS_REFRESH_PR_TOKEN"] = token
            return subprocess.run(
                [_resolve_bash(), script_path.as_posix()],
                cwd=tmp,
                env=env,
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )

    def test_unset_secret_fails_with_one_clear_line_naming_secret_and_scopes(self):
        # An unset secret reaches the step as an empty string.
        result = self._run_preflight("")
        self.assertNotEqual(result.returncode, 0, result.stdout)
        error_lines = [line for line in result.stderr.splitlines() if line.strip()]
        self.assertEqual(len(error_lines), 1, result.stderr)
        line = error_lines[0]
        self.assertIn("STATS_REFRESH_PR_TOKEN", line)
        self.assertIn("Contents: read and write", line)
        self.assertIn("Pull requests: read and write", line)
        self.assertIn("matt82198/aesop", line)

    def test_set_secret_passes_preflight(self):
        result = self._run_preflight("github_pat_fixture")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr.strip(), "")

    def test_preflight_runs_before_any_push(self):
        names = [step.get("name") for step in _steps()]
        self.assertLess(names.index(PREFLIGHT_STEP), names.index(PUSH_STEP))

    def test_pr_step_authenticates_with_refresh_token_only(self):
        env = _step(PR_STEP).get("env", {})
        self.assertEqual(env.get("GH_TOKEN"), TOKEN_VALUE, env)
        self.assertFalse(
            any("secrets.GITHUB_TOKEN" in str(value) for value in env.values()),
            env,
        )

    def test_auto_merge_step_uses_refresh_token(self):
        env = _step(AUTO_MERGE_STEP).get("env", {})
        self.assertEqual(env.get("GH_TOKEN"), TOKEN_VALUE, env)

    def test_branch_push_uses_refresh_token_and_no_push_or_pr_step_reads_github_token(
        self,
    ):
        names = [step.get("name") for step in _steps()]
        self.assertLess(names.index(PREFLIGHT_STEP), names.index(CHECKOUT_STEP))
        self.assertLess(names.index(CHECKOUT_STEP), names.index(PUSH_STEP))

        checkout_with = _step(CHECKOUT_STEP).get("with", {})
        self.assertEqual(checkout_with.get("token"), TOKEN_VALUE, checkout_with)
        self.assertIsNot(
            checkout_with.get("persist-credentials"), False, checkout_with
        )
        self.assertNotEqual(
            str(checkout_with.get("persist-credentials", "")).lower(),
            "false",
            checkout_with,
        )

        guarded_steps = {name: _step(name) for name in PUSH_AND_PR_STEPS}
        for step in _steps():
            run_lines = [
                line
                for line in (step.get("run") or "").splitlines()
                if not line.lstrip().startswith("#")
            ]
            run_body = "\n".join(run_lines)
            if any(cmd in run_body for cmd in PUSH_AND_PR_COMMANDS):
                guarded_steps[step.get("name", "<unnamed>")] = step

        offending = [
            name
            for name, step in guarded_steps.items()
            if _step_reads_default_github_token(step)
        ]
        self.assertEqual(offending, [], guarded_steps)


if __name__ == "__main__":
    unittest.main()
