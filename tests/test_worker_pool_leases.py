#!/usr/bin/env python3
"""Crash-only lease tests for driver/worker_pool.py (top10-i7s2-worker-pool-leases).

PURPOSE: a killed worker must not hold a pool slot or the inbox lock for good,
and two workers must never be admitted against one slot.
"""

import itertools, json, multiprocessing, os, subprocess, sys, tempfile, time, unittest
from pathlib import Path
from unittest import mock

from driver import worker_pool

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


def _spawn_dead_pid() -> int:
    proc = subprocess.Popen(
        [sys.executable, "-c", "raise SystemExit(0)"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        encoding="utf-8", errors="replace", creationflags=_NO_WINDOW,
    )
    try: proc.communicate(timeout=10)
    finally:
        if proc.poll() is None: proc.kill(); proc.wait(timeout=5)
    return proc.pid


def _paused_admission(path, loaded, resume, result):
    gov = worker_pool.AgyPoolGovernor(path, max_slots=1, stagger_ms=0, clock_ms=lambda: 0)
    load = gov._load

    def pause_after_load():
        snapshot = load()
        loaded.set()
        if not resume.wait(10):
            raise RuntimeError("contender did not finish")
        return snapshot

    with mock.patch.object(gov, "_load", pause_after_load):
        result.send(gov.acquire("first", 0))
    result.close()


def _crash_without_hardlinks(lock):
    real_open = os.open

    def exit_after_publication(path, flags, *args):
        fd = real_open(path, flags, *args)
        if Path(path) == lock and flags & os.O_EXCL:
            os._exit(17)
        return fd

    with mock.patch.object(os, "link", side_effect=OSError("hard links unavailable")), \
            mock.patch.object(os, "open", side_effect=exit_after_publication):
        with worker_pool._file_lease(lock):
            os._exit(17)


class TestWorkerPoolLeases(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(); self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.state_path = self.root / "pool-state.json"

    def _write_state(self, payload) -> None:
        raw = payload if isinstance(payload, str) else json.dumps(payload) + "\n"
        self.state_path.write_text(raw, encoding="utf-8")

    def test_dead_pid_slot_is_reclaimed(self):
        dead_pid = _spawn_dead_pid()
        self._write_state({"active_slots": [{"job_id": "killed-worker", "pid": dead_pid, "birth_token": "tok-killed", "acquired_at_ms": 1_000, "ttl_ms": 1_800_000, "expires_at_ms": 1_801_000}], "last_launch_ms": 1_000, "queued": []})
        gov = worker_pool.AgyPoolGovernor(self.state_path, max_slots=1, stagger_ms=0)
        res = gov.acquire("fresh-worker", 2_000)
        self.assertTrue(res["ready"], f"expected dead slot reclaimed, got {res}")
        self.assertEqual(res["status"], "ok")
        saved = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertEqual([s["job_id"] for s in saved["active_slots"]], ["fresh-worker"])

    def test_birth_token_mismatch_slot_is_reclaimed(self):
        self._write_state({"active_slots": [{"job_id": "reused-pid-worker", "pid": os.getpid(), "birth_token": "mismatched-birth-token", "acquired_at_ms": 1_000, "ttl_ms": 1_800_000, "expires_at_ms": 1_801_000}], "last_launch_ms": 1_000, "queued": []})
        gov = worker_pool.AgyPoolGovernor(self.state_path, max_slots=1, stagger_ms=0)
        res = gov.acquire("replacement-worker", 2_000)
        self.assertTrue(res["ready"], f"expected mismatched birth token reclaimed, got {res}")
        saved = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertEqual([s["job_id"] for s in saved["active_slots"]], ["replacement-worker"])

    def test_live_holder_kept_until_ttl_then_reclaimed(self):
        gov = worker_pool.AgyPoolGovernor(self.state_path, max_slots=1, stagger_ms=0)
        self.assertTrue(gov.acquire("live-holder", 10_000)["ready"])
        saved = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertEqual(len(saved["active_slots"]), 1)
        lease = saved["active_slots"][0]
        self.assertIsInstance(lease, dict, f"expected structured lease dict, got {lease!r}")
        self.assertEqual(lease.get("pid"), os.getpid())
        self.assertTrue(isinstance(lease.get("birth_token"), str) and lease["birth_token"])
        self.assertGreater(lease.get("ttl_ms", 0), 0)
        expires_at = lease["expires_at_ms"]
        self.assertFalse(gov.acquire("challenger-before-ttl", expires_at - 1)["ready"])
        after_ttl = gov.acquire("challenger-after-ttl", expires_at)
        self.assertTrue(after_ttl["ready"], f"expired holder must be reclaimed at ttl, got {after_ttl}")
        saved_after = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertEqual([s["job_id"] for s in saved_after["active_slots"]], ["challenger-after-ttl"])

    def test_empty_and_unreadable_lease_records_treated_as_held(self):
        gov = worker_pool.AgyPoolGovernor(self.state_path, max_slots=1, stagger_ms=0)
        self._write_state("")
        self.assertFalse(gov.acquire("after-empty", 100_000)["ready"])
        self._write_state("{not valid json")
        self.assertFalse(gov.acquire("after-corrupt", 100_000)["ready"])
        self.assertEqual(self.state_path.read_text(encoding="utf-8"), "{not valid json")
        self._write_state({"active_slots": [{}], "last_launch_ms": 0, "queued": []})
        self.assertFalse(gov.acquire("after-empty-slot", 86_400_000)["ready"])

    def _check_contention(self, contender_clock):
        ctx = multiprocessing.get_context("spawn")
        loaded, resume = ctx.Event(), ctx.Event()
        receiver, sender = ctx.Pipe(duplex=False)
        self.addCleanup(receiver.close)
        proc = ctx.Process(target=_paused_admission, args=(self.state_path, loaded, resume, sender))
        proc.start()
        sender.close()
        try:
            self.assertTrue(loaded.wait(10))
            gov = worker_pool.AgyPoolGovernor(self.state_path, max_slots=1, stagger_ms=0,
                                              clock_ms=lambda: contender_clock, lock_timeout_s=0.1)
            second = gov.acquire("second", contender_clock)
        finally:
            resume.set()
            proc.join(10)
            if proc.is_alive():
                proc.kill()
                proc.join(5)
        self.assertEqual(proc.exitcode, 0)
        first = receiver.recv()
        admitted = [job for job, res in (("first", first), ("second", second)) if res["ready"]]
        self.assertEqual(admitted, ["first"])
        saved = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertEqual([s["job_id"] for s in saved["active_slots"]], admitted)

    def test_two_simultaneous_admissions_against_one_slot_admit_one(self):
        self._check_contention(contender_clock=0)

    def test_paused_state_writer_keeps_lock_past_lock_ttl(self):
        self._check_contention(contender_clock=30_001)

    def test_missing_procfs_does_not_prove_pid_dead(self):
        # Isolate the Linux OS calls even when the test host is Windows.
        pid = os.getpid()
        with mock.patch.object(worker_pool, "os", wraps=os) as linux_os, \
                mock.patch.object(sys, "platform", "linux"), \
                mock.patch.object(Path, "read_text", side_effect=FileNotFoundError):
            linux_os.name = "posix"
            linux_os.kill.return_value = None
            self.assertEqual(worker_pool._probe_process(pid), ("unknown", None))
            linux_os.kill.assert_called_once_with(pid, 0)
            linux_os.kill.side_effect = ProcessLookupError
            self.assertEqual(worker_pool._probe_process(pid), ("dead", None))

    def test_child_pid_without_token_keeps_live_slot(self):
        child = os.getpid() + 1
        gov = worker_pool.AgyPoolGovernor(self.state_path, max_slots=1, stagger_ms=0,
                                          pid_probe=lambda pid: ("alive", f"birth:{pid}"))
        self.assertTrue(gov.acquire("child", 0, pid=child)["ready"])
        self.assertFalse(gov.acquire("next", 1)["ready"])

    def test_recovered_probe_keeps_slot_with_synthetic_birth(self):
        probe = mock.Mock(return_value=("unknown", None))
        gov = worker_pool.AgyPoolGovernor(self.state_path, max_slots=1, stagger_ms=0, pid_probe=probe)
        self.assertTrue(gov.acquire("worker", 0)["ready"])
        probe.return_value = ("alive", "os-birth")
        self.assertFalse(gov.acquire("next", 1)["ready"])
        saved = json.loads(self.state_path.read_text(encoding="utf-8"))
        saved["active_slots"][0]["birth_token"] = f"self:{os.getpid()}:legacy"
        self._write_state(saved)
        self.assertFalse(gov.acquire("next", 1)["ready"])
        probe.return_value = ("dead", None)
        self.assertTrue(gov.acquire("replacement", 2)["ready"])

    def test_crash_without_hardlinks_releases_lock(self):
        gov = worker_pool.AgyPoolGovernor(self.state_path, lock_timeout_s=0.1)
        proc = multiprocessing.get_context("spawn").Process(target=_crash_without_hardlinks,
                                                            args=(gov.lock_path,))
        proc.start()
        proc.join(10)
        if proc.is_alive():
            proc.kill()
            proc.join(5)
        self.assertEqual(proc.exitcode, 17)
        self.assertTrue(gov.acquire("survivor")["ready"])

    def test_stale_reaper_observation_cannot_unlink_fresh_gate(self):
        gov = worker_pool.AgyPoolGovernor(self.state_path, lock_timeout_s=0.1)
        gate = gov.lock_path.with_suffix(".lock.reap")
        stale = dict(holder_id="abandoned", pid=_spawn_dead_pid(), birth_token="old",
                     expires_at_ms=0)
        stale_raw = json.dumps(stale)
        gov.lock_path.write_text(stale_raw, encoding="utf-8")
        gate.write_text(stale_raw, encoding="utf-8")
        pending = [gate.read_text(encoding="utf-8")]
        # A competing reaper takes the gate just after this caller snapshots it.
        fresh = dict(stale, holder_id="replacement", pid=os.getpid(),
                     birth_token=worker_pool._probe_process(os.getpid())[1],
                     expires_at_ms=int(time.time() * 1000) + 60_000)
        fresh_raw = json.dumps(fresh)
        gate.write_text(fresh_raw, encoding="utf-8")
        read = Path.read_text

        def delayed_read(path, *args, **kwargs):
            if path == gate and pending:
                return pending.pop()
            return read(path, *args, **kwargs)

        with mock.patch.object(Path, "read_text", delayed_read):
            gov.acquire("contender")
        self.assertTrue(gate.exists(), "stale reader removed replacement gate")
        self.assertEqual(gate.read_text(encoding="utf-8"), fresh_raw)

    def test_delayed_release_keeps_same_job_retry(self):
        original = worker_pool.AgyPoolGovernor(self.state_path, max_slots=1, stagger_ms=0, ttl_ms=10)
        retry = worker_pool.AgyPoolGovernor(self.state_path, max_slots=1, stagger_ms=0, ttl_ms=10)
        first = original.acquire("same", 0)
        second = retry.acquire("same", 10)
        self.assertTrue(first["ready"] and second["ready"])
        original.release("same")
        self.assertFalse(retry.acquire("third", 11)["ready"])
        self.assertNotEqual(first["lease_id"], second["lease_id"])
        original.release("same", lease_id=first["lease_id"])
        self.assertFalse(retry.acquire("third", 12)["ready"])
        retry.release("same", lease_id=second["lease_id"])
        self.assertTrue(retry.acquire("third", 13)["ready"])

        third = retry.acquire("third", 23)
        self.assertTrue(third["ready"])
        with self.assertRaises(ValueError):
            retry.release("third")
        self.assertFalse(retry.acquire("challenger", 24)["ready"])
        retry.release("third", lease_id=third["lease_id"])
        self.assertTrue(retry.acquire("challenger", 24)["ready"])

    def test_invalid_utf8_lock_is_unreadable(self):
        gov = worker_pool.AgyPoolGovernor(self.state_path, lock_timeout_s=0)
        gov.lock_path.write_bytes(b"\xff")
        self.assertEqual(gov.acquire("contender")["reason"], "lease_lock_held")

    def test_release_surfaces_lock_timeout(self):
        gov = worker_pool.AgyPoolGovernor(self.state_path, lock_timeout_s=0)
        self.assertTrue(gov.acquire("worker")["ready"])
        with worker_pool._file_lease(gov.lock_path):
            with self.assertRaises(TimeoutError):
                gov.release("worker")

    def test_retrying_same_job_does_not_duplicate_queue_entry(self):
        gov = worker_pool.AgyPoolGovernor(self.state_path, max_slots=1, stagger_ms=60_000)
        self.assertTrue(gov.acquire("holder", 10_000)["ready"])
        for ts in (20_000, 30_000, 40_000):
            res = gov.acquire("retry-job", ts)
            self.assertFalse(res["ready"]); self.assertEqual(res["status"], "staggered")
        saved = json.loads(self.state_path.read_text(encoding="utf-8"))
        queued_matches = [q for q in saved["queued"] if q.get("job_id") == "retry-job"]
        self.assertEqual(len(queued_matches), 1, f"expected 1 queue entry, got {saved['queued']}")
        gov.release("holder")
        self.assertTrue(gov.acquire("retry-job", 70_000)["ready"])
        saved_after = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertEqual([q for q in saved_after["queued"] if q.get("job_id") == "retry-job"], [])

    def test_inbox_lock_reclaims_dead_holder_and_holds_empty_lock(self):
        inbox, lock, dead_pid, now_ms = self.root / "ui-inbox.md", self.root / "ui-inbox.md.lock", _spawn_dead_pid(), int(time.time() * 1000)
        lock.write_text(json.dumps({"holder_id": "dead-lock-holder", "pid": dead_pid, "birth_token": "tok-dead", "acquired_at_ms": now_ms, "ttl_ms": 30_000, "expires_at_ms": now_ms + 30_000}) + "\n", encoding="utf-8")
        step_clock = itertools.count(0.0, 2.0)
        with mock.patch("driver.worker_pool.time.monotonic", side_effect=lambda: next(step_clock)):
            worker_pool._locked_append(inbox, b"recovered-line\n")
        self.assertEqual(inbox.read_text(encoding="utf-8"), "recovered-line\n")
        self.assertFalse(lock.exists())
        lock.write_text("", encoding="utf-8")
        step_clock_2 = itertools.count(0.0, 2.0)
        with mock.patch("driver.worker_pool.time.monotonic", side_effect=lambda: next(step_clock_2)):
            with self.assertRaises(TimeoutError): worker_pool._locked_append(inbox, b"must-not-append\n")
        self.assertEqual(inbox.read_text(encoding="utf-8"), "recovered-line\n")


if __name__ == "__main__":
    unittest.main()
