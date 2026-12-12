#!/usr/bin/env python3
"""Crash-only lease tests for driver/worker_pool.py (top10-i7s2-worker-pool-leases).

PURPOSE: a killed worker must not hold a pool slot or the inbox lock for good,
and two workers must never be admitted against one slot.
"""

import itertools, json, os, subprocess, sys, tempfile, threading, time, unittest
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

    def test_two_simultaneous_admissions_against_one_slot_admit_one(self):
        gov = worker_pool.AgyPoolGovernor(self.state_path, max_slots=1, stagger_ms=0)
        orig_load, first_entered, load_guard, load_calls = gov._load, threading.Event(), threading.Lock(), [0]

        def slow_first_load():
            with load_guard:
                load_calls[0] += 1
                is_first = load_calls[0] == 1
            data = orig_load()
            if is_first:
                first_entered.set()
                time.sleep(0.15)
            return data

        results, errors = {}, []

        def worker(job_id: str, wait_first: bool) -> None:
            try:
                if wait_first: first_entered.wait(timeout=2.0)
                results[job_id] = gov.acquire(job_id, 5_000)
            except BaseException as exc: errors.append(exc)

        with mock.patch.object(gov, "_load", side_effect=slow_first_load):
            t1, t2 = threading.Thread(target=worker, args=("job-a", False)), threading.Thread(target=worker, args=("job-b", True))
            t1.start(); t2.start(); t1.join(timeout=5.0); t2.join(timeout=5.0)
        self.assertEqual(errors, [])
        self.assertEqual(len(results), 2)
        admitted = [jid for jid, res in results.items() if res["ready"]]
        self.assertEqual(len(admitted), 1, f"expected exactly 1 admitted, got {results}")
        saved = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertEqual([s["job_id"] for s in saved["active_slots"]], admitted)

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
