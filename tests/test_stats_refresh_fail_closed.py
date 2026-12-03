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

    def regenerate(self, require_authoritative=False):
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
        if require_authoritative:
            argv.append("--require-authoritative")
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


class RequireAuthoritativeTest(_RepoCase):
    """(f-d5d15b01) `--require-authoritative` refuses any refresh that is not gh-api plus a human.

    Unlike the comparison rules, this holds even when the committed snapshot is
    already degraded (git-log, authors_human 0): the prior value cannot excuse it.
    """

    def test_flag_refuses_git_log_prior_when_gh_unavailable(self):
        # Degraded prior (git-log, 0 humans); no gh-api, no human identity.
        # Without the flag the refresh passes (no downgrade relative to prior).
        self.commit("feat: first change (#1)")
        self.commit("fix: second change (#2)")
        self.write_snapshot(merged_prs=2, source="git-log", authors_human=0)
        before = self.snapshot_bytes()
        self.gh_rc, self.gh_stdout = 1, ""

        rc, _out, err = self.regenerate(require_authoritative=True)

        self.assertNotEqual(rc, 0, "degraded prior must not excuse a non-authoritative refresh")
        self.assertIn("REFUSED", err)
        self.assertEqual(self.snapshot_bytes(), before, "stats.json must be left unchanged")

    def test_flag_refuses_gh_available_but_no_human_identity(self):
        # gh-api succeeds, but no human identity resolves (authors_human 0).
        self.commit("feat: first change (#1)")
        self.commit("fix: second change (#2)")
        self.write_snapshot(merged_prs=2, source="git-log", authors_human=0)
        before = self.snapshot_bytes()
        self.gh_rc, self.gh_stdout = 0, "3\n"

        rc, _out, err = self.regenerate(require_authoritative=True)

        self.assertNotEqual(rc, 0, "authors_human 0 must be refused under the flag")
        self.assertIn("REFUSED", err)
        self.assertEqual(self.snapshot_bytes(), before, "stats.json must be left unchanged")

    def test_flag_refuses_absent_prior_when_gh_unavailable(self):
        # Bootstrap is not an exemption under the flag.
        self.commit("feat: first change (#1)")
        self.assertFalse(self.stats_file.exists())
        self.gh_rc, self.gh_stdout = 1, ""

        rc, _out, err = self.regenerate(require_authoritative=True)

        self.assertNotEqual(rc, 0, "bootstrap without gh-api or a human must be refused")
        self.assertIn("REFUSED", err)
        self.assertFalse(self.stats_file.exists(), "no stats.json may be created")

    def test_flag_control_gh_and_human_identity_writes(self):
        # Control: gh-api available and a human identity configured -> accepted.
        self.commit("feat: first change (#1)")
        self.commit("fix: second change (#2)")
        self.write_snapshot(merged_prs=2, source="git-log", authors_human=0)
        self.gh_rc, self.gh_stdout = 0, "3\n"
        os.environ["AESOP_HUMAN_EMAILS"] = HUMAN_EMAIL

        rc, _out, _err = self.regenerate(require_authoritative=True)

        self.assertEqual(rc, 0)
        written = json.loads(self.snapshot_bytes().decode("utf-8"))
        self.assertEqual(written["git"]["merged_prs"], 3)
        self.assertEqual(written["git"]["merged_prs_source"], "gh-api")
        self.assertEqual(written["git"]["authors_human"], 1)

    def test_without_flag_degraded_prior_still_accepted(self):
        # Control: without the flag, today's behaviour is unchanged. A git-log /
        # 0-human prior with no gh-api is not a downgrade, so it still writes.
        self.commit("feat: first change (#1)")
        self.commit("fix: second change (#2)")
        self.write_snapshot(merged_prs=2, source="git-log", authors_human=0)
        self.gh_rc, self.gh_stdout = 1, ""

        rc, _out, _err = self.regenerate()

        self.assertEqual(rc, 0)
        written = json.loads(self.snapshot_bytes().decode("utf-8"))
        self.assertEqual(written["git"]["merged_prs_source"], "git-log")


def _fixed_regenerated():
    """A complete, valid regenerated object with a non-ASCII label (encoding probe)."""
    return {
        "generated_at": "2026-12-01T00:00:00+00:00",
        "git": {
            "merged_prs": 1,
            "merged_prs_source": "git-log",
            "authors_human": 0,
            "total_commits": 1,
        },
        "label": "café → ok",
        "z_key": 1,
        "a_key": 2,
    }


