#!/usr/bin/env python3
"""
Tests for multi-range evaluation in tools/linux_shape_check.py.

A push of more than one ref hands the checker one --range per ref. Every range must be
evaluated: the union of changed files is what gets checked. A range git cannot evaluate, an
empty --range value, or a newline-joined value must FAIL the gate (rc 1), never read as an
empty file list (which skips the check silently).

Each case builds a real throwaway git repository in a temp dir; nothing touches the network.
"""

import contextlib
import io
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent.parent / "tools"))

import linux_shape_check as lsc  # noqa: E402

GIT_USER = ["-c", "user.email=t@example.com", "-c", "user.name=t", "-c", "core.autocrlf=false"]


class _TwoBranchRepo(unittest.TestCase):
    """Base on main; feat-a adds hooks/a.sh; feat-b adds tests/b.test.mjs."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self._tmp.name)
        self._git("init", "-q", "-b", "main")
        self._commit("base.txt", "base\n", "base")
        self.base = self._git("rev-parse", "HEAD").strip()
        self._git("checkout", "-q", "-b", "feat-a")
        self._commit("hooks/a.sh", "echo a\n", "add a")
        self.sha_a = self._git("rev-parse", "HEAD").strip()
        self._git("checkout", "-q", "main")
        self._git("checkout", "-q", "-b", "feat-b")
        self._commit("tests/b.test.mjs", "export {};\n", "add b")
        self.sha_b = self._git("rev-parse", "HEAD").strip()
        self.range_a = f"{self.base}..{self.sha_a}"
        self.range_b = f"{self.base}..{self.sha_b}"

    def tearDown(self):
        self._tmp.cleanup()

    def _git(self, *args):
        return subprocess.run(
            ["git", *GIT_USER, *args],
            cwd=self.repo,
            check=True,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
        ).stdout

    def _commit(self, path, text, message):
        target = self.repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        self._git("add", "-A")
        self._git("commit", "-q", "-m", message)


class TestEveryRangeIsEvaluated(_TwoBranchRepo):
    def test_union_contains_files_from_each_range(self):
        files = lsc.changed_files_for_ranges([self.range_a, self.range_b], self.repo)
        self.assertIn("hooks/a.sh", files)
        self.assertIn("tests/b.test.mjs", files)

    def test_single_range_still_lists_its_files(self):
        files = lsc.changed_files_for_ranges([self.range_b], self.repo)
        self.assertEqual(files, ["tests/b.test.mjs"])


class TestUnevaluableRangesFail(_TwoBranchRepo):
    def test_unknown_ref_raises(self):
        with self.assertRaises(lsc.RangeError):
            lsc.get_changed_files("no-such-ref..HEAD", self.repo)

    def test_one_bad_range_fails_even_beside_a_good_one(self):
        with self.assertRaises(lsc.RangeError):
            lsc.changed_files_for_ranges([self.range_a, "no-such-ref..HEAD"], self.repo)

    def test_empty_range_value_raises(self):
        with self.assertRaises(lsc.RangeError):
            lsc.get_changed_files("", self.repo)

    def test_newline_joined_value_raises(self):
        # The old call shape: several ranges crammed into one --range string.
        with self.assertRaises(lsc.RangeError):
            lsc.get_changed_files(f"{self.range_a}\n{self.range_b}", self.repo)


def _run_main(argv, repo):
    """Run lsc.main() with argv against the fixture repo; return (rc, stdout)."""
    buf = io.StringIO()
    with mock.patch("sys.argv", ["linux_shape_check.py", *argv]), \
            mock.patch("linux_shape_check.get_repo_root", return_value=repo), \
            mock.patch("linux_shape_check.host_is_windows", return_value=False), \
            mock.patch("linux_shape_check.run_native_leg", return_value=0), \
            contextlib.redirect_stdout(buf):
        rc = lsc.main()
    return rc, buf.getvalue()


class TestMainWithRanges(_TwoBranchRepo):
    def test_two_ranges_trigger_on_the_union(self):
        rc, out = _run_main(["--range", self.range_a, "--range", self.range_b], self.repo)
        self.assertEqual(rc, 0)
        self.assertIn("TRIGGER: 2 changed file(s)", out)

    def test_malformed_range_fails_the_gate(self):
        rc, out = _run_main(["--range", "no-such-ref..HEAD"], self.repo)
        self.assertEqual(rc, 1)
        self.assertIn("ERROR", out)

    def test_empty_range_value_fails_the_gate(self):
        rc, out = _run_main(["--range", ""], self.repo)
        self.assertEqual(rc, 1)
        self.assertIn("ERROR", out)


class _MainMovedRepo(unittest.TestCase):
    """feat forks from main, then main GAINS tests/new.test.mjs (the landing during a push).

    origin/main is pinned to main's tip, as a fetched remote-tracking ref would be. feat adds
    hooks/a.sh. The branch's own change is therefore exactly hooks/a.sh.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self._tmp.name)
        self._git("init", "-q", "-b", "main")
        self._commit("base.txt", "base\n", "base")
        self._git("checkout", "-q", "-b", "feat")
        self._commit("hooks/a.sh", "echo a\n", "add a")
        self._git("checkout", "-q", "main")
        self._commit("tests/new.test.mjs", "export {};\n", "main gains a file after the fork")
        self._git("update-ref", "refs/remotes/origin/main", "main")
        self._git("checkout", "-q", "feat")

    def tearDown(self):
        self._tmp.cleanup()

    def _git(self, *args):
        return subprocess.run(
            ["git", *GIT_USER, *args],
            cwd=self.repo,
            check=True,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
        ).stdout

    def _commit(self, path, text, message):
        target = self.repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        self._git("add", "-A")
        self._git("commit", "-q", "-m", message)


