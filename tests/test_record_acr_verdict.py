#!/usr/bin/env python3
"""Unit tests for tools/record_acr_verdict.py.

Verifies fail-closed recording of whole-PR review_run rows strictly from
aesop-review pr-check verdict JSON files (never from comments or hand-typed
verdict flags), hash-chaining, linked-worktree ledger resolution, and GIT_* env
scrubbing.
"""
import io
import hashlib
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

TOOL_PATH = Path(__file__).resolve().parents[1] / "tools" / "record_acr_verdict.py"
PR_SWEEP_PATH = Path(__file__).resolve().parents[1] / "tools" / "pr_sweep.py"
STORE_PATH = Path(__file__).resolve().parents[1] / "tools" / "event_store" / "store.py"

_MODULE_TMP = None
_FIXTURE_REPO = None
_FIXTURE_STATE_DIR = None
BASE_1 = ""
BASE_A1 = ""
HEAD_A = "a" * 40
HEAD_B = "b" * 40
HEAD_BIG = "c" * 40
HEAD_SPECIAL = "d" * 40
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


def _load_store():
    tools_dir = str(TOOL_PATH.parent)
    if tools_dir not in sys.path:
        sys.path.insert(0, tools_dir)
    import event_store.store as store_mod
    return store_mod


def _normalize_patch_text(text):
    return re.sub(r"(?<!\r)\r\n", "\n", text)


def _git_diff_text(repo, diff_range, paths=()):
    cmd = ["git", "--literal-pathspecs", "-C", str(repo), "diff", "--ignore-submodules=none", "--binary", diff_range]
    if paths:
        cmd.append("--")
        cmd.extend(paths)
    proc = subprocess.run(cmd, check=True, capture_output=True, stdin=subprocess.DEVNULL,
                          env=_scrubbed_git_env(), timeout=15)
    return _normalize_patch_text(proc.stdout.decode("utf-8", errors="replace"))


def _patch_sha256(text):
    norm = _normalize_patch_text(text)
    return hashlib.sha256(norm.encode("utf-8", errors="replace")).hexdigest()


def _git_diff_sha256(repo, diff_range, paths=()):
    return _patch_sha256(_git_diff_text(repo, diff_range, paths=paths))


def _split_added_file_diff(whole_patch, slice_sizes):
    """Split a single-hunk added-file unified diff into hunk slices with exact @@ headers."""
    lines = whole_patch[:-1].split("\n")
    hunk_idx = next(i for i, ln in enumerate(lines) if ln.startswith("@@ "))
    header = lines[:hunk_idx]
    body = lines[hunk_idx + 1:]
    if sum(slice_sizes) != len(body):
        raise AssertionError("slice_sizes %r != %d" % (slice_sizes, len(body)))
    out = []
    pos = 0
    for count in slice_sizes:
        start_1 = pos + 1
        hunk_hdr = "@@ -0,0 +%d,%d @@" % (start_1, count)
        chunk_lines = header + [hunk_hdr] + body[pos:pos + count]
        out.append("\n".join(chunk_lines) + "\n")
        pos += count
    return out


def _ensure_fixture_repo():
    global _MODULE_TMP, _FIXTURE_REPO, _FIXTURE_STATE_DIR, BASE_1, BASE_A1, HEAD_A, HEAD_B, HEAD_BIG, HEAD_SPECIAL, DIFF_1, DIFF_2
    if _FIXTURE_REPO is not None:
        return
    _MODULE_TMP = tempfile.TemporaryDirectory()
    root = Path(_MODULE_TMP.name)
    repo = root / "verdict-repo"
    state_dir = root / "acr-state"
    repo.mkdir()
    state_dir.mkdir()
    env = _scrubbed_git_env()

    def _git(*args):
        proc = subprocess.run(
            ["git", "-C", str(repo), "-c", "commit.gpgSign=false", *args],
            check=True, capture_output=True, encoding="utf-8", errors="replace",
            stdin=subprocess.DEVNULL, env=env, timeout=15,
        )
        return (proc.stdout or "").strip()

    _git("init", "-b", "main")
    (repo / "file1.txt").write_text("base1\n", encoding="utf-8", newline="\n")
    (repo / "file2.txt").write_text("base2\n", encoding="utf-8", newline="\n")
    _git("add", "file1.txt", "file2.txt")
    _git("commit", "-m", "base1")
    BASE_1 = _git("rev-parse", "HEAD")

    _git("checkout", "-b", "feat/a")
    (repo / "file2.txt").write_text("changed2\n", encoding="utf-8", newline="\n")
    _git("add", "file2.txt")
    _git("commit", "-m", "base-a1")
    BASE_A1 = _git("rev-parse", "HEAD")

    (repo / "file1.txt").write_text("changed1\n", encoding="utf-8", newline="\n")
    _git("add", "file1.txt")
    _git("commit", "-m", "head-a")
    HEAD_A = _git("rev-parse", "HEAD")

    _git("checkout", "-b", "feat/b", BASE_1)
    (repo / "file2.txt").write_text("changed2\n", encoding="utf-8", newline="\n")
    _git("add", "file2.txt")
    _git("commit", "-m", "head-b")
    HEAD_B = _git("rev-parse", "HEAD")

    _git("checkout", "-b", "feat/big", BASE_1)
    big_lines = "".join("row_%02d = %d\n" % (i, i * 10) for i in range(1, 31))
    (repo / "big.py").write_text(big_lines, encoding="utf-8", newline="\n")
    _git("add", "big.py")
    _git("commit", "-m", "head-big")
    HEAD_BIG = _git("rev-parse", "HEAD")

    _git("checkout", "-b", "feat/special", BASE_1)
    (repo / "report[1].py").write_text("bracket = 1\n", encoding="utf-8", newline="\n")
    (repo / "report1.py").write_text("plain = 1\n", encoding="utf-8", newline="\n")
    (repo / " leading.py").write_text("spaced = 1\n", encoding="utf-8", newline="\n")
    (repo / "leading.py").write_text("unspaced = 1\n", encoding="utf-8", newline="\n")
    subprocess.run(
        ["git", "--literal-pathspecs", "-C", str(repo), "add", "--",
         "report[1].py", "report1.py", " leading.py", "leading.py"],
        check=True, capture_output=True, encoding="utf-8", errors="replace",
        stdin=subprocess.DEVNULL, env=env, timeout=15,
    )
    _git("commit", "-m", "head-special")
    HEAD_SPECIAL = _git("rev-parse", "HEAD")

    _git("checkout", "-b", "feat/space-pair", BASE_1)
    (repo / " leading.py").write_text("spaced = 1\n", encoding="utf-8", newline="\n")
    (repo / "leading.py").write_text("unspaced = 1\n", encoding="utf-8", newline="\n")
    subprocess.run(
        ["git", "--literal-pathspecs", "-C", str(repo), "add", "--", " leading.py", "leading.py"],
        check=True, capture_output=True, encoding="utf-8", errors="replace",
        stdin=subprocess.DEVNULL, env=env, timeout=15,
    )
    _git("commit", "-m", "head-space-pair")

    DIFF_1 = _git_diff_sha256(repo, f"{BASE_A1}...{HEAD_A}")
    DIFF_2 = _git_diff_sha256(repo, f"{BASE_1}...{HEAD_B}")
    _FIXTURE_REPO = repo
    _FIXTURE_STATE_DIR = state_dir