class MalformedSnapshotTest(_RepoCase):
    """(1) A present but malformed snapshot must refuse, never bypass the guard.

    Only a genuinely absent prior file is the bootstrap path.
    """

    def _prior_then_regenerate(self, text):
        """Write `text` as the prior snapshot, regenerate, return (rc, stderr, before, after).

        The helper keeps its own checks; each test body also asserts directly.
        """
        self.commit("feat: first change (#1)")
        self.stats_file.write_text(text, encoding="utf-8")
        before = self.snapshot_bytes()
        self.gh_rc, self.gh_stdout = 1, ""

        rc, _out, err = self.regenerate()
        after = self.snapshot_bytes()

        self.assertNotEqual(rc, 0, "malformed prior must fail closed (non-zero exit)")
        self.assertEqual(after, before, "stats.json must be left unchanged")
        return rc, err, before, after

    def test_prior_without_git_object_is_refused(self):
        rc, err, before, after = self._prior_then_regenerate(
            json.dumps({"generated_at": "2026-12-01T00:00:00+00:00"})
        )
        self.assertNotEqual(rc, 0, "prior without a git object must exit non-zero")
        self.assertIn("REFUSED", err)
        self.assertEqual(after, before, "stats.json must be left unchanged")

    def test_prior_with_non_object_git_is_refused(self):
        rc, err, before, after = self._prior_then_regenerate(
            json.dumps({"git": "not-an-object"})
        )
        self.assertNotEqual(rc, 0, "prior with non-object git must exit non-zero")
        self.assertIn("REFUSED", err)
        self.assertEqual(after, before, "stats.json must be left unchanged")

    def test_prior_missing_required_fields_is_refused(self):
        rc, err, before, after = self._prior_then_regenerate(
            json.dumps({"git": {"merged_prs": 1}})
        )
        self.assertNotEqual(rc, 0, "prior missing required fields must exit non-zero")
        self.assertIn("REFUSED", err)
        self.assertEqual(after, before, "stats.json must be left unchanged")

    def test_prior_with_non_integer_count_is_refused(self):
        rc, err, before, after = self._prior_then_regenerate(json.dumps(
            {"git": {"merged_prs": "1", "merged_prs_source": "git-log", "authors_human": 0}}
        ))
        self.assertNotEqual(rc, 0, "prior with a non-integer count must exit non-zero")
        self.assertIn("REFUSED", err)
        self.assertEqual(after, before, "stats.json must be left unchanged")

    def test_prior_with_invalid_source_is_refused(self):
        rc, err, before, after = self._prior_then_regenerate(json.dumps(
            {"git": {"merged_prs": 1, "merged_prs_source": "bogus", "authors_human": 0}}
        ))
        self.assertNotEqual(rc, 0, "prior with an invalid source must exit non-zero")
        self.assertIn("REFUSED", err)
        self.assertEqual(after, before, "stats.json must be left unchanged")

    def test_corrupt_prior_json_is_refused(self):
        rc, err, before, after = self._prior_then_regenerate("{not valid json")
        self.assertNotEqual(rc, 0, "corrupt prior JSON must exit non-zero")
        self.assertIn("REFUSED", err)
        self.assertEqual(after, before, "stats.json must be left unchanged")

    def test_regenerated_object_without_git_is_refused(self):
        self.commit("feat: first change (#1)")
        self.write_snapshot(merged_prs=1, source="git-log", authors_human=0)
        before = self.snapshot_bytes()
        self.gh_rc, self.gh_stdout = 1, ""
        malformed = {"generated_at": "2026-12-01T00:00:00+00:00"}

        with mock.patch.object(self_stats.StatsCounter, "to_dict_with_metadata", return_value=malformed):
            rc, _out, _err = self.regenerate()

        self.assertNotEqual(rc, 0, "malformed regenerated object must fail closed")
        self.assertEqual(self.snapshot_bytes(), before, "stats.json must be left unchanged")

    def test_regenerated_git_missing_authors_human_is_refused(self):
        self.commit("feat: first change (#1)")
        self.write_snapshot(merged_prs=1, source="git-log", authors_human=0)
        before = self.snapshot_bytes()
        self.gh_rc, self.gh_stdout = 1, ""
        malformed = {
            "generated_at": "2026-12-01T00:00:00+00:00",
            "git": {"merged_prs": 1, "merged_prs_source": "git-log"},
        }

        with mock.patch.object(self_stats.StatsCounter, "to_dict_with_metadata", return_value=malformed):
            rc, _out, _err = self.regenerate()

        self.assertNotEqual(rc, 0, "regenerated git without authors_human must fail closed")
        self.assertEqual(self.snapshot_bytes(), before, "stats.json must be left unchanged")

    def test_absent_prior_file_bootstraps(self):
        # Control: a genuinely absent prior file is the only bootstrap path.
        self.commit("feat: first change (#1)")
        self.assertFalse(self.stats_file.exists())
        self.gh_rc, self.gh_stdout = 1, ""

        rc, _out, _err = self.regenerate()

        self.assertEqual(rc, 0)
        written = json.loads(self.snapshot_bytes().decode("utf-8"))
        self.assertEqual(written["git"]["merged_prs"], 1)
        self.assertEqual(written["git"]["merged_prs_source"], "git-log")


