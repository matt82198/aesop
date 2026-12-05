#!/usr/bin/env python3
"""Unit tests for tools/record_acr_verdict.py.

Verifies fail-closed recording of whole-PR review_run rows strictly from
aesop-review pr-check verdict JSON files (never from comments or hand-typed
verdict flags), hash-chaining, linked-worktree ledger resolution, and GIT_* env
scrubbing.
"""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

TOOL_PATH = Path(__file__).resolve().parents[1] / "tools" / "record_acr_verdict.py"
PR_SWEEP_PATH = Path(__file__).resolve().parents[1] / "tools" / "pr_sweep.py"

HEAD_A = "a" * 40
HEAD_B = "b" * 40
DIFF_1 = "1" * 64
DIFF_2 = "2" * 64


def _load_tool():
    spec = importlib.util.spec_from_file_location("record_acr_verdict_under_test", TOOL_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _load_pr_sweep():
    spec = importlib.util.spec_from_file_location("pr_sweep_for_verdict_test", PR_SWEEP_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _write_verdict(path, *, verdict="APPROVED", repo="matt82198/aesop",
                   pr_number=1565, head_sha=HEAD_A, diff_sha256=DIFF_1):
    payload = {
        "verdict": verdict,
        "repo_slug": repo,
        "pr_number": pr_number,
        "head_sha": head_sha,
        "diff_sha256": diff_sha256,
    }
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(json.dumps(payload), encoding="utf-8")
    return Path(path)


def _scrubbed_git_env():
    env = dict(os.environ)
    for var in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE"):
        env.pop(var, None)
    env.update({
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    })
    return env


def _init_repo_with_worktree(tmp_root, name="main-repo", wt_name="wt-repo"):
    main_repo = Path(tmp_root) / name
    wt_repo = Path(tmp_root) / wt_name
    main_repo.mkdir()
    env = _scrubbed_git_env()
    subprocess.run(["git", "-C", str(main_repo), "init", "-b", "main"],
                   check=True, capture_output=True, encoding="utf-8", errors="replace",
                   stdin=subprocess.DEVNULL, env=env)
    (main_repo / "README.md").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(main_repo), "add", "README.md"],
                   check=True, capture_output=True, encoding="utf-8", errors="replace",
                   stdin=subprocess.DEVNULL, env=env)
    subprocess.run(["git", "-C", str(main_repo), "-c", "commit.gpgSign=false", "commit", "-m", "init"],
                   check=True, capture_output=True, encoding="utf-8", errors="replace",
                   stdin=subprocess.DEVNULL, env=env)
    subprocess.run(["git", "-C", str(main_repo), "worktree", "add", "-b", "feat/wt", str(wt_repo)],
                   check=True, capture_output=True, encoding="utf-8", errors="replace",
                   stdin=subprocess.DEVNULL, env=env)
    return main_repo.resolve(), wt_repo.resolve()


