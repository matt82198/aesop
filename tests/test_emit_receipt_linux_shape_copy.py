#!/usr/bin/env python3
"""The linux-shape part must copy a tree that no other matrix part writes into.

INDEX: run_matrix runs every runnable part in one detached throwaway worktree. The python
shards import bench/ modules, which create bench/__pycache__ and new bench/*.pyc entries in
whatever tree they run in. linux-shape tars that same tree under WSL; when a new entry
appears in bench/ mid-read, tar exits 1 ("tar: ./bench: file changed as we read it") and the
leg fails as a copy error with no defect in the code under test.

Test cases:
  - the linux-shape part runs in a worktree that the other parts do not write into (driven
    through run_matrix; each part records its own cwd)
  - the linux-shape copy source still holds tracked content (bench/a.py), so nothing is
    excluded from what the leg tests
  - a copier that tars its tree while a writer part adds entries to bench/ gets a clean tar
    (rc 0 on every pass), not "file changed as we read it"
  - the private copy worktree is removed after the matrix (no leaked worktree)
"""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TOOLS = Path(__file__).parent.parent / "tools"
sys.path.insert(0, str(TOOLS))

import emit_receipt as emit  # noqa: E402

WRITER_SRC = """\
import os, sys, time
# Mimics the python shards importing bench/ modules: new entries appear in bench/ while
# another part is reading the same tree.
bench = os.path.join(os.getcwd(), "bench")
os.makedirs(bench, exist_ok=True)
end = time.time() + 1.5
i = 0
while time.time() < end:
    open(os.path.join(bench, "w%d.cpython-312.pyc" % i), "w").close()
    i += 1
open(sys.argv[1], "w").write(os.getcwd())
"""

RECORD_SRC = """\
import os, sys
open(sys.argv[1], "w").write(os.getcwd())
"""

# The real copy step (linux_shape_check.wsl_copy_snippet, GNU tar under POSIX bash), run
# repeatedly from the cwd for the writer's lifetime. argv: bash, dest dir, result file, tools dir.
COPIER_SRC = """\
import os, subprocess, sys, time
bash, dest, out, tools = sys.argv[1:5]
sys.path.insert(0, tools)
import linux_shape_check as lsc
src = os.getcwd().replace("\\\\", "/")
end = time.time() + 1.5
passes, bad = 0, []
while time.time() < end:
    res = subprocess.run([bash, "-c", lsc.wsl_copy_snippet(src, dest)], capture_output=True)
    passes += 1
    if res.returncode != 0:
        bad.append((res.returncode, res.stderr.decode("utf-8", "replace").strip()))
open(out, "w").write("passes=%d bad=%r" % (passes, bad[:3]))
sys.exit(1 if bad else 0)
"""


def _posix_bash():
    """A POSIX bash for the real copy snippet, or None. The System32 WSL launcher is skipped."""
    name = "bash.exe" if os.name == "nt" else "bash"
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        if not entry or "system32" in entry.lower():
            continue
        cand = Path(entry) / name
        if cand.is_file():
            return str(cand)
    return None


_BASH = _posix_bash()


def _same_path(a, b):
    return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