class SourceDowngradeTest(_RepoCase):
    """(2) Any gh-api -> non-gh-api source downgrade is refused, whatever the count."""

    def test_equal_count_downgrade_is_refused(self):
        # Prior gh-api 1, refresh falls back to git-log 1: equal count must still refuse.
        self.commit("feat: first change (#1)")
        self.write_snapshot(merged_prs=1, source="gh-api", authors_human=0)
        before = self.snapshot_bytes()
        self.gh_rc, self.gh_stdout = 1, ""

        rc, _out, _err = self.regenerate()

        self.assertNotEqual(rc, 0, "gh-api -> git-log downgrade must fail closed")
        self.assertEqual(self.snapshot_bytes(), before, "stats.json must be left unchanged")

    def test_guard_refuses_downgrade_at_equal_and_lower_counts(self):
        prior = {"git": {"merged_prs": 100, "merged_prs_source": "gh-api", "authors_human": 0}}
        for count in (100, 99, 1):
            regenerated = {"git": {"merged_prs": count, "merged_prs_source": "git-log", "authors_human": 0}}
            with self.subTest(count=count):
                self.assertTrue(
                    self_stats.regression_guard(prior, regenerated),
                    f"gh-api 100 -> git-log {count} must be refused",
                )

    def test_guard_accepts_upgrade_to_gh_api(self):
        # Control: moving from git-log to the authoritative gh-api source is not a regression.
        prior = {"git": {"merged_prs": 100, "merged_prs_source": "git-log", "authors_human": 0}}
        regenerated = {"git": {"merged_prs": 5, "merged_prs_source": "gh-api", "authors_human": 0}}
        self.assertEqual(self_stats.regression_guard(prior, regenerated), [])


class WritePathTest(_RepoCase):
    """(4) The regenerate write must be byte-identical to save_stats for the same data."""

    def test_regenerate_bytes_equal_save_stats_bytes(self):
        self.commit("feat: first change (#1)")
        self.gh_rc, self.gh_stdout = 1, ""
        other = self.root / "saved.json"

        with mock.patch.object(self_stats.StatsCounter, "to_dict_with_metadata", return_value=_fixed_regenerated()):
            rc, _out, _err = self.regenerate()
            regen_bytes = self.snapshot_bytes()
            self_stats.StatsCounter(repo_root=str(self.repo)).save_stats(str(other))

        self.assertEqual(rc, 0)
        self.assertEqual(regen_bytes, other.read_bytes())

    def test_written_bytes_are_lf_and_utf8_on_every_platform(self):
        self.commit("feat: first change (#1)")
        self.gh_rc, self.gh_stdout = 1, ""

        with mock.patch.object(self_stats.StatsCounter, "to_dict_with_metadata", return_value=_fixed_regenerated()):
            rc, _out, _err = self.regenerate()

        self.assertEqual(rc, 0)
        data = self.snapshot_bytes()
        self.assertNotIn(b"\r", data, "snapshot must not depend on the platform newline mode")
        self.assertEqual(json.loads(data.decode("utf-8"))["label"], "café → ok")


def _find_bash():
    """Return a bash that runs the repo's POSIX wrapper against Windows paths.

    On Windows, C:\\Windows\\System32\\bash.exe is WSL, which cannot reliably see
    the test's Windows temp tree, so only Git for Windows bash is used there.
    """
    if os.name == "nt":
        candidate = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Git" / "bin" / "bash.exe"
        return str(candidate) if candidate.exists() else None
    return shutil.which("bash")


