"""Append lock for the v2 event store (tools/event_store/store.py Store.append).

The race test runs N separate OS processes that append to one store at the same time.
Without the lock two processes read the same tail and write the same seq and prev.
The lock is an OS advisory lock on a sidecar file: a crashed holder frees it at exit and
nothing ever judges a live holder stale.
"""
import errno
import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
TOOLS = REPO / "tools"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from event_store import store as store_mod  # noqa: E402
from event_store.store import Store, StoreError  # noqa: E402

WORKER = REPO / "tests" / "event_store_append_worker.py"
LOCK = ".append.lock"
RACE_PROCS = 8
RACE_EVENTS = 50


def make_store(root, project="race"):
    root = Path(root)
    (root / "events").mkdir(parents=True, exist_ok=True)
    (root / "store.json").write_text(
        json.dumps({"project": project, "schema": 2}), encoding="utf-8")
    return root


def event_lines(root):
    out = []
    for f in sorted((Path(root) / "events").glob("*.jsonl")):
        out += [x for x in f.read_bytes().split(b"\n") if x]
    return out


def snapshot(root):
    """Bytes of every event file plus store.json."""
    snap = {"store.json": (Path(root) / "store.json").read_bytes()}
    for f in sorted((Path(root) / "events").glob("*.jsonl")):
        snap[f.name] = f.read_bytes()
    return snap


def start_holder(root, seconds, flag_path=""):
    """Start a process that holds the append lock; returns it once it reports READY."""
    cmd = [sys.executable, str(WORKER), "hold", str(root), repr(seconds)]
    if flag_path:
        cmd.append(str(flag_path))
    proc = subprocess.Popen(cmd, cwd=str(REPO), stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE)
    line = proc.stdout.readline().decode("utf-8", "replace").strip()
    if line != "READY":
        proc.kill()
        proc.communicate()
        raise AssertionError("holder did not take the lock: %r" % line)
    return proc


SHARE_HOLDER = REPO / "tests" / "event_store_share_holder.py"