def setUpModule():
    _ensure_fixture_repo()


def tearDownModule():
    global _MODULE_TMP, _FIXTURE_REPO, _FIXTURE_STATE_DIR
    if _MODULE_TMP is not None:
        _MODULE_TMP.cleanup()
        _MODULE_TMP = None
        _FIXTURE_REPO = None
        _FIXTURE_STATE_DIR = None


def _write_verdict(path, *, verdict="APPROVED", repo="matt82198/aesop",
                   pr_number=1565, head_sha=None, diff_sha256=None,
                   base_sha=None, declared_intent=None, diff_files=None,
                   attest=True, state_dir=None, run_id=None,
                   seat_kind="cli", raw_bytes=b'{"findings":[]}\n',
                   review_evidence=None):
    _ensure_fixture_repo()
    if head_sha is None:
        head_sha = HEAD_A
    if diff_sha256 is None:
        diff_sha256 = DIFF_1
    p = Path(path)
    tag = p.stem if p.stem in ("c1", "c2") else p.parent.name
    if base_sha is None:
        if tag in ("c1", "c2"):
            base_sha = BASE_1
        elif head_sha == HEAD_B:
            base_sha = BASE_1
        else:
            base_sha = BASE_A1
    if diff_files is None:
        if tag == "c1":
            diff_files = ["file1.txt"]
        elif tag == "c2" or head_sha == HEAD_B:
            diff_files = ["file2.txt"]
        else:
            diff_files = ["file1.txt"]
    if declared_intent is None:
        if tag == "c1":
            declared_intent = "chunk 01 of 02: file1.txt"
        elif tag == "c2":
            declared_intent = "chunk 02 of 02: file2.txt"
        else:
            declared_intent = "whole-PR review"

    target_state = Path(state_dir) if state_dir is not None else _FIXTURE_STATE_DIR
    rid = run_id if run_id is not None else uuid.uuid4().hex
    run_dir = target_state / "runs" / rid
    run_dir.mkdir(parents=True, exist_ok=True)
    seat_raw = run_dir / "seat-1.raw"
    seat_raw.write_bytes(raw_bytes)
    if review_evidence is None:
        review_evidence = [
            {
                "seat_id": "review-codex",
                "kind": seat_kind,
                "model_id": "gpt-6.2-astra",
                "provider": "openai",
                "status": "completed",
                "exit_status": 0,
                "output_bytes": len(raw_bytes),
                "output_sha256": hashlib.sha256(raw_bytes).hexdigest(),
                "raw_output_path": str(seat_raw),
                "findings_count": 0,
            }
        ]

    payload = {
        "verdict": verdict,
        "decided_by": "model-findings",
        "repo_slug": repo,
        "pr_number": pr_number,
        "base_sha": base_sha,
        "head_sha": head_sha,
        "diff_sha256": diff_sha256,
        "layer1_result": {"passed": True, "findings": []},
        "primitives_result": {"passed": True, "findings": []},
        "intent_brief": {"declared_intent": declared_intent},
        "always_review": {
            "chunk_count": 1,
            "chunk_files": [list(diff_files)],
            "chunks": [{"index": 0, "files": list(diff_files), "diff_sha256": diff_sha256}],
            "diff_files": list(diff_files),
            "skipped_for_size": [],
            "seat_error": None,
        },
        "review_evidence": review_evidence,
        "review_run_id": rid,
        "verdict_path": str(run_dir / "verdict.json"),
    }
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    if attest:
        anchors = target_state / "verdict-attestations"
        anchors.mkdir(parents=True, exist_ok=True)
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
        digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        (anchors / rid).write_text(digest, encoding="ascii")
    return p