def _run_main_spy(argv, repo):
    """Run main() and record (ranges, changed files) of each changed_files_for_ranges call."""
    seen = []
    real = lsc.changed_files_for_ranges

    def spy(ranges, root):
        files = real(ranges, root)
        seen.append((list(ranges), files))
        return files

    with mock.patch("linux_shape_check.changed_files_for_ranges", side_effect=spy):
        rc, out = _run_main(argv, repo)
    return rc, out, seen


class TestDefaultRangeIsMergeBase(_MainMovedRepo):
    def test_default_lists_only_the_branch_change(self):
        # Old default origin/main..HEAD also lists tests/new.test.mjs (main's own addition).
        rc, out, seen = _run_main_spy([], self.repo)
        self.assertEqual(seen[0][1], ["hooks/a.sh"])
        self.assertEqual(seen[0][0], ["origin/main...HEAD"])
        self.assertEqual(rc, 0)
        self.assertIn("TRIGGER: 1 changed file(s)", out)

    def test_branch_that_merged_main_gets_the_same_list(self):
        self._git("merge", "-q", "--no-edit", "origin/main")
        self.assertEqual(lsc.get_changed_files("origin/main..HEAD", self.repo), ["hooks/a.sh"])
        rc, out, seen = _run_main_spy([], self.repo)
        self.assertEqual(seen[0][1], ["hooks/a.sh"])
        self.assertEqual(rc, 0)

    def test_branch_deletion_and_rename_sides_still_count(self):
        # --no-renames: a rename lists both the deleted old path and the new path.
        self._git("mv", "base.txt", "hooks/base.sh")
        self._git("commit", "-q", "-m", "rename base into hooks")
        _, _, seen = _run_main_spy([], self.repo)
        self.assertIn("base.txt", seen[0][1])
        self.assertIn("hooks/base.sh", seen[0][1])

    def test_orphan_branch_fails_closed(self):
        self._git("checkout", "-q", "--orphan", "orph")
        self._commit("orphan.txt", "orphan\n", "orphan root")
        rc, out, seen = _run_main_spy([], self.repo)
        self.assertEqual(rc, 1)
        self.assertIn("ERROR", out)

    def test_missing_origin_main_fails_closed(self):
        self._git("update-ref", "-d", "refs/remotes/origin/main")
        rc, out, seen = _run_main_spy([], self.repo)
        self.assertEqual(rc, 1)
        self.assertIn("ERROR", out)

    def test_explicit_two_dot_range_keeps_its_meaning(self):
        rc, out, seen = _run_main_spy(["--range", "origin/main..HEAD"], self.repo)
        self.assertEqual(seen[0][1], ["hooks/a.sh", "tests/new.test.mjs"])
        self.assertEqual(rc, 0)


if __name__ == "__main__":
    unittest.main()