class TestRecordAcrVerdict(unittest.TestCase):
    def test_single_approved_verdict_writes_row_and_pr_sweep_reads_it(self):
        mod = _load_tool()
        pr_sweep = _load_pr_sweep()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            vf = _write_verdict(tmp_path / "run1" / "verdict.json",
                                verdict="APPROVED", repo="matt82198/aesop",
                                pr_number=1565, head_sha=HEAD_A, diff_sha256=DIFF_1)
            ledger = tmp_path / "ledger.jsonl"
            rc = mod.main(["--verdict-file", str(vf), "--ledger", str(ledger)])
            self.assertEqual(rc, 0)
            rows, err = pr_sweep.load_review_rows(ledger)
            self.assertIsNone(err)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["seq"], 1)
            self.assertEqual(rows[0]["prev_sha256"], "0" * 64)
            self.assertTrue(pr_sweep.head_has_approving_verdict(rows, "matt82198/aesop", 1565, HEAD_A))
            pl = rows[0]["payload"]
            self.assertEqual(pl["diff_sha256"], DIFF_1)
            self.assertEqual(pl["diff_sha256s"], [DIFF_1])
            self.assertEqual(pl["verdict_paths"], [str(vf.resolve())])

    def test_multi_chunk_approved_verdicts_write_one_whole_pr_row(self):
        mod = _load_tool()
        pr_sweep = _load_pr_sweep()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            vf1 = _write_verdict(tmp_path / "c1" / "verdict.json", diff_sha256=DIFF_1)
            vf2 = _write_verdict(tmp_path / "c2" / "verdict.json", diff_sha256=DIFF_2)
            ledger = tmp_path / "ledger.jsonl"
            rc = mod.main([
                "--verdict-file", str(vf1),
                "--verdict-file", str(vf2),
                "--ledger", str(ledger),
            ])
            self.assertEqual(rc, 0)
            rows, err = pr_sweep.load_review_rows(ledger)
            self.assertIsNone(err)
            self.assertEqual(len(rows), 1)
            pl = rows[0]["payload"]
            self.assertEqual(pl["verdict"], "APPROVED")
            self.assertEqual(pl["diff_sha256s"], [DIFF_1, DIFF_2])
            self.assertEqual(pl["verdict_paths"], [str(vf1.resolve()), str(vf2.resolve())])
            self.assertTrue(pr_sweep.head_has_approving_verdict(rows, "matt82198/aesop", 1565, HEAD_A))

    def test_mixed_chunk_verdicts_fail_closed_and_write_nothing(self):
        mod = _load_tool()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            vf1 = _write_verdict(tmp_path / "c1" / "verdict.json", verdict="APPROVED", diff_sha256=DIFF_1)
            vf2 = _write_verdict(tmp_path / "c2" / "verdict.json", verdict="CHANGES_REQUESTED", diff_sha256=DIFF_2)
            ledger = tmp_path / "ledger.jsonl"
            rc = mod.main(["--verdict-file", str(vf1), "--verdict-file", str(vf2), "--ledger", str(ledger)])
            self.assertEqual(rc, 1)
            self.assertFalse(ledger.exists())

    def test_mismatched_metadata_across_chunks_fails_closed(self):
        mod = _load_tool()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cases = [
                ("head_sha", {"head_sha": HEAD_B}),
                ("pr_number", {"pr_number": 9999}),
                ("repo", {"repo": "matt82198/other"}),
            ]
            for label, override in cases:
                with self.subTest(mismatch=label):
                    vf1 = _write_verdict(tmp_path / label / "c1.json", diff_sha256=DIFF_1)
                    vf2 = _write_verdict(tmp_path / label / "c2.json", diff_sha256=DIFF_2, **override)
                    ledger = tmp_path / label / "ledger.jsonl"
                    rc = mod.main(["--verdict-file", str(vf1), "--verdict-file", str(vf2), "--ledger", str(ledger)])
                    self.assertEqual(rc, 1)
                    self.assertFalse(ledger.exists())

    def test_invalid_verdict_inputs_and_duplicate_paths_fail_closed(self):
        mod = _load_tool()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            vf_ok = _write_verdict(tmp_path / "ok.json")
            ledger = tmp_path / "dup.jsonl"
            self.assertEqual(
                mod.main(["--verdict-file", str(vf_ok), "--verdict-file", str(vf_ok), "--ledger", str(ledger)]),
                1,
            )
            self.assertFalse(ledger.exists())

            bad_cases = {
                "missing_diff_sha": {"verdict": "APPROVED", "repo_slug": "a/b", "pr_number": 1, "head_sha": HEAD_A},
                "bad_head_sha": {"verdict": "APPROVED", "repo_slug": "a/b", "pr_number": 1, "head_sha": "xyz", "diff_sha256": DIFF_1},
                "bad_diff_sha": {"verdict": "APPROVED", "repo_slug": "a/b", "pr_number": 1, "head_sha": HEAD_A, "diff_sha256": "xyz"},
                "bool_pr": {"verdict": "APPROVED", "repo_slug": "a/b", "pr_number": True, "head_sha": HEAD_A, "diff_sha256": DIFF_1},
            }
            for name, body in bad_cases.items():
                with self.subTest(case=name):
                    p = tmp_path / f"{name}.json"
                    p.write_text(json.dumps(body), encoding="utf-8")
                    out = tmp_path / f"{name}.jsonl"
                    self.assertEqual(mod.main(["--verdict-file", str(p), "--ledger", str(out)]), 1)
                    self.assertFalse(out.exists())

    def test_refuses_to_append_to_corrupt_ledger(self):
        mod = _load_tool()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            vf = _write_verdict(tmp_path / "ok.json")
            ledger = tmp_path / "corrupt.jsonl"
            ledger.write_text("{not json\n", encoding="utf-8")
            rc = mod.main(["--verdict-file", str(vf), "--ledger", str(ledger)])
            self.assertEqual(rc, 1)
            self.assertEqual(ledger.read_text(encoding="utf-8"), "{not json\n")

    def test_consecutive_appends_hash_chain(self):
        mod = _load_tool()
        pr_sweep = _load_pr_sweep()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            vf1 = _write_verdict(tmp_path / "v1.json", pr_number=101, head_sha=HEAD_A, diff_sha256=DIFF_1)
            vf2 = _write_verdict(tmp_path / "v2.json", pr_number=102, head_sha=HEAD_B, diff_sha256=DIFF_2)
            ledger = tmp_path / "chain.jsonl"
            self.assertEqual(mod.main(["--verdict-file", str(vf1), "--ledger", str(ledger)]), 0)
            self.assertEqual(mod.main(["--verdict-file", str(vf2), "--ledger", str(ledger)]), 0)
            rows, err = pr_sweep.load_review_rows(ledger)
            self.assertIsNone(err)
            self.assertEqual([r["seq"] for r in rows], [1, 2])
            self.assertEqual(rows[1]["prev_sha256"], rows[0]["sha256"])

    def test_linked_worktree_resolution_scrubs_inherited_git_env_vars(self):
        mod = _load_tool()
        with tempfile.TemporaryDirectory() as tmp:
            main_repo, wt_repo = _init_repo_with_worktree(tmp, name="main-repo", wt_name="wt-repo")
            other_repo, _ = _init_repo_with_worktree(tmp, name="other-repo", wt_name="other-wt")
            primary_ledger = main_repo / ".aesop-review" / "ledger.jsonl"
            primary_ledger.parent.mkdir(parents=True, exist_ok=True)
            primary_ledger.write_text("", encoding="utf-8")
            other_ledger = other_repo / ".aesop-review" / "ledger.jsonl"
            other_ledger.parent.mkdir(parents=True, exist_ok=True)
            other_ledger.write_text("", encoding="utf-8")

            hijack = {
                "GIT_DIR": str(other_repo / ".git"),
                "GIT_WORK_TREE": str(other_repo),
                "GIT_COMMON_DIR": str(other_repo / ".git"),
                "GIT_INDEX_FILE": str(other_repo / ".git" / "index"),
            }
            with patch.dict(os.environ, hijack, clear=False):
                os.environ.pop("AESOP_REVIEW_LEDGER", None)
                resolved = mod.resolve_ledger_path(checkout_root=wt_repo)
            self.assertEqual(resolved.resolve(), primary_ledger.resolve())

    def test_cli_subprocess_exits_2_on_missing_verdict_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc = subprocess.run(
                [sys.executable, str(TOOL_PATH), "--verdict-file", str(Path(tmp) / "absent.json")],
                capture_output=True, encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL, timeout=30,
            )
            self.assertNotEqual(proc.returncode, 0)


if __name__ == "__main__":
    unittest.main()
