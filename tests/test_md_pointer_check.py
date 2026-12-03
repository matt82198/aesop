"""Tests for scripts/md_pointer_check.py against throwaway Git repositories.

Each test builds its own repository in a temporary directory, copies the checker
into that repository's scripts/ folder (the checker locates its repo from its own
path), and runs it as a subprocess. No test touches the real checkout.
"""

import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
CHECKER = ROOT / "scripts" / "md_pointer_check.py"
PAGE = "examples/first-wave-baseline/README.md"
FOLDER = "examples/first-wave-baseline/readme.d"

OLD = b"# Title\nintro\nsteps one\nsteps two\nend\n"
NEW = OLD + b"added recently\n"
OLD_GROUPS = [("overview.md", 1, 2), ("steps.md", 3, 5)]
NEW_GROUPS = [("overview.md", 1, 2), ("steps.md", 3, 5), ("tail.md", 6, 6)]


def digest(data):
    return hashlib.sha256(data).hexdigest()


def git(repo, *args):
    result = subprocess.run(
        [
            "git",
            "-c", "core.autocrlf=false",
            "-c", "user.name=Test",
            "-c", "user.email=test@example.invalid",
            "-c", "commit.gpgsign=false",
            *args,
        ],
        cwd=repo,
        check=True,
        capture_output=True,
        encoding="utf-8",
    )
    return result.stdout.strip()


def commit(repo, message):
    git(repo, "add", "--", "examples")
    git(repo, "commit", "-q", "-m", message)
    return git(repo, "rev-parse", "HEAD")


def write_split(repo, content, base_commit, groups):
    """Write a pointer-page split of `content` with leaves given as (name, start, end)."""
    page = repo / PAGE
    folder = repo / FOLDER
    folder.mkdir(parents=True, exist_ok=True)
    lines = content.splitlines(keepends=True)
    leaves = []
    pointers = []
    for name, start, end in groups:
        data = b"".join(lines[start - 1:end])
        (folder / name).write_bytes(data)
        leaves.append({"file": name, "original_lines": [start, end]})
        pointers.append(
            f"- Section {name} -> readme.d/{name} | {len(data)} B | "
            f"{len(data.splitlines())} lines | {digest(data)[:8]} | Section {name}\n"
        )
    page.write_bytes("".join(pointers).encode("utf-8"))
    manifest = {
        "original_path": PAGE,
        "base_commit": base_commit,
        "original_sha256": digest(content),
        "leaves": leaves,
        "root_duplicates": [],
        "references": [],
    }
    (folder / "MANIFEST.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")