def _scrubbed_git_env():
    env = dict(os.environ)
    for var in (
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_COMMON_DIR",
        "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_PREFIX",
    ):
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
    def setUp(self):
        _ensure_fixture_repo()
        env_patch = patch.dict(
            os.environ,
            {
                "AESOP_REVIEW_STATE_DIR": str(_FIXTURE_STATE_DIR),
                "AESOP_REVIEW_REPO_ROOT": str(_FIXTURE_REPO),
            },
            clear=False,
        )
        env_patch.start()
        self.addCleanup(env_patch.stop)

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
                "GIT_OBJECT_DIRECTORY": str(other_repo / ".git" / "objects"),
                "GIT_ALTERNATE_OBJECT_DIRECTORIES": str(other_repo / ".git" / "objects"),
                "GIT_PREFIX": "subdir/",
            }
            with patch.dict(os.environ, hijack, clear=False):
                os.environ.pop("AESOP_REVIEW_LEDGER", None)
                resolved = mod.resolve_ledger_path(checkout_root=wt_repo)
            self.assertEqual(resolved.resolve(), primary_ledger.resolve())

    def test_cli_subprocess_exits_1_on_missing_verdict_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            isolated_ledger = tmp_path / "isolated-ledger.jsonl"
            env = _scrubbed_git_env()
            env["AESOP_REVIEW_LEDGER"] = str(isolated_ledger)
            proc = subprocess.run(
                [sys.executable, str(TOOL_PATH), "--verdict-file", str(tmp_path / "absent.json")],
                capture_output=True, encoding="utf-8", errors="replace",
                stdin=subprocess.DEVNULL, env=env, timeout=30,
            )
            self.assertEqual(proc.returncode, 1, proc.stderr)
            self.assertIn("ERROR:", proc.stderr)
            self.assertFalse(isolated_ledger.exists())

    def test_p0_unattested_or_mismatched_diff_verdict_fails_closed(self):
        mod = _load_tool()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            with self.subTest(case="unattested"):
                unattested = _write_verdict(tmp_path / "unattested.json", attest=False)
                ledger1 = tmp_path / "l1.jsonl"
                rc_unattested = mod.main(["--verdict-file", str(unattested), "--ledger", str(ledger1)])
                self.assertEqual(rc_unattested, 1)
                self.assertFalse(ledger1.exists())

            with self.subTest(case="wrong_diff_sha256"):
                wrong_diff = _write_verdict(
                    tmp_path / "wrong_diff.json",
                    head_sha=HEAD_A,
                    base_sha=BASE_A1,
                    diff_sha256="f" * 64,
                    diff_files=["file1.txt"],
                )
                ledger2 = tmp_path / "l2.jsonl"
                rc_wrong_diff = mod.main(["--verdict-file", str(wrong_diff), "--ledger", str(ledger2)])
                self.assertEqual(rc_wrong_diff, 1)
                self.assertFalse(ledger2.exists())

    def test_p0_incomplete_or_duplicate_chunk_set_fails_closed(self):
        mod = _load_tool()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            only_c1 = _write_verdict(
                tmp_path / "c1" / "verdict.json",
                head_sha=HEAD_A,
                base_sha=BASE_1,
                diff_sha256=DIFF_1,
                declared_intent="chunk 01 of 02: file1.txt",
                diff_files=["file1.txt"],
            )
            ledger = tmp_path / "partial.jsonl"
            rc = mod.main(["--verdict-file", str(only_c1), "--ledger", str(ledger)])
            self.assertEqual(rc, 1)
            self.assertFalse(ledger.exists())

            dup_c1_other = _write_verdict(
                tmp_path / "dup" / "verdict.json",
                head_sha=HEAD_A,
                base_sha=BASE_1,
                diff_sha256=DIFF_1,
                declared_intent="chunk 01 of 02: file1.txt",
                diff_files=["file1.txt"],
            )
            ledger_dup = tmp_path / "dup_idx.jsonl"
            rc_dup = mod.main([
                "--verdict-file", str(only_c1),
                "--verdict-file", str(dup_c1_other),
                "--ledger", str(ledger_dup),
            ])
            self.assertEqual(rc_dup, 1)
            self.assertFalse(ledger_dup.exists())

    def test_p0_broken_genesis_or_interior_hash_chain_fails_closed(self):
        mod = _load_tool()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            vf1 = _write_verdict(tmp_path / "v1.json", pr_number=101, head_sha=HEAD_A, diff_sha256=DIFF_1)
            vf2 = _write_verdict(tmp_path / "v2.json", pr_number=102, head_sha=HEAD_B, diff_sha256=DIFF_2)
            vf3 = _write_verdict(tmp_path / "v3.json", pr_number=103, head_sha=HEAD_A, diff_sha256=DIFF_1)
            ledger = tmp_path / "chain.jsonl"
            self.assertEqual(mod.main(["--verdict-file", str(vf1), "--ledger", str(ledger)]), 0)
            self.assertEqual(mod.main(["--verdict-file", str(vf2), "--ledger", str(ledger)]), 0)

            lines = ledger.read_text(encoding="utf-8").splitlines()
            row1 = json.loads(lines[0])
            row1["payload"]["pr_number"] = 999999
            tampered = "\n".join([json.dumps(row1), lines[1]]) + "\n"
            ledger.write_text(tampered, encoding="utf-8", newline="\n")

            rc = mod.main(["--verdict-file", str(vf3), "--ledger", str(ledger)])
            self.assertEqual(rc, 1)
            self.assertEqual(ledger.read_text(encoding="utf-8"), tampered)

    def test_p0_holds_append_lock_across_tail_read_and_write(self):
        mod = _load_tool()
        store_mod = _load_store()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            vf = _write_verdict(tmp_path / "v.json", pr_number=201, head_sha=HEAD_A, diff_sha256=DIFF_1)
            ledger = tmp_path / "locked.jsonl"
            lock_path = tmp_path / ".append.lock"
            fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR)
            try:
                self.assertTrue(store_mod._try_lock(fd))
                try:
                    with patch.object(store_mod, "LOCK_TIMEOUT_SECONDS", 0.05):
                        rc = mod.main(["--verdict-file", str(vf), "--ledger", str(ledger)])
                    self.assertEqual(rc, 1)
                    self.assertFalse(ledger.exists())
                finally:
                    store_mod._unlock(fd)
            finally:
                os.close(fd)

    def test_p1_linked_worktree_resolves_primary_ledger_even_when_local_copy_exists(self):
        mod = _load_tool()
        with tempfile.TemporaryDirectory() as tmp:
            main_repo, wt_repo = _init_repo_with_worktree(tmp, name="main-repo", wt_name="wt-repo")
            primary_ledger = main_repo / ".aesop-review" / "ledger.jsonl"
            primary_ledger.parent.mkdir(parents=True, exist_ok=True)
            primary_ledger.write_text("", encoding="utf-8")
            wt_ledger = wt_repo / ".aesop-review" / "ledger.jsonl"
            wt_ledger.parent.mkdir(parents=True, exist_ok=True)
            wt_ledger.write_text("", encoding="utf-8")

            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("AESOP_REVIEW_LEDGER", None)
                resolved = mod.resolve_ledger_path(checkout_root=wt_repo)
            self.assertEqual(resolved.resolve(), primary_ledger.resolve())

    def test_p1_git_failure_or_timeout_resolving_ledger_fails_closed(self):
        mod = _load_tool()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            vf = _write_verdict(tmp_path / "v.json", pr_number=301, head_sha=HEAD_A, diff_sha256=DIFF_1)
            clone_dir = tmp_path / "clone-wt"
            subprocess.run(
                ["git", "clone", "--quiet", str(_FIXTURE_REPO), str(clone_dir)],
                check=True, capture_output=True, encoding="utf-8", errors="replace",
                stdin=subprocess.DEVNULL, env=_scrubbed_git_env(), timeout=15,
            )
            real_run = subprocess.run

            def _timeout_common_dir(cmd, *args, **kwargs):
                if isinstance(cmd, list) and "--git-common-dir" in cmd:
                    raise subprocess.TimeoutExpired(cmd=cmd, timeout=10)
                return real_run(cmd, *args, **kwargs)

            err_buf = io.StringIO()
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("AESOP_REVIEW_LEDGER", None)
                with patch.object(subprocess, "run", side_effect=_timeout_common_dir):
                    with patch.object(sys, "stderr", err_buf):
                        rc = mod.main(["--verdict-file", str(vf), "--repo-root", str(clone_dir)])
            self.assertEqual(rc, 1)
            err_lines = [ln for ln in err_buf.getvalue().splitlines() if ln.strip()]
            self.assertEqual(len(err_lines), 1)
            self.assertFalse((clone_dir / ".aesop-review" / "ledger.jsonl").exists())

    def test_p1_unterminated_last_ledger_line_fails_closed(self):
        mod = _load_tool()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            vf1 = _write_verdict(tmp_path / "v1.json", pr_number=401, head_sha=HEAD_A, diff_sha256=DIFF_1)
            vf2 = _write_verdict(tmp_path / "v2.json", pr_number=402, head_sha=HEAD_B, diff_sha256=DIFF_2)
            ledger = tmp_path / "unterminated.jsonl"
            self.assertEqual(mod.main(["--verdict-file", str(vf1), "--ledger", str(ledger)]), 0)

            unterminated = ledger.read_text(encoding="utf-8").rstrip("\r\n")
            ledger.write_bytes(unterminated.encode("utf-8"))

            rc = mod.main(["--verdict-file", str(vf2), "--ledger", str(ledger)])
            self.assertEqual(rc, 1)
            self.assertEqual(ledger.read_text(encoding="utf-8"), unterminated)

    def _build_three_slice_big_fixture(self, tmp_path):
        whole = _git_diff_text(_FIXTURE_REPO, f"{BASE_1}...{HEAD_BIG}", paths=("big.py",))
        slices = _split_added_file_diff(whole, [10, 10, 10])
        diff_paths = []
        verdict_paths = []
        for idx, patch_text in enumerate(slices, 1):
            dp = tmp_path / f"chunk-0{idx}.diff"
            dp.write_text(patch_text, encoding="utf-8", newline="\n")
            sha = _patch_sha256(patch_text)
            vp = _write_verdict(
                tmp_path / f"chunk-0{idx}-verdict.json",
                pr_number=1569,
                base_sha=BASE_1,
                head_sha=HEAD_BIG,
                diff_sha256=sha,
                declared_intent=f"chunk 0{idx} of 03: big.py",
                diff_files=["big.py"],
            )
            diff_paths.append(dp)
            verdict_paths.append(vp)
        return whole, slices, diff_paths, verdict_paths

    def test_p0_hunk_split_three_slice_set_records_whole_pr_row(self):
        mod = _load_tool()
        pr_sweep = _load_pr_sweep()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            _, slices, diff_paths, verdict_paths = self._build_three_slice_big_fixture(tmp_path)
            ledger = tmp_path / "ledger.jsonl"
            rc = mod.main([
                "--verdict-file", str(verdict_paths[0]),
                "--verdict-file", str(verdict_paths[1]),
                "--verdict-file", str(verdict_paths[2]),
                "--chunk-diff", str(diff_paths[0]),
                "--chunk-diff", str(diff_paths[1]),
                "--chunk-diff", str(diff_paths[2]),
                "--ledger", str(ledger),
            ])
            self.assertEqual(rc, 0)
            rows, err = pr_sweep.load_review_rows(ledger)
            self.assertIsNone(err)
            self.assertEqual(len(rows), 1)
            self.assertTrue(pr_sweep.head_has_approving_verdict(rows, "matt82198/aesop", 1569, HEAD_BIG))
            pl = rows[0]["payload"]
            self.assertEqual(pl["diff_sha256s"], [_patch_sha256(s) for s in slices])

    def test_p0_hunk_split_missing_slice_fails_closed(self):
        mod = _load_tool()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            _, slices, diff_paths, _ = self._build_three_slice_big_fixture(tmp_path)
            vf1 = _write_verdict(
                tmp_path / "m1-verdict.json",
                pr_number=1569,
                base_sha=BASE_1,
                head_sha=HEAD_BIG,
                diff_sha256=_patch_sha256(slices[0]),
                declared_intent="chunk 01 of 02: big.py",
                diff_files=["big.py"],
            )
            vf3 = _write_verdict(
                tmp_path / "m2-verdict.json",
                pr_number=1569,
                base_sha=BASE_1,
                head_sha=HEAD_BIG,
                diff_sha256=_patch_sha256(slices[2]),
                declared_intent="chunk 02 of 02: big.py",
                diff_files=["big.py"],
            )
            ledger = tmp_path / "missing-slice.jsonl"
            rc = mod.main([
                "--verdict-file", str(vf1),
                "--verdict-file", str(vf3),
                "--chunk-diff", str(diff_paths[0]),
                "--chunk-diff", str(diff_paths[2]),
                "--ledger", str(ledger),
            ])
            self.assertEqual(rc, 1)
            self.assertFalse(ledger.exists())

    def test_p0_hunk_split_repeated_slice_fails_closed(self):
        mod = _load_tool()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            whole, slices, diff_paths, _ = self._build_three_slice_big_fixture(tmp_path)
            with self.subTest(case="duplicate_slice_digest"):
                vf1 = _write_verdict(
                    tmp_path / "r1.json", pr_number=1569, base_sha=BASE_1, head_sha=HEAD_BIG,
                    diff_sha256=_patch_sha256(slices[0]), declared_intent="chunk 01 of 03: big.py",
                    diff_files=["big.py"],
                )
                vf2_dup = _write_verdict(
                    tmp_path / "r2.json", pr_number=1569, base_sha=BASE_1, head_sha=HEAD_BIG,
                    diff_sha256=_patch_sha256(slices[0]), declared_intent="chunk 02 of 03: big.py",
                    diff_files=["big.py"],
                )
                vf3 = _write_verdict(
                    tmp_path / "r3.json", pr_number=1569, base_sha=BASE_1, head_sha=HEAD_BIG,
                    diff_sha256=_patch_sha256(slices[2]), declared_intent="chunk 03 of 03: big.py",
                    diff_files=["big.py"],
                )
                ledger1 = tmp_path / "rep1.jsonl"
                rc1 = mod.main([
                    "--verdict-file", str(vf1), "--verdict-file", str(vf2_dup), "--verdict-file", str(vf3),
                    "--chunk-diff", str(diff_paths[0]), "--chunk-diff", str(diff_paths[2]),
                    "--ledger", str(ledger1),
                ])
                self.assertEqual(rc1, 1)
                self.assertFalse(ledger1.exists())

            with self.subTest(case="overlapping_slice_lines"):
                lines = whole[:-1].split("\n")
                hunk_idx = next(i for i, ln in enumerate(lines) if ln.startswith("@@ "))
                header = lines[:hunk_idx]
                body = lines[hunk_idx + 1:]
                overlap_s2 = "\n".join(header + ["@@ -0,0 +6,15 @@"] + body[5:20]) + "\n"
                dp_overlap = tmp_path / "overlap-02.diff"
                dp_overlap.write_text(overlap_s2, encoding="utf-8", newline="\n")
                ov1 = _write_verdict(
                    tmp_path / "ov1.json", pr_number=1569, base_sha=BASE_1, head_sha=HEAD_BIG,
                    diff_sha256=_patch_sha256(slices[0]), declared_intent="chunk 01 of 03: big.py",
                    diff_files=["big.py"],
                )
                ov2 = _write_verdict(
                    tmp_path / "ov2.json", pr_number=1569, base_sha=BASE_1, head_sha=HEAD_BIG,
                    diff_sha256=_patch_sha256(overlap_s2), declared_intent="chunk 02 of 03: big.py",
                    diff_files=["big.py"],
                )
                ov3 = _write_verdict(
                    tmp_path / "ov3.json", pr_number=1569, base_sha=BASE_1, head_sha=HEAD_BIG,
                    diff_sha256=_patch_sha256(slices[2]), declared_intent="chunk 03 of 03: big.py",
                    diff_files=["big.py"],
                )
                ledger2 = tmp_path / "rep2.jsonl"
                rc2 = mod.main([
                    "--verdict-file", str(ov1), "--verdict-file", str(ov2), "--verdict-file", str(ov3),
                    "--chunk-diff", str(diff_paths[0]), "--chunk-diff", str(dp_overlap), "--chunk-diff", str(diff_paths[2]),
                    "--ledger", str(ledger2),
                ])
                self.assertEqual(rc2, 1)
                self.assertFalse(ledger2.exists())

    def test_p0_hunk_split_tampered_slice_fails_closed(self):
        mod = _load_tool()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            _, slices, diff_paths, verdict_paths = self._build_three_slice_big_fixture(tmp_path)
            tampered_text = slices[1].replace("row_15 = 150", "row_15 = 999999")
            tampered_diff = tmp_path / "tampered-02.diff"
            tampered_diff.write_text(tampered_text, encoding="utf-8", newline="\n")

            with self.subTest(case="unattested_diff_tamper"):
                ledger1 = tmp_path / "tamper1.jsonl"
                rc1 = mod.main([
                    "--verdict-file", str(verdict_paths[0]),
                    "--verdict-file", str(verdict_paths[1]),
                    "--verdict-file", str(verdict_paths[2]),
                    "--chunk-diff", str(diff_paths[0]),
                    "--chunk-diff", str(tampered_diff),
                    "--chunk-diff", str(diff_paths[2]),
                    "--ledger", str(ledger1),
                ])
                self.assertEqual(rc1, 1)
                self.assertFalse(ledger1.exists())

            with self.subTest(case="attested_tampered_slice_vs_git"):
                tv2 = _write_verdict(
                    tmp_path / "tv2-verdict.json",
                    pr_number=1569,
                    base_sha=BASE_1,
                    head_sha=HEAD_BIG,
                    diff_sha256=_patch_sha256(tampered_text),
                    declared_intent="chunk 02 of 03: big.py",
                    diff_files=["big.py"],
                )
                ledger2 = tmp_path / "tamper2.jsonl"
                rc2 = mod.main([
                    "--verdict-file", str(verdict_paths[0]),
                    "--verdict-file", str(tv2),
                    "--verdict-file", str(verdict_paths[2]),
                    "--chunk-diff", str(diff_paths[0]),
                    "--chunk-diff", str(tampered_diff),
                    "--chunk-diff", str(diff_paths[2]),
                    "--ledger", str(ledger2),
                ])
                self.assertEqual(rc2, 1)
                self.assertFalse(ledger2.exists())

    def test_p0_heuristic_only_verdict_without_model_seat_fails_closed(self):
        mod = _load_tool()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            heur_raw = tmp_path / "seat-0.raw"
            heur_bytes = b"[]"
            heur_raw.write_bytes(heur_bytes)
            vf = _write_verdict(
                tmp_path / "heur-only.json",
                review_evidence=[
                    {
                        "seat_id": "heuristic-v1",
                        "kind": "heuristic",
                        "model_id": None,
                        "provider": None,
                        "status": "completed",
                        "exit_status": None,
                        "output_bytes": len(heur_bytes),
                        "output_sha256": hashlib.sha256(heur_bytes).hexdigest(),
                        "raw_output_path": str(heur_raw),
                        "findings_count": 0,
                    },
                    {
                        "seat_id": "review-codex",
                        "kind": "cli",
                        "model_id": "gpt-6.2-astra",
                        "provider": "openai",
                        "status": "not-consulted",
                        "exit_status": None,
                        "output_bytes": None,
                        "output_sha256": None,
                        "raw_output_path": None,
                        "findings_count": 0,
                    },
                ],
            )
            ledger = tmp_path / "heur.jsonl"
            rc = mod.main(["--verdict-file", str(vf), "--ledger", str(ledger)])
            self.assertEqual(rc, 1)
            self.assertFalse(ledger.exists())

    def test_p0_zero_byte_seat_capture_fails_closed(self):
        mod = _load_tool()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            vf = _write_verdict(tmp_path / "empty-cap.json", raw_bytes=b"")
            ledger = tmp_path / "empty-cap.jsonl"
            rc = mod.main(["--verdict-file", str(vf), "--ledger", str(ledger)])
            self.assertEqual(rc, 1)
            self.assertFalse(ledger.exists())

    def test_p1_literal_pathspec_and_unstripped_nul_filenames(self):
        mod = _load_tool()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            special_files = ["report[1].py", "report1.py", " leading.py", "leading.py"]
            diff_range = f"{BASE_1}...{HEAD_SPECIAL}"
            space_head = subprocess.run(
                ["git", "-C", str(_FIXTURE_REPO), "rev-parse", "feat/space-pair"],
                check=True, capture_output=True, encoding="utf-8", errors="replace",
                stdin=subprocess.DEVNULL, env=_scrubbed_git_env(), timeout=15,
            ).stdout.strip()
            space_range = f"{BASE_1}...{space_head}"

            with self.subTest(case="leading_space_omission_rejected"):
                omit_vp = _write_verdict(
                    tmp_path / "omit-space.json",
                    pr_number=1570,
                    base_sha=BASE_1,
                    head_sha=space_head,
                    diff_sha256=_git_diff_sha256(_FIXTURE_REPO, space_range),
                    declared_intent="whole-PR review",
                    diff_files=["leading.py"],
                )
                omit_ledger = tmp_path / "omit.jsonl"
                rc_omit = mod.main([
                    "--verdict-file", str(omit_vp),
                    "--ledger", str(omit_ledger),
                ])
                self.assertEqual(rc_omit, 1)
                self.assertFalse(omit_ledger.exists())

            with self.subTest(case="bracket_and_leading_space_complete_set_accepted"):
                full_verdicts = []
                for idx, fname in enumerate(special_files, 1):
                    vp = _write_verdict(
                        tmp_path / f"full-{idx}.json",
                        pr_number=1570,
                        base_sha=BASE_1,
                        head_sha=HEAD_SPECIAL,
                        diff_sha256=_git_diff_sha256(_FIXTURE_REPO, diff_range, paths=(fname,)),
                        declared_intent=f"chunk 0{idx} of 04: {fname}",
                        diff_files=[fname],
                    )
                    full_verdicts.append(vp)
                full_ledger = tmp_path / "full.jsonl"
                rc_full = mod.main([
                    *[arg for vp in full_verdicts for arg in ("--verdict-file", str(vp))],
                    "--ledger", str(full_ledger),
                ])
                self.assertEqual(rc_full, 0)
                self.assertTrue(full_ledger.exists())

    def test_p1_fixture_scrubbed_git_env_drops_object_dirs_and_prefix(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            hijack_objs = tmp_path / "hijack-objects"
            hijack_alt = tmp_path / "hijack-alt-objects"
            hijack_objs.mkdir()
            hijack_alt.mkdir()
            injected = {
                "GIT_OBJECT_DIRECTORY": str(hijack_objs),
                "GIT_ALTERNATE_OBJECT_DIRECTORIES": str(hijack_alt),
                "GIT_PREFIX": "nested/prefix/",
            }
            with patch.dict(os.environ, injected, clear=False):
                scrubbed = _scrubbed_git_env()
                for key in injected:
                    self.assertNotIn(key, scrubbed)
                _init_repo_with_worktree(tmp_path, name="iso-main", wt_name="iso-wt")
            self.assertEqual(list(hijack_objs.iterdir()), [])
            self.assertEqual(list(hijack_alt.iterdir()), [])

    def _seed_legacy_approvals(self, mod, folder, count=1):
        ledger = folder / "legacy.jsonl"
        prev = "0" * 64
        rows = []
        for seq in range(1, count + 1):
            vf = _write_verdict(folder / str(seq) / "verdict.json", pr_number=seq)
            payload = {
                "verdict": "APPROVED", "stage": "pr_review", "repo_slug": "matt82198/aesop",
                "pr_number": seq, "base_sha": BASE_A1, "head_sha": HEAD_A,
                "diff_sha256": DIFF_1, "verdict_paths": [str(vf)],
            }
            row = {
                "seq": seq, "timestamp": "2026-12-12T00:00:00Z", "kind": "review_run",
                "actor": "aesop-review", "payload": payload, "prev_sha256": prev,
            }
            prev = row["sha256"] = mod._compute_ledger_row_sha256(**row)
            rows.append(json.dumps(row) + "\n")
        ledger.write_text("".join(rows), encoding="utf-8")
        return ledger, vf

    def test_both_writers_refuse_reserved_or_blank_actor_without_appending(self):
        mod = _load_tool()
        with tempfile.TemporaryDirectory() as tmp:
            ledger, vf = self._seed_legacy_approvals(mod, Path(tmp))
            original = ledger.read_bytes()
            for args in (["--verdict-file", str(vf)], ["--migrate-legacy"]):
                for actor in (" Reconcile-PR ", "\ufeffReconcile-PR", "\x85", "\ufeff\x85\ufeff"):
                    with self.subTest(mode=args[0], actor=actor):
                        ledger.write_bytes(original)
                        with patch("sys.stderr", new_callable=io.StringIO) as err:
                            rc = mod.main([*args, "--actor", actor, "--ledger", str(ledger)])
                        self.assertEqual(rc, 1)
                        self.assertIn("actor", err.getvalue())
                        self.assertEqual(ledger.read_bytes(), original)
            migrated, skipped = mod.migrate_legacy_verdict_rows(ledger, actor=" reviewer ")
            self.assertEqual(skipped, [])
            self.assertEqual(migrated[0]["actor"], "reviewer")
            self.assertEqual(mod._read_verified_ledger_rows(ledger)[2][-1], migrated[0])

    def test_recorder_rejects_approval_with_unrepresentable_sweep_key(self):
        mod = _load_tool()
        with tempfile.TemporaryDirectory() as tmp:
            vf = _write_verdict(Path(tmp) / "run" / "verdict.json", pr_number=2**53)
            ledger = Path(tmp) / "ledger.jsonl"
            with self.assertRaisesRegex(mod.VerdictRecordError, "approval"):
                mod.append_review_run([vf], ledger)
            self.assertFalse(ledger.exists())

    def test_migration_git_timeout_on_second_row_aborts_entire_batch(self):
        mod = _load_tool()
        with tempfile.TemporaryDirectory() as tmp:
            ledger, _ = self._seed_legacy_approvals(mod, Path(tmp), count=2)
            original = ledger.read_bytes()
            run = subprocess.run
            def timeout_second_base(cmd, **kwargs):
                if "rev-parse" in cmd and cmd[-1] == BASE_A1 + "^{commit}":
                    if timeout_second_base.seen:
                        raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])
                    timeout_second_base.seen = True
                return run(cmd, **kwargs)
            timeout_second_base.seen = False
            with patch.object(mod.subprocess, "run", timeout_second_base), \
                    patch("sys.stderr", new_callable=io.StringIO) as err:
                rc = mod.main(["--migrate-legacy", "--ledger", str(ledger)])
            self.assertEqual(rc, 1)
            self.assertIn("git rev-parse", err.getvalue())
            self.assertIn("timed out", err.getvalue())
            self.assertEqual(ledger.read_bytes(), original)

    def test_migration_distinguishes_git_failures_from_negative_results(self):
        mod = _load_tool()
        with tempfile.TemporaryDirectory() as tmp:
            ledger, _ = self._seed_legacy_approvals(mod, Path(tmp))
            original = ledger.read_bytes()
            run = subprocess.run
            for flag, code, expected in (
                ("rev-parse", 1, 0), ("merge-base", 1, 0),
                ("rev-parse", 128, 1), ("merge-base", 128, 1),
                ("--name-only", 1, 1), ("--binary", 1, 1),
            ):
                def git_result(cmd, **kwargs):
                    if flag in cmd:
                        return subprocess.CompletedProcess(cmd, code, stdout="", stderr="")
                    return run(cmd, **kwargs)
                with self.subTest(flag=flag, code=code), patch.object(mod.subprocess, "run", git_result), \
                        patch("sys.stderr", new_callable=io.StringIO) as err, \
                        patch("sys.stdout", new_callable=io.StringIO) as out:
                    rc = mod.main(["--migrate-legacy", "--ledger", str(ledger)])
                    self.assertEqual(rc, expected)
                    if expected:
                        self.assertIn("git ", err.getvalue())
                        self.assertNotIn("MIGRATED", out.getvalue())
                    else:
                        self.assertIn("MIGRATED count=0 skipped=1", out.getvalue())
                    self.assertEqual(ledger.read_bytes(), original)

    def test_finding5_versioned_trust_head_verdict_fields_and_legacy_migration(self):
        mod = _load_tool()
        pr_sweep = _load_pr_sweep()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            vf = _write_verdict(tmp_path / "r1" / "verdict.json", pr_number=1565, head_sha=HEAD_A, diff_sha256=DIFF_1)
            vdata = json.loads(vf.read_text(encoding="utf-8"))
            vdata["producer_family"] = "agy"
            vf.write_text(json.dumps(vdata, indent=2) + "\n", encoding="utf-8")
            (_FIXTURE_STATE_DIR / "verdict-attestations" / vdata["review_run_id"]).write_text(hashlib.sha256(json.dumps(vdata, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest(), encoding="utf-8")
            ledger = tmp_path / "recorded.jsonl"
            self.assertEqual(mod.main(["--verdict-file", str(vf), "--ledger", str(ledger)]), 0)
            rows, err = pr_sweep.load_review_rows(ledger)
            self.assertIsNone(err)
            pl = rows[0]["payload"]
            self.assertEqual((pl.get("schema_version"), pl.get("trusted"), pl.get("layer1_passed"), pl.get("seat_ids"), pl.get("producer_family"), pl.get("review_run_ids")), (1, True, True, ["review-codex"], "agy", [vdata["review_run_id"]]))
            self.assertTrue(pr_sweep.head_has_approving_verdict(rows, "MATT82198/AESOP", 1565, HEAD_A.upper()))
            self.assertFalse(pr_sweep.head_has_approving_verdict([*rows, {"kind": "review_run", "actor": "aesop-review", "payload": {**pl, "pr_number": 1565.0, "verdict": "CHANGES_REQUESTED"}}], "matt82198/aesop", 1565, HEAD_A))
            self.assertEqual(mod.evaluate_review_run_verdict({"kind": "review_run", "actor": "aesop-review", "payload": {**pl, "pr_number": 1565.5}}), (None, None))
            self.assertEqual(mod.evaluate_review_run_verdict({"kind": "review_run", "actor": "aesop-review", "payload": {**pl, "verdict": "CHANGES_REQUESTED", "p0_count": 1, "layer1_passed": False}})[1], "CHANGES_REQUESTED")
            for act, ov in (("aesop-review", {"trusted": False}), ("aesop-review", {"trusted": "true"}), ("aesop-review", {"schema_version": 2}), ("aesop-review", {"schema_version": None}), ("aesop-review", {"trust_level": "untrusted"}), ("aesop-review", {"trust_level": ["untrusted"]}), ("aesop-review", {"grade_source": ["external_s5"]}), ("aesop-review", {"grade_source": "EXTERNAL_S5"}), ("aesop-review", {"defect_id": "S5:123"}), ("aesop-review", {"defect_id": 123}), ("Reconcile-PR", {}), (["reconcile-pr"], {}), ("reconcile-pr", {}), ("\ufeffreconcile-pr", {}), ("aesop-review", {"layer1_passed": False}), ("aesop-review", {"p0_count": 1}), ("aesop-review", {"p1_count": False}), ("aesop-review", {"provenance": {"trusted": False}}), ("aesop-review", {"provenance": {"trusted": None}}), ("aesop-review", {"provenance": {"trusted": 0}}), ("aesop-review", {"provenance": {"trusted": "false"}})):
                self.assertEqual(mod.evaluate_review_run_verdict({"kind": "review_run", "actor": act, "payload": {**pl, **ov}})[1], "UNTRUSTED")
            self.assertEqual(mod.evaluate_review_run_verdict({"kind": "review_run", "actor": "aesop-review", "payload": {k: v for k, v in pl.items() if k != "trusted"}})[1], "UNTRUSTED")
            rid8 = uuid.uuid4().hex
            _write_verdict(_FIXTURE_STATE_DIR / "runs" / rid8 / "verdict.json", pr_number=1568, run_id=rid8)
            vf_neg = {n: str(_write_verdict(tmp_path / f"rn{n}" / "verdict.json", pr_number=n)) for n in (1567, 1569, 1571, 1572, 1573, 1574, 1575, 1576)}
            base_leg = {"verdict": "APPROVED", "stage": "pr_review", "repo_slug": "matt82198/aesop", "base_sha": BASE_A1, "head_sha": HEAD_A, "diff_sha256": DIFF_1}
            mig, prev, out_lines = tmp_path / "legacy.jsonl", "0" * 64, []
            seeded = [
                ("aesop-review", {**base_leg, "pr_number": 1565, "verdict_paths": [str(vf)]}),
                ("aesop-review", {**base_leg, "pr_number": 1568, "review_run_ids": [rid8]}),
                ("aesop-review", {**base_leg, "pr_number": 1566, "layer1_passed": True, "p0_count": 0, "p1_count": 0, "seat_ids": ["review-codex"]}),
                ("aesop-review", {**base_leg, "pr_number": 1569, "verdict_paths": [vf_neg[1569]], "provenance": {"trusted": False}}),
                ("aesop-review", {**base_leg, "pr_number": 1571, "verdict_paths": [vf_neg[1571]], "schema_version": 2}),
                ("aesop-review", {**base_leg, "pr_number": 1572, "verdict_paths": [vf_neg[1572]], "grade_source": "external_s5"}),
                ("aesop-review", {**base_leg, "pr_number": 1573, "verdict_paths": [vf_neg[1573]], "diff_sha256": "f" * 64}),
                ("aesop-review", {**base_leg, "pr_number": 1574, "verdict_paths": [vf_neg[1574]], "diff_sha256s": ["f" * 64]}),
                ("aesop-review", {**base_leg, "pr_number": 1575, "verdict_paths": [vf_neg[1575]], "p0_count": False, "p1_count": 0.0}),
                ("aesop-review", {**base_leg, "pr_number": 1567, "verdict_paths": [vf_neg[1567]]}),
                ("aesop-review", {**base_leg, "pr_number": 1567.0, "verdict": "CHANGES_REQUESTED", "trusted": True}),
                ("aesop-review", {**base_leg, "pr_number": 1576, "repo_slug": "matt82198/aesop\x85", "verdict_paths": [vf_neg[1576]]}),
                ("aesop-review", {**base_leg, "pr_number": 1576, "verdict": "CHANGES_REQUESTED", "trusted": True}),
            ]
            for seq, (act, pay) in enumerate(seeded, 1):
                ts = "2026-12-12T00:00:%02dZ" % seq
                rh = mod._compute_ledger_row_sha256(seq=seq, timestamp=ts, kind="review_run", actor=act, payload=pay, prev_sha256=prev)
                out_lines.append(json.dumps({"seq": seq, "timestamp": ts, "kind": "review_run", "actor": act, "payload": pay, "prev_sha256": prev, "sha256": rh}))
                prev = rh
            mig.write_text("\n".join(out_lines) + "\n", encoding="utf-8")
            pre_rows, _ = pr_sweep.load_review_rows(mig)
            self.assertFalse(pr_sweep.head_has_approving_verdict(pre_rows, "matt82198/aesop", 1565, HEAD_A))
            for args in (["--actor", "Reconcile-PR", "--ledger", str(mig)], ["--actor", "\ufeffreconcile-pr", "--ledger", str(mig)], ["--chunk-diff", "x.diff", "--ledger", str(mig)], ["--ledger", str(tmp_path / "missing.jsonl")]):
                self.assertEqual(mod.main(["--migrate-legacy", *args]), 1)
            sym = tmp_path / "sym.jsonl"
            try:
                os.symlink(mig, sym)
                self.assertEqual((mod.main(["--migrate-legacy", "--ledger", str(sym)]), mod.main(["--verdict-file", str(vf), "--ledger", str(sym)])), (1, 1))
            except OSError:
                with patch.object(Path, "is_symlink", return_value=True):
                    self.assertEqual((mod.main(["--migrate-legacy", "--ledger", str(mig)]), mod.main(["--verdict-file", str(vf), "--ledger", str(mig)])), (1, 1))
            original = mig.read_bytes()
            mig.write_bytes(original.rstrip(b"\r\n"))
            with self.assertRaisesRegex(mod.VerdictRecordError, "newline"):
                mod.migrate_legacy_verdict_rows(mig, repo_root=_FIXTURE_REPO)
            mig.write_bytes(original)
            decoy = tmp_path / "decoy.jsonl"
            decoy.write_bytes(original)
            lstat = Path.lstat
            def swap_after_verification(path):
                return lstat(decoy if path == mig and verify.called else path)
            with patch.object(mod, "_verify_legacy_row_provenance", wraps=mod._verify_legacy_row_provenance) as verify:
                with patch.object(Path, "lstat", swap_after_verification), self.assertRaisesRegex(mod.VerdictRecordError, "changed"):
                    mod.migrate_legacy_verdict_rows(mig, repo_root=_FIXTURE_REPO)
            self.assertEqual(mig.read_bytes(), original)
            self.assertEqual(mod.main(["--migrate-legacy", "--ledger", str(mig), "--repo-root", str(_FIXTURE_REPO)]), 0)
            post_rows, _ = pr_sweep.load_review_rows(mig)
            self.assertEqual((len(post_rows), [pr_sweep.head_has_approving_verdict(post_rows, "matt82198/aesop", n, HEAD_A) for n in (1565, 1568, 1566, 1567, 1569, 1571, 1572, 1573, 1574, 1575, 1576)]), (15, [True] * 2 + [False] * 9))
            self.assertEqual((mod.main(["--migrate-legacy", "--ledger", str(mig), "--repo-root", str(_FIXTURE_REPO)]), len(pr_sweep.load_review_rows(mig)[0])), (0, 15))


if __name__ == "__main__":
    unittest.main()