@unittest.skipUnless(_find_bash(), "a POSIX bash is required to run scripts/verify-stats.sh")
class VerifyStatsExitCodeTest(unittest.TestCase):
    """(3) scripts/verify-stats.sh --regenerate must propagate a refusal as a process exit."""

    REPO_ROOT = Path(__file__).resolve().parent.parent

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="aesop-verify-stats-"))
        self.addCleanup(shutil.rmtree, str(self.root), True)
        (self.root / "scripts").mkdir()
        (self.root / "tools").mkdir()
        shutil.copy(str(self.REPO_ROOT / "scripts" / "verify-stats.sh"), str(self.root / "scripts" / "verify-stats.sh"))
        shutil.copy(str(self.REPO_ROOT / "tools" / "self_stats.py"), str(self.root / "tools" / "self_stats.py"))
        empty_cfg = self.root / "empty.gitconfig"
        empty_cfg.write_text("", encoding="utf-8")
        self.env = dict(
            os.environ,
            GIT_CONFIG_GLOBAL=str(empty_cfg),
            GIT_CONFIG_NOSYSTEM="1",
            HOME=str(self.root),
        )
        for name in ("AESOP_HUMAN_EMAILS", "GH_TOKEN"):
            self.env.pop(name, None)
        self.stats_file = self.root / "stats.json"
        # No origin remote: the gh-api path is skipped, so the refresh uses git-log.
        subprocess.run(["git", "init", "-q"], cwd=str(self.root), env=self.env, check=True)
        (self.root / "f.txt").write_text("first\n", encoding="utf-8")
        commit_env = dict(
            self.env,
            GIT_AUTHOR_NAME="Human Dev",
            GIT_AUTHOR_EMAIL=HUMAN_EMAIL,
            GIT_COMMITTER_NAME="Human Dev",
            GIT_COMMITTER_EMAIL=HUMAN_EMAIL,
        )
        subprocess.run(["git", "add", "-A"], cwd=str(self.root), env=self.env, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "feat: first change (#1)"],
                       cwd=str(self.root), env=commit_env, check=True)

    def _run_regenerate(self):
        return subprocess.run(
            [_find_bash(), "scripts/verify-stats.sh", "--regenerate"],
            cwd=str(self.root),
            env=self.env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )

    def test_refusal_propagates_nonzero_process_exit(self):
        # Prior gh-api snapshot; this refresh has no gh source, so it is a downgrade.
        self.stats_file.write_text(json.dumps({
            "generated_at": "2026-12-01T00:00:00+00:00",
            "git": {"merged_prs": 1, "merged_prs_source": "gh-api", "authors_human": 0},
        }), encoding="utf-8")
        before = self.stats_file.read_bytes()

        proc = self._run_regenerate()

        self.assertNotEqual(proc.returncode, 0, f"refusal must exit non-zero; stderr={proc.stderr!r}")
        self.assertIn("REFUSED", proc.stderr)
        self.assertEqual(self.stats_file.read_bytes(), before)

    def test_bootstrap_exits_zero_and_writes(self):
        # Control: no prior file is the bootstrap path and must succeed.
        self.assertFalse(self.stats_file.exists())

        proc = self._run_regenerate()

        self.assertEqual(proc.returncode, 0, f"bootstrap must succeed; stderr={proc.stderr!r}")
        self.assertTrue(self.stats_file.exists())

    def test_require_authoritative_refusal_propagates_through_wrapper(self):
        # (f-d5d15b01) The wrapper must pass --require-authoritative through; a
        # git-log refresh with no gh origin is refused and exits non-zero.
        self.stats_file.write_text(json.dumps({
            "generated_at": "2026-12-01T00:00:00+00:00",
            "git": {"merged_prs": 1, "merged_prs_source": "git-log", "authors_human": 0},
        }), encoding="utf-8", errors="replace")
        before = self.stats_file.read_bytes()

        proc = subprocess.run(
            [_find_bash(), "scripts/verify-stats.sh", "--regenerate", "--require-authoritative"],
            cwd=str(self.root),
            env=self.env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )

        self.assertNotEqual(proc.returncode, 0, f"authoritative refusal must exit non-zero; stderr={proc.stderr!r}")
        self.assertIn("REFUSED", proc.stderr)
        self.assertEqual(self.stats_file.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