class TestLinuxShapeCopyIsolation(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.scripts = self.tmp / "scripts"
        self.scripts.mkdir()
        self.writer_py = self.scripts / "writer.py"
        self.record_py = self.scripts / "record.py"
        self.copier_py = self.scripts / "copier.py"
        self.writer_py.write_text(WRITER_SRC, encoding="utf-8")
        self.record_py.write_text(RECORD_SRC, encoding="utf-8")
        self.copier_py.write_text(COPIER_SRC, encoding="utf-8")
        self.repo = self._mk_repo(self.tmp / "repo")

    def tearDown(self):
        self._tmp.cleanup()

    def _git(self, repo, *args):
        return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, encoding="utf-8",
                              errors="replace", check=True).stdout

    def _mk_repo(self, repo):
        repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=str(repo), check=True)
        subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=str(repo), check=True)
        subprocess.run(["git", "config", "user.name", "t"], cwd=str(repo), check=True)
        (repo / "bench").mkdir()
        (repo / "bench" / "a.py").write_text("X = 1\n", encoding="utf-8")
        (repo / "README.md").write_text("fixture\n", encoding="utf-8")
        subprocess.run(["git", "add", "-A"], cwd=str(repo), check=True)
        subprocess.run(["git", "commit", "-q", "-m", "fixture"], cwd=str(repo), check=True)
        return repo

    def _registry(self, copier_script):
        rec_writer = self.tmp / "writer-cwd.txt"
        rec_shape = self.tmp / "shape-cwd.txt"
        self.rec_writer, self.rec_shape = rec_writer, rec_shape
        return {
            "writer": emit.PartSpec(lambda repo: [sys.executable, str(self.writer_py), str(rec_writer)]),
            "linux-shape": emit.PartSpec(
                lambda repo: [sys.executable, str(copier_script if copier_script else self.record_py),
                              str(rec_shape)],
                requires_wsl=True),
        }

    def test_linux_shape_runs_in_a_tree_no_other_part_writes_into(self):
        registry = self._registry(None)
        parts, _ = emit.run_matrix(self.repo, ["writer", "linux-shape"], registry=registry, jobs=2,
                                   wsl_status_fn=lambda: "ok")
        self.assertEqual({p["name"]: p["exit_code"] for p in parts}, {"writer": 0, "linux-shape": 0})
        writer_cwd = self.rec_writer.read_text(encoding="utf-8")
        shape_cwd = self.rec_shape.read_text(encoding="utf-8")
        self.assertFalse(_same_path(writer_cwd, shape_cwd),
                         "linux-shape copies the tree the writer part writes bench/ into: %s" % shape_cwd)

    def test_copy_source_keeps_tracked_content(self):
        probe = self.scripts / "probe.py"
        probe.write_text("import os, sys\n"
                         "open(sys.argv[1], 'w').write(open(os.path.join(os.getcwd(), 'bench', 'a.py')).read())\n",
                         encoding="utf-8")
        registry = {"linux-shape": emit.PartSpec(
            lambda repo: [sys.executable, str(probe), str(self.tmp / "content.txt")], requires_wsl=True)}
        parts, _ = emit.run_matrix(self.repo, ["linux-shape"], registry=registry, jobs=1,
                                   wsl_status_fn=lambda: "ok")
        self.assertEqual(parts[0]["exit_code"], 0)
        self.assertEqual((self.tmp / "content.txt").read_text(encoding="utf-8"), "X = 1\n")

    @unittest.skipIf(_BASH is None, "no POSIX bash on PATH (only the WSL launcher)")
    def test_copy_step_stays_clean_while_writer_adds_bench_entries(self):
        dest = self.tmp / "copy-dest"
        dest.mkdir()
        registry = self._registry(self.copier_py)
        registry["linux-shape"] = emit.PartSpec(
            lambda repo: [sys.executable, str(self.copier_py), _BASH, str(dest.as_posix()),
                          str(self.tmp / "copier-result.txt"), str(TOOLS)],
            requires_wsl=True)
        parts, _ = emit.run_matrix(self.repo, ["writer", "linux-shape"], registry=registry, jobs=2,
                                   wsl_status_fn=lambda: "ok")
        by = {p["name"]: p for p in parts}
        result = (self.tmp / "copier-result.txt").read_text(encoding="utf-8")
        self.assertEqual(by["linux-shape"]["exit_code"], 0,
                         "WSL copy step failed while the writer added bench/ entries: %s" % result)

    def test_private_copy_worktree_is_removed_after_the_matrix(self):
        registry = self._registry(None)
        emit.run_matrix(self.repo, ["writer", "linux-shape"], registry=registry, jobs=2,
                        wsl_status_fn=lambda: "ok")
        listing = self._git(self.repo, "worktree", "list", "--porcelain")
        self.assertEqual(listing.count("worktree "), 1, listing)


if __name__ == "__main__":
    unittest.main()
