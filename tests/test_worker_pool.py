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
            return subprocess.CompletedProcess(argv, 0, stdout="SENT s-1\n", stderr="")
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

    def test_crash_only_locked_append_slot_lease_reclaim_and_inflight_artifact(self):
        import queue, threading
        clean_env = {**{k: v for k, v in os.environ.items() if not k.startswith("GIT_")}, **self.env}
        # 1. SIGKILL while holding _locked_append OS lock must not brick subsequent appends.
        inbox = self.root / "cond-state" / "state" / "ui-inbox.md"
        repo_root = Path(__file__).resolve().parent.parent
        holder_code = (
            "import sys; from pathlib import Path; sys.path.insert(0, sys.argv[1]); from driver import worker_pool as wp\n"
            "with wp._os_file_lock(Path(sys.argv[2])):\n"
            "    print('READY', flush=True); sys.stdin.read()\n"
        )
        proc = subprocess.Popen([sys.executable, "-c", holder_code, str(repo_root), str(inbox)],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                encoding="utf-8", errors="replace", env=clean_env)
        q: queue.Queue[str] = queue.Queue(maxsize=1)
        threading.Thread(target=lambda: q.put(proc.stdout.readline()), daemon=True).start()
        try:
            self.assertEqual(q.get(timeout=10.0).strip(), "READY")
        finally:
            proc.kill(); proc.wait(timeout=10)
            for s in (proc.stdin, proc.stdout, proc.stderr):
                if s:
                    try: s.close()
                    except OSError: pass
        worker_pool._locked_append(inbox, b"- post-kill row\n")
        self.assertIn("post-kill row", inbox.read_text(encoding="utf-8"))

        # 2. SIGKILL on dead slot holder + expired TTL must reclaim AgyPoolGovernor slots immediately.
        victim = subprocess.Popen([sys.executable, "-c", "import sys; print('READY', flush=True); sys.stdin.read()"],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  encoding="utf-8", errors="replace", env=clean_env)
        vq: queue.Queue[str] = queue.Queue(maxsize=1)
        threading.Thread(target=lambda: vq.put(victim.stdout.readline()), daemon=True).start()
        try:
            self.assertEqual(vq.get(timeout=10.0).strip(), "READY")
            gov = worker_pool.AgyPoolGovernor(self.root / "crash-pool.json", max_slots=1, stagger_ms=0, slot_ttl_ms=660_000)
            self.assertTrue(gov.acquire("dead-job", 1000, pid=victim.pid)["ready"])
            self.assertEqual(gov.acquire("rival", 2000)["status"], "staggered")
        finally:
            victim.kill(); victim.wait(timeout=10)
            for s in (victim.stdin, victim.stdout, victim.stderr):
                if s:
                    try: s.close()
                    except OSError: pass
        reclaimed = gov.acquire("successor", 3000)
        self.assertTrue(reclaimed["ready"])
        st = json.loads((self.root / "crash-pool.json").read_text(encoding="utf-8"))
        self.assertIn("dead-job", st.get("reclaimed_slots", []))
        self.assertEqual(st["active_slots"], ["successor"])

        # 3. Pre-flight in_flight run artifact is written before _run_hidden and updated to ok in finally.
        seen_pre = []
        def fake_agy(argv, **kw):
            runs = list((self.root / ".aesop/state/agy-lanes/runs").glob("*.json"))
            seen_pre.extend(json.loads(p.read_text(encoding="utf-8"))["status"] for p in runs)
            return subprocess.CompletedProcess(argv, 0, stdout='{"result":"ok"}', stderr="")
        with mock.patch("driver.worker_pool.subprocess.run", side_effect=fake_agy):
            res = worker_pool.dispatch("agy-cli", "brief", worktree=str(self.wt), env=self.env, now_ms=500_000)
        self.assertEqual(res["status"], "ok")
        self.assertEqual(seen_pre, ["in_flight"])
        run_art = self.root / f".aesop/state/agy-lanes/runs/{res['job_id']}.json"
        self.assertEqual(json.loads(run_art.read_text(encoding="utf-8"))["status"], "ok")

    def test_proactive_hardening_schema_fencing_release_darwin_mode_and_tmp_sweep(self):
        import stat
        # 1. Fail-closed schema validation on malformed slot_leases and last_launch_ms
        bad_pool = self.root / "bad-pool.json"
        for bad_doc in ({"active_slots": [], "slot_leases": ["not-a-dict"]}, {"active_slots": [], "last_launch_ms": True}):
            bad_pool.write_text(json.dumps(bad_doc), encoding="utf-8")
            with self.assertRaises(worker_pool.PoolRefused):
                worker_pool.AgyPoolGovernor(bad_pool).acquire("j", 1000)
        # 2. Fenced release(job_id, holder_id=...) never drops a slot owned by a newer holder
        gov = worker_pool.AgyPoolGovernor(self.root / "fence-pool.json", max_slots=1, stagger_ms=0, slot_ttl_ms=100)
        s1 = gov.acquire("j-same", 1000); self.assertTrue(s1["ready"] and s1.get("holder_id"))
        s2 = gov.acquire("j-same", 5000); self.assertTrue(s2["ready"] and s2["holder_id"] != s1["holder_id"])
        gov.release("j-same", holder_id=s1["holder_id"])
        self.assertEqual(json.loads((self.root / "fence-pool.json").read_text(encoding="utf-8"))["active_slots"], ["j-same"])
        gov.release("j-same", holder_id=s2["holder_id"])
        self.assertEqual(json.loads((self.root / "fence-pool.json").read_text(encoding="utf-8"))["active_slots"], [])
        # 3. Initial in_flight run-artifact OSError still releases the acquired pool slot
        real_aw = worker_pool._atomic_write
        def fail_run_art(dest, raw, link_only=False):
            if "agy-lanes" in str(dest) and "runs" in str(dest): raise OSError("disk full")
            return real_aw(dest, raw, link_only=link_only)
        with mock.patch("driver.worker_pool._atomic_write", side_effect=fail_run_art):
            with self.assertRaises(OSError):
                worker_pool.dispatch("agy-cli", "brief", worktree=str(self.wt), env=self.env, now_ms=900_000)
        pool_st = json.loads((self.root / ".aesop/state/agy-lanes/pool-state.json").read_text(encoding="utf-8"))
        self.assertEqual(pool_st["active_slots"], [])
        # 4. Mode preservation and dead-PID orphan ._wptmp_. sweep in _atomic_write
        tgt = self.root / "state.json"; tgt.write_text("old\n", encoding="utf-8")
        exp_mode, seen_modes, real_chmod = stat.S_IMODE(tgt.lstat().st_mode), [], os.chmod
        dead_tmp = self.root / ".state.json._wptmp_.99999999.dead.tmp"; dead_tmp.write_text("x", encoding="utf-8")
        live_tmp = self.root / f".state.json._wptmp_.{os.getpid()}.live.tmp"; live_tmp.write_text("y", encoding="utf-8")
        with mock.patch("driver.worker_pool.os.chmod", side_effect=lambda p, m: (seen_modes.append(m), real_chmod(p, m))):
            worker_pool._atomic_write(tgt, b"new\n")
        self.assertIn(exp_mode, seen_modes); self.assertFalse(dead_tmp.exists()); self.assertTrue(live_tmp.exists())
        # 5. Darwin ps birth/zombie fallback when /proc is absent
        ps_out = ["S+ Fri Dec 12 19:00:00 2026\n"]
        with mock.patch.object(worker_pool.sys, "platform", "darwin"), \
             mock.patch("driver.worker_pool.os.kill", return_value=None), \
             mock.patch("driver.worker_pool.Path.read_text", side_effect=FileNotFoundError("no /proc")), \
             mock.patch("driver.worker_pool.subprocess.run", side_effect=lambda argv, **kw: subprocess.CompletedProcess(argv, 0, stdout=ps_out[0], stderr="")):
            a1, t1 = worker_pool._pid_state(4242); self.assertTrue(a1 and t1 and t1.isdigit())
            ps_out[0] = "S+ Fri Dec 12 19:05:00 2026\n"
            a2, t2 = worker_pool._pid_state(4242); self.assertTrue(a2 and t2 and t2 != t1)
            ps_out[0] = "Z+ Fri Dec 12 19:05:00 2026\n"
            self.assertEqual(worker_pool._pid_state(4242), (False, None))
