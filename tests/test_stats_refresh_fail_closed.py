"""Fail-closed stats regeneration: never overwrite a committed snapshot with a regressed value.

Covers f-4efb612f. The scheduled stats-refresh run (no GH token, no git
identity configured) regenerated stats.json with merged_prs 1392 -> 1266
(gh-api source silently replaced by git-log) and authors_human 1 -> 0.
The regenerate path must refuse to write either regression.

Behavioural tests only: they drive tools/self_stats.main() against a real
throwaway git repo. The `gh` CLI is replaced at the subprocess boundary.

Run: python -m pytest tests/test_stats_refresh_fail_closed.py -v
"""

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

TOOLS_DIR = Path(__file__).parent.parent / "tools"
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import self_stats  # noqa: E402

_REAL_SUBPROCESS_RUN = subprocess.run
GH_ORIGIN = "https://github.com/example/fixture.git"
HUMAN_NAME = "Human Dev"
HUMAN_EMAIL = "human.dev@example.org"


class _RepoCase(unittest.TestCase):
    """Throwaway repo with no git identity, mirroring a bare CI checkout."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="aesop-stats-refresh-"))
        self.addCleanup(shutil.rmtree, str(self.root), True)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        empty_cfg = self.root / "empty.gitconfig"
        empty_cfg.write_text("", encoding="utf-8")
        env_patch = mock.patch.dict(
            os.environ,
            {
                "GIT_CONFIG_GLOBAL": str(empty_cfg),
                "GIT_CONFIG_NOSYSTEM": "1",
                "HOME": str(self.root),
            },
        )
        env_patch.start()
        self.addCleanup(env_patch.stop)
        os.environ.pop("AESOP_HUMAN_EMAILS", None)

        self._git("init", "-q")
        self._git("remote", "add", "origin", GH_ORIGIN)
        self.stats_file = self.root / "stats.json"
        self._n = 0
        self.gh_rc = 1
        self.gh_stdout = ""

    def _git(self, *args, env=None):
        return subprocess.run(
            ["git", *args],
            cwd=str(self.repo),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=True,
            env=env,
        )

    def commit(self, subject, name=HUMAN_NAME, email=HUMAN_EMAIL):
        self._n += 1
        (self.repo / f"file{self._n}.txt").write_text(f"{subject}\n", encoding="utf-8")
        env = dict(os.environ)
        env.update(
            GIT_AUTHOR_NAME=name,
            GIT_AUTHOR_EMAIL=email,
            GIT_COMMITTER_NAME=name,
            GIT_COMMITTER_EMAIL=email,
        )
        self._git("add", "-A")
        self._git("commit", "-q", "-m", subject, env=env)

    def write_snapshot(self, merged_prs, source, authors_human):
        data = {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "git": {
                "merged_prs": merged_prs,
                "merged_prs_source": source,
                "authors_human": authors_human,
                "total_commits": 0,
            },
        }
        self.stats_file.write_text(json.dumps(data), encoding="utf-8")

    def regenerate(self):
        """Run `self_stats.py --regenerate` in-process; return (exit_code, stdout, stderr)."""

        def fake_run(args, *a, **kw):
            if args and args[0] == "gh":
                return subprocess.CompletedProcess(
                    args,
                    returncode=self.gh_rc,
                    stdout=self.gh_stdout,
                    stderr="gh: To use GitHub CLI, please run: gh auth login",
                )
            return _REAL_SUBPROCESS_RUN(args, *a, **kw)

        argv = [
            "self_stats.py",
            "--regenerate",
            "--repo",
            str(self.repo),
            "--stats-file",
            str(self.stats_file),
        ]
        out, err = io.StringIO(), io.StringIO()
        # The gh-api path needs a GitHub origin slug. The test process rewrites
        # github.com remotes to a local sink (tests/__init__.py isolation), so
        # the slug is supplied at the seam instead of read from the remote.
        with mock.patch.object(sys, "argv", argv), \
                mock.patch.object(sys, "stdout", out), \
                mock.patch.object(sys, "stderr", err), \
                mock.patch.object(self_stats.GitStats, "_origin_slug", return_value="example/fixture"), \
                mock.patch.object(subprocess, "run", side_effect=fake_run):
            rc = self_stats.main()
        return rc or 0, out.getvalue(), err.getvalue()

    def snapshot_bytes(self):
        return self.stats_file.read_bytes()


class GhUnavailableRefreshTest(_RepoCase):
    """(a) A refresh without gh-api must not lower merged_prs with a weaker source."""

    def test_gh_unavailable_does_not_lower_gh_api_merged_prs(self):
        # Git history names 2 distinct PRs; the committed snapshot holds the
        # authoritative gh-api count of 3. A token-less refresh must not
        # publish the lower git-log count.
        self.commit("feat: first change (#1)")
        self.commit("fix: second change (#2)")
        self.write_snapshot(merged_prs=3, source="gh-api", authors_human=0)
        before = self.snapshot_bytes()
        self.gh_rc, self.gh_stdout = 1, ""

        rc, _out, _err = self.regenerate()

        self.assertNotEqual(rc, 0, "regression must fail closed (non-zero exit)")
        self.assertEqual(self.snapshot_bytes(), before, "stats.json must be left unchanged")

    def test_gh_available_refresh_writes_gh_api_count(self):
        # Control: with a working gh-api source the same refresh is accepted.
        self.commit("feat: first change (#1)")
        self.commit("fix: second change (#2)")
        self.write_snapshot(merged_prs=3, source="gh-api", authors_human=0)
        self.gh_rc, self.gh_stdout = 0, "3\n"

        rc, _out, _err = self.regenerate()

        self.assertEqual(rc, 0)
        written = json.loads(self.snapshot_bytes().decode("utf-8"))
        self.assertEqual(written["git"]["merged_prs"], 3)
        self.assertEqual(written["git"]["merged_prs_source"], "gh-api")


class HumanAuthorsRefreshTest(_RepoCase):
    """(b) authors_human must not be written as 0 when a human author is in history."""

    def test_authors_human_not_written_as_zero_when_snapshot_has_one(self):
        # History has a human author. With no git identity and no
        # AESOP_HUMAN_EMAILS (the CI situation), classification finds no human
        # and the count would drop 1 -> 0. That must be refused.
        self.commit("feat: first change (#1)")
        self.write_snapshot(merged_prs=1, source="git-log", authors_human=1)
        before = self.snapshot_bytes()
        self.gh_rc, self.gh_stdout = 1, ""

        rc, _out, _err = self.regenerate()

        self.assertNotEqual(rc, 0, "authors_human regression must fail closed")
        self.assertEqual(self.snapshot_bytes(), before, "stats.json must be left unchanged")

    def test_configured_human_identity_counts_human_author(self):
        # Control: when the human is declared, the regenerated count is 1.
        self.commit("feat: first change (#1)")
        self.write_snapshot(merged_prs=1, source="git-log", authors_human=1)
        self.gh_rc, self.gh_stdout = 1, ""
        os.environ["AESOP_HUMAN_EMAILS"] = HUMAN_EMAIL

        rc, _out, _err = self.regenerate()

        self.assertEqual(rc, 0)
        written = json.loads(self.snapshot_bytes().decode("utf-8"))
        self.assertEqual(written["git"]["authors_human"], 1)


if __name__ == "__main__":
    unittest.main()
