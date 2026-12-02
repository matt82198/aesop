"""Red-first tests for the box-wide receipt matrix lock in tools/emit_receipt.py.

Gap: several emit_receipt.py runs on one box each start their python shards at once. Every shard
then competes for the CPUs and hits the per-part budget (PART_TIMEOUT_DEFAULT_S), and the push is
refused. The matrix lock serializes run_matrix across emitters on the box. These tests drive the
real lock against real lock directories under a temp root; no test touches the user's home.
"""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr
from io import StringIO
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tools import emit_receipt  # noqa: E402

# A child emitter: takes the box-wide matrix lock, logs start and end around a short hold.
CHILD_EMITTER = """
import json, os, sys, time
sys.path.insert(0, sys.argv[4])
from pathlib import Path
from tools import emit_receipt
lock_dir, log_path, hold = sys.argv[1], sys.argv[2], float(sys.argv[3])
with emit_receipt.matrix_lock(Path(lock_dir), wait_s=20):
    with open(log_path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"pid": os.getpid(), "event": "start"}) + "\\n")
    time.sleep(hold)
    with open(log_path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"pid": os.getpid(), "event": "end"}) + "\\n")
"""


def _dead_pid():
    """Pid of a process that has already exited and been reaped."""
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait(timeout=30)
    return proc.pid


class MatrixLockTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="matrix-lock-test-")
        self.root = Path(self._tmp.name)
        self.lock_dir = self.root / "receipt-matrix.lock"

    def tearDown(self):
        self._tmp.cleanup()

    def _write_owner(self, pid, holder_tag="held-by-test"):
        self.lock_dir.mkdir(parents=True, exist_ok=True)
        owner = {"pid": pid, "token": holder_tag, "started": "2026-11-30T00:00:00Z"}
        (self.lock_dir / "owner.json").write_text(json.dumps(owner), encoding="utf-8")

    def test_two_overlapping_emitters_never_run_matrices_concurrently(self):
        log = self.root / "events.jsonl"
        procs = [subprocess.Popen(
                     [sys.executable, "-c", CHILD_EMITTER, str(self.lock_dir), str(log), "0.8", str(REPO_ROOT)],
                     stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8", errors="replace")
                 for _ in range(2)]
        outputs = [p.communicate(timeout=60) for p in procs]
        for p, (out, err) in zip(procs, outputs):
            self.assertEqual(p.returncode, 0, msg="child failed:\n%s\n%s" % (out, err))
        events = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
        # Strict start/end alternation with the same pid on each pair: no two matrices overlapped.
        self.assertEqual([e["event"] for e in events], ["start", "end", "start", "end"])
        self.assertEqual(events[0]["pid"], events[1]["pid"])
        self.assertEqual(events[2]["pid"], events[3]["pid"])
        self.assertNotEqual(events[0]["pid"], events[2]["pid"])
        self.assertFalse(self.lock_dir.exists(), "lock must be released after both emitters finish")

    def test_stale_lock_from_dead_pid_is_broken(self):
        self._write_owner(_dead_pid(), holder_tag="stale-owner")
        with emit_receipt.matrix_lock(self.lock_dir, wait_s=2):
            owner = json.loads((self.lock_dir / "owner.json").read_text(encoding="utf-8"))
            self.assertEqual(owner["pid"], os.getpid())
            self.assertNotEqual(owner["token"], "stale-owner")
        self.assertFalse(self.lock_dir.exists())

    def test_lock_with_no_owner_record_is_broken_once_old(self):
        self.lock_dir.mkdir(parents=True)
        old = time.time() - 600
        os.utime(self.lock_dir, (old, old))
        with emit_receipt.matrix_lock(self.lock_dir, wait_s=2):
            self.assertTrue((self.lock_dir / "owner.json").is_file())
        self.assertFalse(self.lock_dir.exists())

    def test_wait_expiry_fails_closed_naming_the_holder(self):
        self._write_owner(os.getpid(), holder_tag="live-holder")
        body_ran = []
        started = time.monotonic()
        with self.assertRaises(emit_receipt.ReceiptError) as cm:
            with emit_receipt.matrix_lock(self.lock_dir, wait_s=0.5, poll_s=0.05):
                body_ran.append(True)
        self.assertLess(time.monotonic() - started, 10)
        self.assertEqual(body_ran, [], "the matrix body must never run when the lock is not acquired")
        message = str(cm.exception)
        self.assertIn(str(os.getpid()), message)
        self.assertIn("failing closed", message)
        still = json.loads((self.lock_dir / "owner.json").read_text(encoding="utf-8"))
        self.assertEqual(still["token"], "live-holder", "a waiter must never steal a live lock")

    def test_lock_released_when_body_raises(self):
        with self.assertRaises(RuntimeError):
            with emit_receipt.matrix_lock(self.lock_dir, wait_s=2):
                raise RuntimeError("matrix blew up")
        self.assertFalse(self.lock_dir.exists())
        with emit_receipt.matrix_lock(self.lock_dir, wait_s=2):
            pass  # a second emitter can take it straight away

    def test_default_lock_dir_is_outside_any_worktree(self):
        path = emit_receipt.default_matrix_lock_dir(environ={})
        self.assertNotIn(REPO_ROOT, [path, *path.parents])
        override = emit_receipt.default_matrix_lock_dir(environ={"AESOP_RECEIPT_MATRIX_LOCK_DIR": str(self.root / "x")})
        self.assertEqual(override, self.root / "x")

    def test_main_fails_closed_without_running_a_part_when_lock_is_held(self):
        self._write_owner(os.getpid(), holder_tag="live-holder")
        marker = self.root / "part-ran"
        spy_code = "import pathlib; pathlib.Path(%r).write_text('ran', encoding='utf-8')" % str(marker)
        registry = {"spy": emit_receipt.PartSpec(lambda repo: [sys.executable, "-c", spy_code])}
        environ = {
            emit_receipt.rc.HMAC_ENV: "test-secret-not-real",
            emit_receipt.MATRIX_LOCK_DIR_ENV: str(self.lock_dir),
            emit_receipt.MATRIX_LOCK_WAIT_ENV: "0.3",
        }
        err = StringIO()
        with redirect_stderr(err):
            code = emit_receipt.main(["--repo", str(REPO_ROOT), "--matrix", "spy"],
                                     registry=registry, environ=environ)
        self.assertEqual(code, 2)
        self.assertFalse(marker.exists(), "no matrix part may run while another emitter holds the lock")
        self.assertIn("failing closed", err.getvalue())

    def test_wait_seconds_env_falls_back_to_default_on_bad_values(self):
        default = emit_receipt.MATRIX_LOCK_DEFAULT_WAIT_S
        self.assertEqual(emit_receipt.matrix_lock_wait_seconds({}), default)
        self.assertEqual(emit_receipt.matrix_lock_wait_seconds({emit_receipt.MATRIX_LOCK_WAIT_ENV: "nan"}), default)
        self.assertEqual(emit_receipt.matrix_lock_wait_seconds({emit_receipt.MATRIX_LOCK_WAIT_ENV: "-1"}), default)
        self.assertEqual(emit_receipt.matrix_lock_wait_seconds({emit_receipt.MATRIX_LOCK_WAIT_ENV: "12.5"}), 12.5)

    def test_part_budget_is_unchanged(self):
        # The lock must not touch the per-part budget: the bound stays at its shipped default.
        # Updated 600.0 -> 760.0 to match the deliberate change in #1525 (raise per-part budget 600s -> 760s).
        self.assertEqual(emit_receipt.PART_TIMEOUT_DEFAULT_S, 760.0)
        self.assertEqual(emit_receipt.part_timeout_seconds({}), 760.0)


if __name__ == "__main__":
    unittest.main()
