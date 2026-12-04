"""stats-refresh opens its PR with STATS_REFRESH_PR_TOKEN, never GITHUB_TOKEN.

A PR opened with the Actions GITHUB_TOKEN is authored by github-actions[bot].
GitHub holds the pull_request workflow runs of such a PR in action_required
with zero jobs, so the PR never receives its required checks (PR #1560). The
refresh must open and edit its PR with a repository secret token, and must
fail before anything is pushed when that secret is unset, naming the secret
and its scopes, instead of falling back to GITHUB_TOKEN quietly.

Behavioural: the preflight step's run script is executed under bash with the
secret set and unset, and the PR step's env is read from the parsed workflow.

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
PR_STEP = "Create or update pull request"
AUTO_MERGE_STEP = "Enable auto-merge on PR"
PUSH_STEP = "Push branch"
TOKEN_VALUE = "${{ secrets.STATS_REFRESH_PR_TOKEN }}"


def _steps():
    with WORKFLOW.open(encoding="utf-8") as handle:
        workflow = yaml.safe_load(handle)
    return workflow["jobs"]["refresh-stats"]["steps"]


def _step(name):
    matches = [step for step in _steps() if step.get("name") == name]
    if len(matches) != 1:
        raise AssertionError(f"expected one step named {name!r}, found {len(matches)}")
    return matches[0]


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


if __name__ == "__main__":
    unittest.main()
