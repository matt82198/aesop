"""Exercise the repo and fleet CLIs in isolated homes with the same inputs."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


TOOLS = Path(__file__).resolve().parents[1] / "tools"
FLEET = Path(os.environ.get("AESOP_FLEET_SCRIPTS_DIR") or Path.home() / "scripts").resolve()
requires_fleet = unittest.skipUnless(FLEET.is_dir(), f"fleet reference {FLEET} is absent")
STAMP = "2026-12-12T10:00:00Z"
NEXT = "2026-12-12T10:01:00Z"
NOW = 1800000000


class TestToolParity(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.conductor = self.home / "conductor3"
        self.state = self.conductor / "state"
        self.state.mkdir(parents=True)
        self.inbox = self.state / "ui-inbox.md"
        self.seen = self.state / ".ui-inbox-seen"
        self.brain = self.home / ".claude" / ".heartbeats"
        self.brain.mkdir(parents=True)
        self.env = dict(os.environ, HOME=str(self.home), USERPROFILE=str(self.home),
                        CONDUCTOR_ROOT=str(self.conductor), AESOP_ROOT=str(self.home),
                        AESOP_STATE_ROOT=str(self.state), AESOP_INBOX_PATH=str(self.inbox),
                        AESOP_INBOX_SEEN_PATH=str(self.seen), PYTHONDONTWRITEBYTECODE="1",
                        PYTHONIOENCODING="utf-8")

    def cli(self, directory, tool, *args):
        result = subprocess.run(
            [sys.executable, str(directory / tool), *args], cwd=self.home, env=self.env,
            capture_output=True, encoding="utf-8", timeout=15,
        )
        return result.returncode, result.stdout, result.stderr

    def clock(self):
        # Freeze both child clocks to exercise the exact five-second boundary.
        (self.home / "sitecustomize.py").write_text(
            f"import time\ntime.time = lambda: {NOW}\n", encoding="ascii")
        self.env["PYTHONPATH"] = str(self.home)

    def test_repo_future_timestamp_is_stale_even_with_large_max_age(self):
        self.clock()
        worker = self.brain / "worker"
        worker.write_text(str(NOW + 5), encoding="ascii")
        self.assertEqual(self.cli(TOOLS, "heartbeat.py", "check"), (0, "brain/worker ALIVE age:0s\n", ""))
        worker.write_text(str(NOW + 6), encoding="ascii")
        self.assertEqual(self.cli(TOOLS, "heartbeat.py", "check", "--max-age", "999999"),
                         (1, "brain/worker STALE age:future (timestamp in future)\n", ""))

    @requires_fleet
    def test_heartbeat_age_decisions(self):
        self.clock()
        for offset, status, age in [(-301, "STALE", "301s"), (-300, "ALIVE", "300s"),
                                    (5, "ALIVE", "0s"), (6, "STALE", "future (timestamp in future)")]:
            with self.subTest(offset=offset):
                (self.brain / "worker").write_text(str(NOW + offset), encoding="ascii")
                expected = (int(status == "STALE"), f"brain/worker {status} age:{age}\n", "")
                fleet = self.cli(FLEET, "heartbeat.py", "check")
                self.assertEqual(fleet, expected)
                self.assertEqual(self.cli(TOOLS, "heartbeat.py", "check"), fleet)

    @requires_fleet
    def test_check_fleet_registry_and_legacy_workers(self):
        self.clock()
        paths = [self.state / ".heartbeats" / "worker", self.state / ".watchdog-heartbeat",
                 self.conductor / "monitor" / ".monitor-heartbeat"]
        for path in paths:
            path.parent.mkdir(exist_ok=True)
            path.write_text(str(NOW - 301), encoding="ascii")
        expected = {"conductor3/worker STALE age:301s", "legacy/.watchdog-heartbeat STALE age:301s",
                    "legacy/.monitor-heartbeat STALE age:301s"}
        for directory in (FLEET, TOOLS):
            rc, out, err = self.cli(directory, "heartbeat.py", "check")
            self.assertEqual((rc, set(out.splitlines()), err), (1, expected, ""))

    @requires_fleet
    def test_refuse_invalid_mark(self):
        for directory in (FLEET, TOOLS):
            with self.subTest(directory=directory):
                self.seen.write_bytes(b"")
                rc, _, err = self.cli(directory, "inbox_drain.py", "mark", "2026-02-30")
                self.assertEqual(rc, 1, err)
                self.assertIn("mark refused: '2026-02-30' is not an ISO timestamp", err)
                self.assertEqual(self.seen.read_bytes(), b"")

    @requires_fleet
    def test_refuse_invalid_batch_before_writing(self):
        self.inbox.write_text(f"- [{STAMP}] seen\n- [{NEXT}] ok\n- [42] bad\n", encoding="utf-8")
        initial = (STAMP + "\n").encode()
        for directory in (FLEET, TOOLS):
            with self.subTest(directory=directory):
                self.seen.write_bytes(initial)
                rc, _, err = self.cli(directory, "inbox_drain.py", "mark-all")
                self.assertEqual(rc, 1, err)
                self.assertIn("mark-all refused:", err)
                self.assertIn("'42' is not an ISO timestamp", err)
                self.assertEqual(self.seen.read_bytes(), initial)

    @requires_fleet
    def test_mark_idempotence_and_batch(self):
        self.inbox.write_text(f"- [{STAMP}] seen\n- [{NEXT}] new\n", encoding="utf-8")
        initial = (STAMP + "\n").encode()
        for directory in (FLEET, TOOLS):
            with self.subTest(directory=directory):
                self.seen.write_bytes(initial)
                rc, _, err = self.cli(directory, "inbox_drain.py", "mark", STAMP)
                self.assertEqual(rc, 0, err)
                self.assertEqual(self.seen.read_bytes(), initial)
                rc, _, err = self.cli(directory, "inbox_drain.py", "mark-all")
                self.assertEqual(rc, 0, err)
                self.assertEqual(self.seen.read_bytes(), initial + (NEXT + os.linesep).encode())

    @requires_fleet
    def test_unreadable_inbox(self):
        self.inbox.mkdir()
        fleet = self.cli(FLEET, "inbox_drain.py", "pending")
        self.assertEqual(fleet[:2], (1, ""))
        self.assertIn(str(self.inbox), fleet[2])
        self.assertEqual(self.cli(TOOLS, "inbox_drain.py", "pending"), fleet)

    @requires_fleet
    def test_pending_modes(self):
        self.inbox.write_text(f"- [{STAMP}] old\n- [{NEXT}] new\n", encoding="utf-8")
        self.seen.write_text(STAMP + "\n", encoding="utf-8")
        for flag, output in [("--count", "1\n"), ("--full", f"[{NEXT}] new\n")]:
            with self.subTest(flag=flag):
                fleet = self.cli(FLEET, "inbox_drain.py", "pending", flag)
                self.assertEqual(fleet, (0, output, ""))
                self.assertEqual(self.cli(TOOLS, "inbox_drain.py", "pending", flag), fleet)

    @requires_fleet
    def test_default_pending_selects_the_same_messages(self):
        self.inbox.write_text(f"- [{STAMP}] old\n- [{NEXT}] new\n", encoding="utf-8")
        self.seen.write_text(STAMP + "\n", encoding="utf-8")
        for directory in (FLEET, TOOLS):
            rc, out, err = self.cli(directory, "inbox_drain.py", "pending")
            self.assertEqual(rc, 0, err)
            self.assertEqual(len(out.splitlines()), 1)
            self.assertIn(f"[{NEXT}]", out)
            self.assertNotIn(STAMP, out)

    @requires_fleet
    def test_unicode_pending_with_ascii_pipe(self):
        self.inbox.write_text(f"- [{NEXT}] codex: caf\u00e9\n", encoding="utf-8")
        self.env["PYTHONIOENCODING"] = "ascii"
        for directory in (FLEET, TOOLS):
            rc, out, err = self.cli(directory, "inbox_drain.py", "pending")
            self.assertEqual(rc, 0, err)
            self.assertIn("caf\u00e9", out)