class TestMdPointerCheck(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.repo = Path(temp.name)
        git(self.repo, "init", "-q")
        (self.repo / "scripts").mkdir()
        shutil.copyfile(CHECKER, self.repo / "scripts" / "md_pointer_check.py")

        # A: the older README revision. B: a newer revision that adds a line.
        page = self.repo / PAGE
        page.parent.mkdir(parents=True)
        page.write_bytes(OLD)
        self.old_sha = commit(self.repo, "old README")
        page.write_bytes(NEW)
        self.new_sha = commit(self.repo, "add recent README line")
        # origin/main resolves to B. HEAD is one commit on top of B.
        git(self.repo, "update-ref", "refs/remotes/origin/main", self.new_sha)

    def run_checker(self, *args):
        return subprocess.run(
            [sys.executable, str(self.repo / "scripts" / "md_pointer_check.py"), *args],
            cwd=self.repo,
            capture_output=True,
            encoding="utf-8",
        )

    def test_correct_split_passes_against_merge_base(self):
        write_split(self.repo, NEW, self.new_sha, NEW_GROUPS)
        commit(self.repo, "correct split of the newer README")

        result = self.run_checker()

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("PASS", result.stdout)

    def test_manifest_naming_older_revision_fails_as_stale(self):
        # The split reproduces the older revision A, which lacks the line that B added.
        write_split(self.repo, OLD, self.old_sha, OLD_GROUPS)
        commit(self.repo, "split of the older README")

        result = self.run_checker()

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("stale against the baseline", result.stderr)
        self.assertNotIn("PASS", result.stdout)

    def test_no_resolvable_baseline_and_no_base_fails_closed(self):
        write_split(self.repo, NEW, self.new_sha, NEW_GROUPS)
        commit(self.repo, "correct split of the newer README")
        git(self.repo, "update-ref", "-d", "refs/remotes/origin/main")

        result = self.run_checker()

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("origin/main", result.stderr)
        self.assertNotIn("PASS", result.stdout)

    def test_explicit_base_passes_without_origin_main(self):
        write_split(self.repo, NEW, self.new_sha, NEW_GROUPS)
        commit(self.repo, "correct split of the newer README")
        git(self.repo, "update-ref", "-d", "refs/remotes/origin/main")

        result = self.run_checker("--base", self.new_sha)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("PASS", result.stdout)

    def test_explicit_base_selects_older_revision(self):
        write_split(self.repo, OLD, self.old_sha, OLD_GROUPS)
        commit(self.repo, "split of the older README")

        result = self.run_checker("--base", self.old_sha)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("PASS", result.stdout)

    def test_explicit_base_still_rejects_stale_manifest(self):
        write_split(self.repo, OLD, self.old_sha, OLD_GROUPS)
        commit(self.repo, "split of the older README")

        result = self.run_checker("--base", self.new_sha)

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("stale against the baseline", result.stderr)

    def establish_split(self, content, groups):
        """Commit a split of `content` and point origin/main at it, so the split is on the baseline."""
        write_split(self.repo, content, self.new_sha, groups)
        split_sha = commit(self.repo, "establish README split on main")
        git(self.repo, "update-ref", "refs/remotes/origin/main", split_sha)
        return split_sha

    def commit_unrelated(self):
        """Commit a change that touches nothing under examples/."""
        path = self.repo / "docs" / "unrelated.md"
        path.parent.mkdir(exist_ok=True)
        path.write_text("unrelated change\n", encoding="utf-8")
        git(self.repo, "add", "--", "docs")
        git(self.repo, "commit", "-q", "-m", "unrelated docs change")

    def test_established_split_unrelated_change_passes(self):
        # Finding A regression: once the split is on the baseline, the baseline README is
        # the 30-line pointer page. The original's provenance must come from the baseline
        # manifest, so an untouched example still passes on a later PR.
        self.establish_split(NEW, NEW_GROUPS)
        self.commit_unrelated()

        result = self.run_checker()

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("PASS", result.stdout)

    def test_established_split_head_changing_original_sha256_fails(self):
        self.establish_split(NEW, NEW_GROUPS)
        manifest_path = self.repo / FOLDER / "MANIFEST.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["original_sha256"] = digest(OLD)
        manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        commit(self.repo, "rewrite the original digest in the manifest")

        result = self.run_checker()

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("original_sha256 differs from the baseline manifest", result.stderr)
        self.assertNotIn("PASS", result.stdout)

    def test_established_split_manifest_deleted_fails(self):
        self.establish_split(NEW, NEW_GROUPS)
        (self.repo / FOLDER / "MANIFEST.json").unlink()
        commit(self.repo, "delete the manifest and keep the pointer page")

        result = self.run_checker()

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("deleted or renamed", result.stderr)
        self.assertNotIn("PASS", result.stdout)

    def test_established_split_manifest_renamed_fails(self):
        self.establish_split(NEW, NEW_GROUPS)
        folder = self.repo / FOLDER
        (folder / "MANIFEST.json").rename(folder / "MANIFEST.old.json")
        commit(self.repo, "rename the manifest and keep the pointer page")

        result = self.run_checker()

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("deleted or renamed", result.stderr)
        self.assertNotIn("PASS", result.stdout)

    def test_established_split_leaf_edit_fails(self):
        self.establish_split(NEW, NEW_GROUPS)
        (self.repo / FOLDER / "overview.md").write_bytes(b"# Title\nedited\n")
        commit(self.repo, "edit a leaf of the established split")

        result = self.run_checker()

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("rebuilt SHA-256 differs from original", result.stderr)
        self.assertNotIn("PASS", result.stdout)

    def test_no_split_on_baseline_or_head_passes_with_note(self):
        # Plain README on the baseline and no manifest at head: nothing to check.
        self.commit_unrelated()

        result = self.run_checker()

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("nothing to check", result.stdout)


if __name__ == "__main__":
    unittest.main()
