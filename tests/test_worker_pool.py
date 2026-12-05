#!/usr/bin/env python3
"""Unit tests for driver/worker_pool.py and HeadlessCliDriver hardening (P5)."""

import io, json, os, subprocess, sys, tempfile, time, unittest
from pathlib import Path
from unittest import mock

DRIVER_DIR = Path(__file__).resolve().parent.parent / "driver"
if str(DRIVER_DIR) not in sys.path: sys.path.insert(0, str(DRIVER_DIR))
from agent_driver import WorkerRequest  # noqa: E402
from driver import worker_pool  # noqa: E402
from headless_cli_driver import HeadlessCliDriver  # noqa: E402

class TestWorkerPool(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(); self.addCleanup(self._tmp.cleanup)
        self.root, self.wt = Path(self._tmp.name), Path(self._tmp.name) / "sibling-wt"
        self.wt.mkdir(); (self.wt / ".git").write_text("gitdir: /fake/main/.git/worktrees/sibling-wt\n", encoding="utf-8")
        self.env = {"HOME": str(self.root), "USERPROFILE": str(self.root), "AESOP_CAS_ROOT": str(self.root / "cas"), "AESOP_CONDUCTOR_HOME": str(self.root / "cond-state"), "CLAUDE_HOME": str(self.root / ".claude"), "AESOP_PEERS": str(self.root / "peers.json")}
        Path(self.env["AESOP_PEERS"]).write_text(json.dumps({"codex_app_thread": "t-1", "agy_pid": 4242, "codex_handoff_dir": str(self.root)}), encoding="utf-8")

    def test_preflight_refuses_boundary_primary_checkout_ilure_and_holdings(self):
        for bad in ("claude", "claude-cli", "anthropic:claude-3"):
            with self.assertRaises(worker_pool.PoolRefused): worker_pool.dispatch(bad, "hi", env=self.env)
        (self.root / "primary/.git").mkdir(parents=True); (self.root / "wt-ilure-bad").mkdir(); (self.root / "wt-ilure-bad/.git").write_text("gitdir: x\n", encoding="utf-8")
        for t, w in (("codex-cli", self.root / "primary"), ("agy-cli", self.root / "wt-ilure-bad"), ("codex-cli", self.root / "missing")):
            with self.assertRaises(worker_pool.PoolRefused): worker_pool.dispatch(t, "hi", worktree=str(w), env=self.env)
        hfile = Path(self.env["CLAUDE_HOME"]) / "state/lane-holdings/lane1.json"; hfile.parent.mkdir(parents=True)
        hfile.write_text(json.dumps({"worktree": str(self.wt), "branch": "feat/x", "owned_files": ["driver/a.py"]}), encoding="utf-8")
        with self.assertRaises(worker_pool.PoolRefused): worker_pool.dispatch("qwen", "hi", owned_files=["driver/a.py"], env=self.env)
        with self.assertRaises(worker_pool.PoolRefused): worker_pool.dispatch("codex-cli", "hi", worktree=str(self.wt), env=self.env)
        os.utime(hfile, (time.time() - 18000,) * 2)
        self.assertEqual(worker_pool.dispatch("qwen", "hi", owned_files=["driver/a.py"], env=self.env, qwen_runner=lambda b, m: "ok")["status"], "ok")

    def test_all_six_surfaces_and_create_no_window(self):
        calls = []
        def fake_run(argv, **kw):
            calls.append((list(argv), dict(kw)))
            if "-o" in argv: Path(argv[argv.index("-o") + 1]).write_text("codex-out", encoding="utf-8")
            stdout = "Queued message s-1 for thread th-9\nSENT s-1\n" if "--thread" in argv else ""
            return subprocess.CompletedProcess(argv, 0, stdout=stdout, stderr="")
        q = worker_pool.dispatch("qwen:coder", "solve x", env=self.env, qwen_runner=lambda b, m: f"{m}:{b}")
        self.assertTrue(len(q["card"].splitlines()) == 3 and Path(q["input_ptr"]["path"]).is_file() and Path(q["output_ptr"]["path"]).is_file())
        with mock.patch("driver.worker_pool.subprocess.run", side_effect=fake_run):
            ca = worker_pool.dispatch("codex-app:th-9", "ship brief", env=self.env)
            cc = worker_pool.dispatch("codex-cli", "fix bug", worktree=str(self.wt), env=self.env)
            ag = worker_pool.dispatch("agy:interactive-1", "line1\ncaf\u00e9 \U0001f680\nline3", ping_console=True, env=self.env)
            co = worker_pool.dispatch("claude:orch", "wave report\ndone", env=self.env)
        self.assertTrue("AESOP-PTR v1 kind=dispatch_brief" in calls[0][0][-1] and calls[1][1]["input"] == "fix bug")
        if os.name == "nt": self.assertEqual(calls[0][1]["creationflags"], subprocess.CREATE_NO_WINDOW)
        inbox = (Path(self.env["AESOP_CONDUCTOR_HOME"]) / "state/ui-inbox.md").read_text(encoding="utf-8")
        self.assertTrue(all(len(r.encode("utf-8")) < 400 for r in inbox.splitlines()) and len(inbox.splitlines()) == 2)
        self.assertTrue(any("caf\u00e9 \U0001f680" in m.read_text(encoding="utf-8") for m in (Path(self.env["AESOP_CONDUCTOR_HOME"]) / "state/inbox-msgs").glob("*.md")))
        self.assertEqual((ca["status"], cc["status"], ag["status"], co["status"]), ("ok", "ok", "ok", "ok"))

    def test_existing_corrupt_blob_refuses_dispatch(self):
        ptr = worker_pool.seal_input_ptr("same", target="qwen", env=self.env)
        Path(ptr.path).write_bytes(b"oops")
        runner = mock.Mock(return_value="answer")
        with self.assertRaisesRegex(worker_pool.PoolRefused, "blob"):
            worker_pool.dispatch("qwen", "same", env=self.env, qwen_runner=runner)
        runner.assert_not_called()

    def test_codex_success_requires_its_own_final_output(self):
        def no_answer(argv, **kwargs):
            return subprocess.CompletedProcess(argv, 0, stdout='{"type":"thread.started"}', stderr="")
        with mock.patch("driver.worker_pool.subprocess.run", side_effect=no_answer):
            result = worker_pool.dispatch("codex-cli", "inspect", worktree=str(self.wt), env=self.env)
        self.assertFalse(result["ok"])
        self.assertNotIn("thread.started", Path(result["output_ptr"]["path"]).read_text())

    def test_final_answer_is_strict_utf8_and_specific_to_each_attempt(self):
        outputs = iter([b"answer\r\n", b"  \n", b"\xff"])
        paths = []
        def final(argv, **kwargs):
            output = Path(argv[argv.index("-o") + 1])
            paths.append(output)
            output.write_bytes(next(outputs))
            return subprocess.CompletedProcess(argv, 0, stdout="event log", stderr="")
        with mock.patch("driver.worker_pool.subprocess.run", side_effect=final):
            results = [worker_pool.dispatch("codex-cli", "test", worktree=str(self.wt), env=self.env)
                       for _ in range(3)]
        self.assertEqual([r["status"] for r in results], ["ok", "failed", "failed"])
        self.assertEqual(Path(results[0]["output_ptr"]["path"]).read_bytes(), b"answer\r\n")
        self.assertEqual(len(set(paths)), 3)

    def test_peer_manifest_covers_original_index_and_bytes(self):
        import hashlib
        cond = Path(self.env["AESOP_CONDUCTOR_HOME"]) / "state"
        for body in ("first\rsecond\r\n", "next"):
            worker_pool.dispatch("claude:orch", body, env=self.env, now_ms=1000)
        rows = (cond / "ui-inbox.md").read_bytes().splitlines(keepends=True)
        self.assertEqual(len({row.split(b"]")[0] for row in rows}), 2)
        for row, data in zip(rows, (b"first\rsecond\r\n", b"next")):
            sha = hashlib.sha256(data).hexdigest()
            self.assertTrue(row.endswith(sha.encode() + b"\n"))
            leaves = [{"bytes": len(raw), "path": name, "sha256": hashlib.sha256(raw).hexdigest()}
                      for name, raw in (("body.md", data), ("index-row.txt", row))]
            manifest = json.dumps(leaves, sort_keys=True, separators=(",", ":")).encode()
            self.assertEqual((cond / "inbox-msgs" / (hashlib.sha256(manifest).hexdigest() + ".manifest.json")).read_bytes(), manifest)
        self.assertIn(b" | 2 lines | ", rows[0])

    def test_native_receipts_bind_the_app_thread_and_agy_terminal_record(self):
        cases = [
            ("codex-app:t", "SENT id\n", "Queued message id for thread t\n", True),
            ("codex-app:t", "SENT id\n", "Queued message id for thread other\n", False),
            ("agy-cli", b'{"type":"result","result":"bad\xff"}', "", False),
            ("agy-cli", '{"type":"progress"}\n', "", False),
            ("agy-cli", '{"type":"result","result":"done"}\nnot-json', "", False),
            ("agy-cli", '{"type":"progress"}\n{"type":"result","result":"done"}\n', "", True),
        ]
        for i, (target, stdout, stderr, ok) in enumerate(cases):
            with self.subTest(target=target, stdout=stdout):
                proc = subprocess.CompletedProcess([], 0, stdout=stdout, stderr=stderr)
                with mock.patch("driver.worker_pool.subprocess.run", return_value=proc):
                    result = worker_pool.dispatch(target, "work", worktree=str(self.wt), env=self.env, now_ms=i*90000)
                self.assertEqual(result["ok"], ok)
                if target == "codex-app:t" and ok:
                    self.assertEqual(Path(result["output_ptr"]["path"]).read_text(encoding="utf-8"),
                                     "Queued message id for thread t\nSENT id\n")
                if target == "agy-cli" and ok:
                    self.assertEqual(Path(result["output_ptr"]["path"]).read_bytes(), stdout.encode())

    def test_agy_pool_governor_stagger_and_three_slot_cap(self):
        calls = []
        fake = lambda a, **k: (calls.append((a, k)), subprocess.CompletedProcess(a, 0, stdout='{"result":"ok"}', stderr=""))[1]
        with mock.patch("driver.worker_pool.subprocess.run", side_effect=fake):
            r1 = worker_pool.dispatch("agy-cli", "p" * 9000, worktree=str(self.wt), env=self.env, now_ms=100_000)
            r2 = worker_pool.dispatch("agy-cli", "second", worktree=str(self.wt), env=self.env, now_ms=125_000)
        self.assertEqual((r1["status"], len(calls[0][1]["input"]), len(calls), r2["status"], r2["launch_at_ms"], r2["cooldown_ms"]), ("ok", 9000, 1, "staggered", 160_000, 35_000))
        gov = worker_pool.AgyPoolGovernor(self.root / "pool.json")
        self.assertTrue(gov.acquire("j1", 0)["ready"] and gov.acquire("j2", 60_000)["ready"] and gov.acquire("j3", 120_000)["ready"])
        self.assertEqual(gov.acquire("j4", 200_000)["status"], "staggered"); gov.release("j1"); self.assertTrue(gov.acquire("j4", 200_000)["ready"])

    def test_cli_json_and_headless_driver_hardening(self):
        out_buf, persisted, seen_kw = io.StringIO(), self.root / "saved/out.txt", {}
        self.assertEqual(worker_pool.main(["dispatch", "--target", "claude:orch", "--message", "cli note"], env=self.env, stdout=out_buf), 0)
        self.assertTrue(json.loads(out_buf.getvalue())["ok"])
        def fake_drv(argv, **kw):
            seen_kw.update(kw); Path(argv[argv.index("--output-last-message") + 1]).write_text("persisted-text", encoding="utf-8")
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        with mock.patch("headless_cli_driver.subprocess.run", side_effect=fake_drv):
            res = HeadlessCliDriver("codex-exec", output_dir=str(self.root / "outdir")).dispatch_worker(WorkerRequest(prompt="go", owned_files=(), workdir=str(self.wt)), persist_output_path=str(persisted))
        self.assertTrue(res.ok and persisted.read_text(encoding="utf-8") == "persisted-text")
        if os.name == "nt": self.assertEqual(seen_kw.get("creationflags"), subprocess.CREATE_NO_WINDOW)