def start_share_holder(lock_path, seconds):
    """Start a process holding the sidecar with share mode 0 (Windows only); returns at READY."""
    proc = subprocess.Popen([sys.executable, str(SHARE_HOLDER), str(lock_path), repr(seconds)],
                            cwd=str(REPO), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    line = proc.stdout.readline().decode("utf-8", "replace").strip()
    if line != "READY":
        proc.kill()
        proc.communicate()
        raise AssertionError("share holder did not take the sidecar: %r" % line)
    return proc


def running_as_root():
    return hasattr(os, "geteuid") and os.geteuid() == 0


class RaceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = make_store(Path(self.tmp.name) / "store")

    def tearDown(self):
        self.tmp.cleanup()

    def test_concurrent_processes_keep_one_chain(self):
        start_at = time.time() + 2.0
        procs = []
        for i in range(RACE_PROCS):
            procs.append(subprocess.Popen(
                [sys.executable, str(WORKER), str(self.root), str(RACE_EVENTS),
                 "w%d" % i, repr(start_at)],
                cwd=str(REPO), stdout=subprocess.PIPE, stderr=subprocess.PIPE))
        errors = []
        for p in procs:
            out, err = p.communicate(timeout=240)
            if p.returncode != 0:
                errors.append(err.decode("utf-8", "replace")[-300:])
        self.assertEqual(errors, [], "worker processes failed")
        lines = event_lines(self.root)
        self.assertEqual(len(lines), RACE_PROCS * RACE_EVENTS)
        seqs = sorted(json.loads(x.decode("utf-8"))["seq"] for x in lines)
        self.assertEqual(seqs, list(range(1, RACE_PROCS * RACE_EVENTS + 1)))
        self.assertEqual(Store(self.root).verify(), [])


class LockBehaviourTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = make_store(Path(self.tmp.name) / "store")

    def tearDown(self):
        self.tmp.cleanup()

    def test_slow_live_holder_is_never_robbed(self):
        # A holder stays in the section past any age a waiter could use to judge it stale
        # (the age limit is shrunk to 0.5 s here; the waiter must still wait it out).
        Store(self.root).append("k", "a", "first")
        flag = Path(self.tmp.name) / "left.flag"
        holder = start_holder(self.root, 3.0, flag)
        try:
            with mock.patch.object(store_mod, "STALE_LOCK_SECONDS", 0.5, create=True), \
                    mock.patch.object(store_mod, "LOCK_TIMEOUT_SECONDS", 30.0):
                Store(self.root).append("k", "a", "second")
            self.assertTrue(flag.exists(), "waiter appended while the holder was inside")
        finally:
            holder.communicate(timeout=60)
        self.assertEqual(holder.returncode, 0)
        seqs = [json.loads(x.decode("utf-8"))["seq"] for x in event_lines(self.root)]
        self.assertEqual(seqs, [1, 2])
        self.assertEqual(Store(self.root).verify(), [])

    def test_dead_holder_frees_lock_promptly(self):
        Store(self.root).append("k", "a", "first")
        holder = start_holder(self.root, 600.0)
        holder.kill()
        holder.communicate(timeout=60)
        started = time.monotonic()
        with mock.patch.object(store_mod, "LOCK_TIMEOUT_SECONDS", 30.0):
            Store(self.root).append("k", "a", "second")
        self.assertLess(time.monotonic() - started, 10.0)
        self.assertEqual(len(event_lines(self.root)), 2)
        self.assertEqual(Store(self.root).verify(), [])

    def test_garbage_in_lock_file_does_not_block_or_crash(self):
        garbage = [b"", b'{"pid": 12', b"5", b"\xff\xfe\x00\x01\x80binary", b"[]", b"null"]
        for i, content in enumerate(garbage):
            with self.subTest(content=content):
                (self.root / LOCK).write_bytes(content)
                with mock.patch.object(store_mod, "LOCK_TIMEOUT_SECONDS", 3.0):
                    Store(self.root).append("k", "a", "g%d" % i)
        self.assertEqual(len(event_lines(self.root)), len(garbage))
        self.assertEqual(Store(self.root).verify(), [])

    def test_timeout_raises_and_writes_nothing(self):
        Store(self.root).append("k", "a", "first")
        before = snapshot(self.root)
        holder = start_holder(self.root, 5.0)
        try:
            started = time.monotonic()
            with mock.patch.object(store_mod, "LOCK_TIMEOUT_SECONDS", 0.5):
                with self.assertRaises(StoreError) as cm:
                    Store(self.root).append("k", "a", "blocked")
            self.assertLess(time.monotonic() - started, 4.0)
            self.assertIn("timed out", str(cm.exception))
            self.assertEqual(snapshot(self.root), before)
        finally:
            holder.kill()
            holder.communicate(timeout=60)

    def test_lock_released_when_append_raises(self):
        with mock.patch.object(Store, "_write_head", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                Store(self.root).append("k", "a", "t")
        with mock.patch.object(store_mod, "LOCK_TIMEOUT_SECONDS", 3.0):
            Store(self.root).append("k", "a", "t")
        self.assertEqual(len(event_lines(self.root)), 2)

    def test_lock_released_on_keyboard_interrupt(self):
        with mock.patch.object(Store, "_write_head", side_effect=KeyboardInterrupt()):
            with self.assertRaises(KeyboardInterrupt):
                Store(self.root).append("k", "a", "t")
        with mock.patch.object(store_mod, "LOCK_TIMEOUT_SECONDS", 3.0):
            Store(self.root).append("k", "a", "t")
        self.assertEqual(len(event_lines(self.root)), 2)

    def test_lock_released_after_plain_section_exit(self):
        with store_mod._append_lock(self.root):
            pass
        with mock.patch.object(store_mod, "LOCK_TIMEOUT_SECONDS", 3.0):
            with store_mod._append_lock(self.root):
                pass

    def test_crash_between_line_append_and_head_is_reported_then_repaired(self):
        Store(self.root).append("k", "a", "first")
        with mock.patch.object(Store, "_write_head", side_effect=RuntimeError("crash")):
            with self.assertRaises(RuntimeError):
                Store(self.root).append("k", "a", "second")
        self.assertEqual(len(event_lines(self.root)), 2)
        problems = Store(self.root).verify()
        self.assertTrue(any("head does not match" in p for p in problems), problems)
        Store(self.root).append("k", "a", "third")
        self.assertEqual(Store(self.root).verify(), [])
        self.assertEqual(len(event_lines(self.root)), 3)


class HeadReplaceRetryTest(unittest.TestCase):
    # os.replace of store.json can fail with PermissionError on Windows while another process
    # holds the file open (a reader). The line is already appended at that point, so the head
    # write must retry briefly rather than fail an append that landed.
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = make_store(Path(self.tmp.name) / "store")
        self.real_replace = store_mod.os.replace

    def tearDown(self):
        self.tmp.cleanup()

    def test_permission_error_then_success_appends_and_head_matches(self):
        calls = []

        def flaky(src, dst):
            calls.append(src)
            if len(calls) <= 2:
                raise PermissionError(13, "Access is denied", str(dst))
            return self.real_replace(src, dst)

        with mock.patch.object(store_mod.os, "replace", new=flaky):
            Store(self.root).append("k", "a", "first")
        self.assertEqual(len(calls), 3)
        lines = event_lines(self.root)
        head = json.loads((self.root / "store.json").read_text(encoding="utf-8"))["head"]
        self.assertEqual(head, store_mod.line_sha(lines[-1]))
        self.assertFalse((self.root / "store.json.tmp").exists())
        self.assertEqual(Store(self.root).verify(), [])

    def test_permission_error_every_time_surfaces_and_leaves_no_tmp(self):
        attempts = []

        def locked(src, dst):
            attempts.append(src)
            raise PermissionError(13, "Access is denied", str(dst))

        with mock.patch.object(store_mod.os, "replace", new=locked):
            with self.assertRaises(PermissionError):
                Store(self.root).append("k", "a", "first")
        self.assertEqual(len(attempts), store_mod.REPLACE_RETRIES)
        self.assertFalse((self.root / "store.json.tmp").exists())

    def test_non_permission_oserror_is_not_retried(self):
        attempts = []

        def full(src, dst):
            attempts.append(src)
            raise OSError(28, "No space left on device")

        with mock.patch.object(store_mod.os, "replace", new=full):
            with self.assertRaises(OSError):
                Store(self.root).append("k", "a", "first")
        self.assertEqual(len(attempts), 1)


class MetaReadRetryTest(unittest.TestCase):
    # On Windows NTFS, opening store.json in Store.__init__ or Store._write_head can
    # transiently raise PermissionError ([Errno 13]) while another process atomically
    # replaces store.json.tmp -> store.json under _append_lock (seen in CI run 45652771221).
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = make_store(Path(self.tmp.name) / "store")
        self.real_read_text = Path.read_text

    def tearDown(self):
        self.tmp.cleanup()

    def test_store_init_retries_transient_permission_error_on_store_json(self):
        calls = []
        real_read = self.real_read_text

        def flaky_read(path_obj, *args, **kwargs):
            if path_obj.name == "store.json":
                calls.append(path_obj)
                if len(calls) <= 2:
                    raise PermissionError(13, "Permission denied", str(path_obj))
            return real_read(path_obj, *args, **kwargs)

        with mock.patch.object(Path, "read_text", new=flaky_read):
            st = Store(self.root)
        self.assertEqual(st.project, "race")
        self.assertEqual(len(calls), 3)

    def test_write_head_retries_transient_permission_error_reading_store_json(self):
        st = Store(self.root)
        calls = []
        real_read = self.real_read_text

        def flaky_read(path_obj, *args, **kwargs):
            if path_obj.name == "store.json":
                calls.append(path_obj)
                if len(calls) <= 2:
                    raise PermissionError(13, "Permission denied", str(path_obj))
            return real_read(path_obj, *args, **kwargs)

        with mock.patch.object(Path, "read_text", new=flaky_read):
            st.append("k", "a", "first")
        self.assertEqual(len(calls), 3)
        self.assertEqual(Store(self.root).verify(), [])

    def test_persistent_permission_error_on_store_json_still_raises_store_error(self):
        def locked_read(path_obj, *args, **kwargs):
            if path_obj.name == "store.json":
                raise PermissionError(13, "Permission denied", str(path_obj))
            return self.real_read_text(path_obj, *args, **kwargs)

        with mock.patch.object(Path, "read_text", new=locked_read), \
                mock.patch.object(store_mod, "LOCK_TIMEOUT_SECONDS", 0.5):
            with self.assertRaises(StoreError) as cm:
                Store(self.root)
        self.assertIn("after", str(cm.exception))


class RecoveryMarkerReadRetryTest(unittest.TestCase):
    # On Windows a concurrent append that writes or unlinks .recovery-sync-pending can make
    # the lockless fast-path read raise a transient PermissionError (sharing violation).
    # The read must fall through to the append lock instead of failing closed at once.
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = make_store(Path(self.tmp.name) / "store")
        Store(self.root).append("note", "o", "one", ts="2026-10-01T10:00:00Z")
        self.real_read_text = Path.read_text

    def tearDown(self):
        self.tmp.cleanup()

    def test_transient_permission_error_on_recovery_marker_retries_under_lock(self):
        calls = []

        def flaky_read(path_obj, *args, **kwargs):
            if path_obj.name == store_mod.RECOVERY_MARKER:
                calls.append(path_obj)
                if len(calls) == 1:
                    raise PermissionError(13, "Permission denied", str(path_obj))
            return self.real_read_text(path_obj, *args, **kwargs)

        with mock.patch.object(Path, "read_text", new=flaky_read):
            events = Store(self.root).load()
        self.assertEqual(len(events), 1)
        self.assertEqual(len(calls), 3)  # failed fast-path read, locked retry, and the post-load check

    def test_persistent_permission_error_on_recovery_marker_stays_fail_closed(self):
        def locked_read(path_obj, *args, **kwargs):
            if path_obj.name == store_mod.RECOVERY_MARKER:
                raise PermissionError(13, "Permission denied", str(path_obj))
            return self.real_read_text(path_obj, *args, **kwargs)

        with mock.patch.object(Path, "read_text", new=locked_read):
            with self.assertRaises(StoreError) as cm:
                Store(self.root).load()
        self.assertIn(store_mod.RECOVERY_MARKER, str(cm.exception))


class StoreInitLockTest(unittest.TestCase):
    # Store.__init__ reads store.json. Writers replace store.json under the append lock, so a
    # constructor that reads without the lock can observe the replace in flight (CI run
    # 45652771221: StoreError from Store(...) in an 8-process race). The constructor must wait
    # for the append lock like every other store.json writer, and its PermissionError retry
    # must cover a longer window than the old 5 x 0.1 s budget, bounded by LOCK_TIMEOUT_SECONDS.
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = make_store(Path(self.tmp.name) / "store")

    def tearDown(self):
        self.tmp.cleanup()

    def test_store_init_waits_for_append_lock_holder(self):
        holder = start_holder(self.root, 5.0)
        try:
            started = time.monotonic()
            with mock.patch.object(store_mod, "LOCK_TIMEOUT_SECONDS", 0.5):
                with self.assertRaises(StoreError) as cm:
                    Store(self.root)
            self.assertLess(time.monotonic() - started, 4.0)
            self.assertIn("timed out", str(cm.exception))
        finally:
            holder.kill()
            holder.communicate(timeout=60)

    def test_store_init_survives_more_failures_than_old_budget(self):
        calls = []
        real_read = Path.read_text

        def flaky_read(path_obj, *args, **kwargs):
            if path_obj.name == "store.json":
                calls.append(path_obj)
                if len(calls) <= 6:
                    raise PermissionError(13, "Permission denied", str(path_obj))
            return real_read(path_obj, *args, **kwargs)

        with mock.patch.object(Path, "read_text", new=flaky_read):
            st = Store(self.root)
        self.assertEqual(st.project, "race")
        self.assertEqual(len(calls), 7)

    def test_store_init_read_that_never_succeeds_raises_within_bound(self):
        real_read = Path.read_text

        def locked_read(path_obj, *args, **kwargs):
            if path_obj.name == "store.json":
                raise PermissionError(13, "Permission denied", str(path_obj))
            return real_read(path_obj, *args, **kwargs)

        started = time.monotonic()
        with mock.patch.object(Path, "read_text", new=locked_read), \
                mock.patch.object(store_mod, "LOCK_TIMEOUT_SECONDS", 0.5):
            with self.assertRaises(StoreError) as cm:
                Store(self.root)
        self.assertLess(time.monotonic() - started, 5.0)
        self.assertIn("after", str(cm.exception))
        self.assertIn("store.json", str(cm.exception))


class ConstructorDeadlineTest(unittest.TestCase):
    # One deadline, computed at Store() entry, bounds the lock wait AND the store.json read.
    # Before this, the read retry started after the lock was taken and got a full
    # LOCK_TIMEOUT_SECONDS again, so the constructor could take twice the bound.
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = make_store(Path(self.tmp.name) / "store")

    def tearDown(self):
        self.tmp.cleanup()

    def test_lock_wait_plus_failing_read_is_bounded_in_total(self):
        bound = 1.0
        holder = start_holder(self.root, 0.5)  # holds the lock for about half the bound
        real_read = Path.read_text

        def locked_read(path_obj, *args, **kwargs):
            if path_obj.name == "store.json":
                raise PermissionError(13, "Permission denied", str(path_obj))
            return real_read(path_obj, *args, **kwargs)

        try:
            started = time.monotonic()
            with mock.patch.object(Path, "read_text", new=locked_read), \
                    mock.patch.object(store_mod, "LOCK_TIMEOUT_SECONDS", bound):
                with self.assertRaises(StoreError) as cm:
                    Store(self.root)
            elapsed = time.monotonic() - started
        finally:
            holder.communicate(timeout=60)
        self.assertLess(elapsed, bound + 0.3, "constructor took %.2fs" % elapsed)
        self.assertIn("after", str(cm.exception))


class ReentryTest(unittest.TestCase):
    # Same-process, same-thread re-entry. The constructor is read-only, so it reads under the
    # section this thread already holds. Re-entering the append lock would only wait on itself,
    # so it refuses at once.
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = make_store(Path(self.tmp.name) / "store")

    def tearDown(self):
        self.tmp.cleanup()

    def test_constructor_inside_own_lock_section_returns_quickly(self):
        with mock.patch.object(store_mod, "LOCK_TIMEOUT_SECONDS", 5.0):
            with store_mod._append_lock(self.root):
                started = time.monotonic()
                st = Store(self.root)
                elapsed = time.monotonic() - started
        self.assertEqual(st.project, "race")
        self.assertLess(elapsed, 1.0)

    def test_constructor_inside_append_write_head_does_not_strand_the_head(self):
        real_write_head = Store._write_head
        seen = {}

        def nested_write_head(self_store, head):
            started = time.monotonic()
            Store(self_store.path)  # runs inside the append section
            seen["elapsed"] = time.monotonic() - started
            return real_write_head(self_store, head)

        with mock.patch.object(store_mod, "LOCK_TIMEOUT_SECONDS", 5.0), \
                mock.patch.object(Store, "_write_head", new=nested_write_head):
            ev = Store(self.root).append("k", "a", "inside")
        self.assertEqual(ev["seq"], 1)
        self.assertLess(seen["elapsed"], 1.0)
        self.assertEqual(Store(self.root).verify(), [])
        self.assertEqual(len(event_lines(self.root)), 1)

    def test_append_lock_reentry_refuses_at_once(self):
        with mock.patch.object(store_mod, "LOCK_TIMEOUT_SECONDS", 5.0):
            with store_mod._append_lock(self.root):
                started = time.monotonic()
                with self.assertRaises(StoreError) as cm:
                    with store_mod._append_lock(self.root):
                        pass
                elapsed = time.monotonic() - started
        self.assertIn("already held", str(cm.exception))
        self.assertLess(elapsed, 1.0)


class ReadOnlyFallbackTest(unittest.TestCase):
    # A store nobody can write to has no concurrent writer, so the constructor opens it
    # without the lock (self.locked False). A failure to open the lock for any other reason
    # stays an error.
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = make_store(Path(self.tmp.name) / "store")

    def tearDown(self):
        lock = self.root / store_mod.LOCK_NAME
        if lock.exists():
            os.chmod(str(lock), stat.S_IREAD | stat.S_IWRITE)  # so the temp dir can be removed
        self.tmp.cleanup()

    def _make_read_only_sidecar(self):
        """Create the sidecar and mark it read-only for real (mode bits; Windows read-only attr)."""
        lock = self.root / store_mod.LOCK_NAME
        lock.write_bytes(b"")
        os.chmod(str(lock), stat.S_IREAD)

    def _fail_open_for_lock(self, exc):
        real_open = store_mod._open_lock_fd

        def fake_open(lock):
            if Path(lock).name == store_mod.LOCK_NAME:
                raise exc
            return real_open(lock)

        return mock.patch.object(store_mod, "_open_lock_fd", new=fake_open)

    @unittest.skipIf(running_as_root(), "root opens read-only files; the mode bit is not a barrier")
    def test_read_only_sidecar_opens_unlocked(self):
        self._make_read_only_sidecar()
        st = Store(self.root)
        self.assertEqual(st.project, "race")
        self.assertFalse(st.locked)

    def test_read_only_filesystem_opens_unlocked(self):
        with self._fail_open_for_lock(OSError(errno.EROFS, "Read-only file system")):
            st = Store(self.root)
        self.assertEqual(st.project, "race")
        self.assertFalse(st.locked)

    def test_other_lock_open_error_stays_an_error(self):
        with self._fail_open_for_lock(OSError(errno.EIO, "I/O error")):
            with self.assertRaises(StoreError):
                Store(self.root)

    def test_unreadable_store_json_still_refuses_on_read_only_store(self):
        real_read = Path.read_text

        def locked_read(path_obj, *args, **kwargs):
            if path_obj.name == "store.json":
                raise PermissionError(13, "Permission denied", str(path_obj))
            return real_read(path_obj, *args, **kwargs)

        self._make_read_only_sidecar()
        started = time.monotonic()
        with mock.patch.object(Path, "read_text", new=locked_read):
            with self.assertRaises(StoreError):
                Store(self.root)
        self.assertLess(time.monotonic() - started, 2.0)

    def test_writable_store_is_locked(self):
        st = Store(self.root)
        self.assertTrue(st.locked)


class BusyLockTest(unittest.TestCase):
    # A PermissionError with no proof of a read-only location is a busy lock file (on Windows a
    # sharing violation is also a PermissionError). It is retried under the shared deadline and
    # never turns into an unlocked store.
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = make_store(Path(self.tmp.name) / "store")

    def tearDown(self):
        self.tmp.cleanup()

    def test_busy_lock_file_is_retried_then_raises_never_unlocked(self):
        def always_busy(lock):
            raise PermissionError(13, "Permission denied", str(lock))

        started = time.monotonic()
        with mock.patch.object(store_mod, "_open_lock_fd", new=always_busy), \
                mock.patch.object(store_mod, "LOCK_TIMEOUT_SECONDS", 0.5):
            with self.assertRaises(StoreError) as cm:
                Store(self.root)
        self.assertLess(time.monotonic() - started, 2.0)
        self.assertIn("busy lock", str(cm.exception))

    def test_winerror_32_sharing_violation_retries_then_locks(self):
        real_open = store_mod._open_lock_fd
        calls = []

        def sharing_violation_then_ok(lock):
            calls.append(lock)
            if len(calls) <= 2:
                exc = PermissionError(13, "The process cannot access the file", str(lock))
                exc.winerror = 32
                raise exc
            return real_open(lock)

        with mock.patch.object(store_mod, "_open_lock_fd", new=sharing_violation_then_ok):
            st = Store(self.root)
        self.assertTrue(st.locked)
        self.assertEqual(len(calls), 3)


@unittest.skipUnless(os.name == "nt", "share-mode holder uses Windows CreateFileW")
class ExclusiveHolderTest(unittest.TestCase):
    # A real other process holds the sidecar with share mode 0. The constructor must wait for
    # the release and then lock, or raise within the bound. It must never return unlocked.
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = make_store(Path(self.tmp.name) / "store")

    def tearDown(self):
        self.tmp.cleanup()

    def test_constructor_waits_for_exclusive_holder_then_locks(self):
        holder = start_share_holder(self.root / store_mod.LOCK_NAME, 1.0)
        try:
            started = time.monotonic()
            with mock.patch.object(store_mod, "LOCK_TIMEOUT_SECONDS", 10.0):
                st = Store(self.root)
            elapsed = time.monotonic() - started
        finally:
            holder.communicate(timeout=60)
        self.assertTrue(st.locked)
        self.assertGreaterEqual(elapsed, 0.5)
        self.assertEqual(holder.returncode, 0)

    def test_exclusive_holder_longer_than_bound_raises_never_unlocked(self):
        holder = start_share_holder(self.root / store_mod.LOCK_NAME, 3.0)
        try:
            started = time.monotonic()
            with mock.patch.object(store_mod, "LOCK_TIMEOUT_SECONDS", 0.5):
                with self.assertRaises(StoreError) as cm:
                    Store(self.root)
            elapsed = time.monotonic() - started
        finally:
            holder.kill()
            holder.communicate(timeout=60)
        self.assertLess(elapsed, 1.5)
        self.assertIn("busy lock", str(cm.exception))


class HolderNoteTest(unittest.TestCase):
    # The timeout names whether the holder is another thread of this same process.
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = make_store(Path(self.tmp.name) / "store")

    def tearDown(self):
        self.tmp.cleanup()

    def test_child_thread_timeout_names_same_process_holder(self):
        outcome = {}

        def child():
            try:
                Store(self.root)
                outcome["result"] = "constructed"
            except StoreError as exc:
                outcome["result"] = str(exc)

        with mock.patch.object(store_mod, "LOCK_TIMEOUT_SECONDS", 0.3):
            with store_mod._append_lock(self.root):
                worker = threading.Thread(target=child)
                worker.start()
                worker.join()
        self.assertIn("another thread of this process", outcome["result"])


class MetaShapeTest(unittest.TestCase):
    # store.json that is valid JSON but not an object leaked AttributeError from meta.get.
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = make_store(Path(self.tmp.name) / "store")

    def tearDown(self):
        self.tmp.cleanup()

    def _write_meta(self, text):
        (self.root / "store.json").write_text(text, encoding="utf-8")

    def test_store_json_list_is_a_typed_error_naming_the_path(self):
        self._write_meta("[]")
        with self.assertRaises(StoreError) as cm:
            Store(self.root)
        self.assertIn("store.json", str(cm.exception))
        self.assertIn("list", str(cm.exception))

    def test_store_json_number_is_a_typed_error_naming_the_path(self):
        self._write_meta("5")
        with self.assertRaises(StoreError) as cm:
            Store(self.root)
        self.assertIn("store.json", str(cm.exception))
        self.assertIn("int", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
