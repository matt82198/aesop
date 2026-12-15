"""Tests for tools/ingest_task_events.py — task-events.jsonl -> state store `task` stream.

Hermetic: every test uses a temp state dir and a temp JSONL. No test touches
~/.claude/state or the real aesop state DB.
"""
import io
import json

import concurrent.futures, os, signal, threading, time, unittest.mock as mock
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from state_store.api import StateAPI  # noqa: E402
from state_store.paths import resolve_db_path  # noqa: E402
from state_store.projections import project_agent_lifecycle  # noqa: E402
from tools import ingest_task_events as ite  # noqa: E402

SCRIPT = str(REPO_ROOT / "tools" / "ingest_task_events.py")


def _rec(agent_id, agent_type="", summary="working", ts="2026-10-15T01:00:00.000Z", sess="s1", stop_reason=None):
    return json.dumps({
        "ts": ts,
        "session_id": sess,
        "agent_id": agent_id,
        "agent_type": agent_type,
        "stop_reason": stop_reason,
        "summary": summary,
        "context_used_pct": 10,
    })


class TaskEventIngestTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.state = self.root / "state"
        self.state.mkdir()
        self.jsonl = self.root / "task-events.jsonl"
        self.cursor = self.state / "task_events.cursor.json"

    def tearDown(self):
        self._tmp.cleanup()

    def _write(self, lines, trailing_newline=True):
        body = "\n".join(lines) + ("\n" if trailing_newline else "")
        with open(self.jsonl, "a", encoding="utf-8", newline="\n") as fh:
            fh.write(body)

    def _task_events(self):
        api = StateAPI(resolve_db_path(self.state, "tracker"))
        try:
            return api.get("task")
        finally:
            api.close()

    def _ingest(self):
        return ite.ingest(self.jsonl, self.state)

    # --- events land in the store -------------------------------------------
    def test_events_land_in_task_stream(self):
        self._write([_rec("a1", "general-purpose", "lane work"), _rec("a2", "", "Reading ci.yml")])
        result = self._ingest()
        self.assertEqual(result["ingested"], 2)
        events = self._task_events()
        self.assertEqual(len(events), 2)
        payloads = [e["payload"] for e in events]
        self.assertEqual({p["agent_id"] for p in payloads}, {"a1", "a2"})
        self.assertTrue(all(p["event_id"] for p in payloads))

    def test_agent_type_recorded_on_payload(self):
        self._write([_rec("a1", "general-purpose", "lane work")])
        self._ingest()
        payload = self._task_events()[0]["payload"]
        self.assertEqual(payload["agent_type"], "general-purpose")
        self.assertEqual(payload["kind"], "agent")

    # --- idempotency ----------------------------------------------------------
    def test_rerun_is_idempotent(self):
        self._write([_rec("a1", "general-purpose"), _rec("a2", "")])
        self.assertEqual(self._ingest()["ingested"], 2)
        second = self._ingest()
        self.assertEqual(second["ingested"], 0)
        self.assertEqual(len(self._task_events()), 2)

    def test_appended_line_ingested_once(self):
        self._write([_rec("a1", "general-purpose")])
        self._ingest()
        self._write([_rec("a2", "general-purpose")])
        self.assertEqual(self._ingest()["ingested"], 1)
        self.assertEqual(self._ingest()["ingested"], 0)
        self.assertEqual(len(self._task_events()), 2)

    def test_cursor_lost_still_no_duplicates(self):
        # Simulates a crash after appends but before the cursor write: the
        # event_id dedupe must prevent a second copy of every event.
        self._write([_rec("a1", "general-purpose"), _rec("a2", "general-purpose")])
        self._ingest()
        if self.cursor.exists():
            self.cursor.unlink()
        result = self._ingest()
        self.assertEqual(result["ingested"], 0)
        self.assertEqual(len(self._task_events()), 2)

    def test_replacement_keeps_identical_first_record(self):
        x = _rec("X")
        self._write([x, _rec("Y")])
        self.assertEqual(self._ingest()["ingested"], 2)
        old_id = ite._file_id(self.jsonl)
        replacement = self.root / "next.tmp"
        replacement.write_bytes((x + "\n" + _rec("Z") + "\n").encode())
        os.replace(replacement, self.jsonl)
        self.assertNotEqual(ite._file_id(self.jsonl), old_id)

        result = self._ingest()
        self.assertEqual((result["ingested"], result["duplicates"]), (2, 0))
        rows = [e["payload"] for e in self._task_events()]
        self.assertEqual([r["agent_id"] for r in rows], ["X", "Y", "X", "Z"])
        self.assertEqual(len({r["event_id"] for r in rows}), 4)
        self.assertEqual(len(self._lifecycle_events()), 4)

    def test_same_file_id_replay_from_zero(self):
        self._write([_rec("X"), _rec("Y")])
        self.assertEqual(self._ingest()["ingested"], 2)
        cursor = json.loads(self.cursor.read_text(encoding="utf-8"))
        self.assertEqual(cursor["file_id"], ite._file_id(self.jsonl))
        cursor["offset"] = 0
        self.cursor.write_text(json.dumps(cursor), encoding="utf-8")

        result = self._ingest()
        self.assertEqual((result["ingested"], result["duplicates"]), (0, 2))
        self.assertEqual(len(self._task_events()), 2)
        self.assertEqual(len(self._lifecycle_events()), 2)

    # --- fail closed ----------------------------------------------------------
    def test_malformed_line_with_newer_data_is_quarantined_not_wedged(self):
        # A complete malformed line that has valid lines after it can never parse.
        # It is quarantined (raw + offset kept on disk), not silently skipped and
        # not held forever. The valid lines around it are ingested.
        self._write([_rec("a1", "general-purpose"), "{not json", _rec("a2", "general-purpose")])
        result = self._ingest()
        self.assertEqual(result["malformed"], 0)
        self.assertEqual(result["quarantined"], 1)
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(len(self._task_events()), 2)
        again = self._ingest()
        self.assertEqual((again["quarantined"], again["exit_code"]), (0, 0))

    def test_malformed_line_is_never_silently_skipped(self):
        # Every malformed line is recorded in the quarantine file. None vanish.
        self._write(["[]", "not even json", _rec("a1", "general-purpose")])
        result = self._ingest()
        self.assertEqual(result["quarantined"], 2)
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(len(self._task_events()), 1)
        self.assertEqual([r["raw"] for r in self._quarantine_rows()], ["[]", "not even json"])

    def test_record_missing_required_fields_is_malformed(self):
        self._write([json.dumps({"ts": "2026-10-15T01:00:00.000Z"})])
        result = self._ingest()
        self.assertEqual(result["malformed"], 1)
        self.assertEqual(result["exit_code"], 3)
        self.assertEqual(self._task_events(), [])

    def test_partial_trailing_line_is_not_consumed(self):
        self._write([_rec("a1", "general-purpose")])
        with open(self.jsonl, "a", encoding="utf-8", newline="\n") as fh:
            fh.write('{"ts":"2026-10-15T01:0')  # hook mid-write, no newline yet
        result = self._ingest()
        self.assertEqual(result["ingested"], 1)
        self.assertEqual(result["malformed"], 0)
        self.assertEqual(result["exit_code"], 0)

    def test_missing_source_is_clean_noop(self):
        # A box/CI runner without the brain's task-events hook has no source file.
        # That is "nothing to ingest", not a failure: --once must not exit non-zero.
        self.assertFalse(self.jsonl.exists())
        result = self._ingest()
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(result["ingested"], 0)
        self.assertNotIn("error", result)

    def test_truncated_jsonl_fails_closed(self):
        self._write([_rec("a1", "general-purpose"), _rec("a2", "general-purpose")])
        self._ingest()
        with open(self.jsonl, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(_rec("z9", "general-purpose") + "\n")
        result = self._ingest()
        self.assertEqual(result["exit_code"], 3)
        self.assertIn("shrank", result["error"])

    # --- internal-kind tagging ------------------------------------------------
    def test_internal_suggestion_records_tagged_internal(self):
        self._write([
            _rec("i1", "", "/mcp"),
            _rec("i2", "", "chrome is connected now, go"),
            _rec("i3", "", "The user has been frustrated and correcting the assistant's approach"),
            _rec("i4", "", "ok retry the chrome connection"),
        ])
        self._ingest()
        kinds = {e["payload"]["agent_id"]: e["payload"]["kind"] for e in self._task_events()}
        self.assertEqual(set(kinds.values()), {"internal"})

    def test_real_work_with_empty_type_stays_agent(self):
        self._write([_rec("r1", "", "Checking open() calls in power_selftest.py")])
        self._ingest()
        self.assertEqual(self._task_events()[0]["payload"]["kind"], "agent")

    def test_named_agent_type_never_internal(self):
        self._write([_rec("n1", "general-purpose", "/mcp")])
        self._ingest()
        self.assertEqual(self._task_events()[0]["payload"]["kind"], "agent")

    # --- check mode -----------------------------------------------------------
    def test_check_fails_before_ingest_and_passes_after(self):
        self._write([_rec("a1", "general-purpose")])
        self.assertNotEqual(ite.check(self.jsonl, self.state), 0)
        self._ingest()
        self.assertEqual(ite.check(self.jsonl, self.state), 0)

    def test_check_fails_on_malformed_tail(self):
        self._write([_rec("a1", "general-purpose"), "garbage"])
        self._ingest()
        self.assertEqual(ite.check(self.jsonl, self.state), 1)

    # --- heartbeat ------------------------------------------------------------
    def test_heartbeat_written_only_on_clean_run(self):
        hb = self.state / ".task-ingest-heartbeat"
        self._write([_rec("a1", "general-purpose"), "bad"])
        self._ingest()
        self.assertFalse(hb.exists())
        with open(self.jsonl, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(_rec("a1", "general-purpose") + "\n")
        self.cursor.unlink(missing_ok=True)
        self._ingest()
        self.assertTrue(hb.exists())
        self.assertTrue(hb.read_text().strip().isdigit())

    # --- torn-line recovery (glued fragment) ----------------------------------
    def _quarantine_path(self):
        return self.root / "task-events.jsonl.quarantine.jsonl"

    def _quarantine_rows(self):
        if not self._quarantine_path().exists():
            return []
        return [json.loads(l) for l in self._quarantine_path().read_text(encoding="utf-8").splitlines() if l.strip()]

    def test_glued_torn_line_does_not_wedge_ingest(self):
        # Writer died mid-record; the next record was appended with no newline,
        # so the torn fragment and the next record form ONE malformed line that
        # is followed by a valid line. Must quarantine, not hold forever.
        torn = '{"ts":"2026-10-15T01:0'
        self._write([_rec("a1", "general-purpose")])
        self._write([torn + _rec("glued", "general-purpose")])
        self._write([_rec("a3", "general-purpose")])
        hb = self.state / ".task-ingest-heartbeat"
        result = self._ingest()
        self.assertEqual(result["exit_code"], 0, result)
        self.assertEqual(result["quarantined"], 1)
        self.assertEqual(result["malformed"], 0)
        self.assertEqual({e["payload"]["agent_id"] for e in self._task_events()}, {"a1", "a3"})
        self.assertTrue(hb.exists())
        rows = self._quarantine_rows()
        self.assertEqual(len(rows), 1)
        self.assertIn(torn, rows[0]["raw"])
        self.assertIsInstance(rows[0]["offset"], int)
        self.assertTrue(rows[0]["ts"])
        # Second run is idempotent: nothing re-quarantined, nothing re-ingested.
        again = self._ingest()
        self.assertEqual((again["exit_code"], again["quarantined"], again["ingested"]), (0, 0, 0))
        self.assertEqual(len(self._quarantine_rows()), 1)

    def test_glued_torn_line_cli_exits_zero_and_writes_heartbeat(self):
        self._write([_rec("a1", "general-purpose")])
        self._write(['{"ts":"2026-10-15T01:0' + _rec("glued", "general-purpose")])
        self._write([_rec("a3", "general-purpose")])
        self.assertEqual(self._cli().returncode, 0)
        self.assertTrue((self.state / ".task-ingest-heartbeat").exists())
        self.assertEqual(self._cli("--check").returncode, 0)

    def test_newline_terminated_last_malformed_line_is_held_not_quarantined(self):
        # Slow writer case: a malformed newline-terminated line with NO newer data
        # is ambiguous -- hold it (exit 3), do not punish the writer by quarantining.
        self._write([_rec("a1", "general-purpose"), "garbage-last"])
        result = self._ingest()
        self.assertEqual(result["exit_code"], 3)
        self.assertEqual(result["quarantined"], 0)
        self.assertFalse(self._quarantine_path().exists())
        self.assertEqual(ite._read_cursor(self.cursor), len(_rec("a1", "general-purpose")) + 1)
        # Once newer data arrives, the held line is no longer last and is quarantined.
        self._write([_rec("a3", "general-purpose")])
        result = self._ingest()
        self.assertEqual((result["exit_code"], result["quarantined"], result["ingested"]), (0, 1, 1))

    def test_malformed_line_before_unterminated_tail_is_quarantined(self):
        # A partial record being written after a complete malformed line means the
        # malformed line is not the file's last line: quarantine it, hold the tail.
        self._write([_rec("a1", "general-purpose"), "garbage-mid"])
        with open(self.jsonl, "a", encoding="utf-8", newline="\n") as fh:
            fh.write('{"ts":"2026-10-15T01:0')
        result = self._ingest()
        self.assertEqual(result["exit_code"], 0, result)
        self.assertEqual(result["quarantined"], 1)
        self.assertEqual(len(self._quarantine_rows()), 1)

    def test_bounded_legacy_cursor_migration_deduplicates_later_quarantine(self):
        prefix = (_rec("first") + "\n").encode("utf-8")
        replay = prefix + b"old-bad\n"
        self.jsonl.write_bytes(replay + b"new-bad\n" + (_rec("last") + "\n").encode("utf-8"))
        self.cursor.write_text(json.dumps({"offset": len(replay)}), encoding="utf-8")
        legacy = {"offset": len(prefix), "raw": "old-bad", "error": "legacy"}
        self._quarantine_path().write_text(json.dumps(legacy) + "\n", encoding="utf-8")

        first = ite.ingest(self.jsonl, self.state, max_bytes=len(prefix))
        self.assertEqual((first["cursor"], first["quarantined"]), (len(prefix), 0))
        second = ite.ingest(self.jsonl, self.state, max_bytes=len(b"old-bad\n"))
        self.assertEqual(second["cursor"], len(replay))
        self.assertEqual(self._quarantine_rows(), [legacy])
        self.assertEqual(second["quarantined"], 0)

        self.assertEqual(self._ingest()["quarantined"], 1)
        self.assertEqual(self._ingest()["quarantined"], 0)
        self.assertEqual([row["raw"] for row in self._quarantine_rows()], ["old-bad", "new-bad"])

    def test_bounded_legacy_cursor_migration_advances_past_oversized_records(self):
        def _small(aid):
            return (json.dumps({"ts": "2026-10-15T01:00:00.000Z", "agent_id": aid}) + "\n").encode("utf-8")

        def _large(aid):
            return (json.dumps({"ts": "2026-10-15T01:00:00.000Z", "agent_id": aid, "summary": "x" * 160}) + "\n").encode("utf-8")

        cases = (
            ("oversized_first", _large("r1"), _small("r2"), _small("r3")),
            ("oversized_second", _small("r1"), _large("r2"), _small("r3")),
        )
        for name, r1, r2, r3 in cases:
            with self.subTest(case=name):
                if name == "oversized_first":
                    self.assertGreater(len(r1), 120)
                else:
                    self.assertLessEqual(len(r1), 120)
                    self.assertGreater(len(r2), 120)
                self.assertLessEqual(len(r3), 120)

                root = self.root / name
                state = root / "state"
                state.mkdir(parents=True)
                jsonl = root / "task-events.jsonl"
                cursor = state / ite.CURSOR_FILENAME
                jsonl.write_bytes(r1 + r2)

                api = StateAPI(resolve_db_path(state, "tracker"))
                try:
                    for start, _, raw, _, record in ite._scan(jsonl, 0)[0]:
                        eid = ite._event_id(raw, start)
                        api.append(ite.STREAM, ite.EVENT_TYPE, dict(record, event_id=eid, kind="agent"), ite.ACTOR)
                        ite._append_lifecycle(api, record, eid, set(), {"lifecycle": 0})
                finally:
                    api.close()
                cursor.write_text(json.dumps({"offset": len(r1) + len(r2)}), encoding="utf-8")
                with open(jsonl, "ab") as fh:
                    fh.write(r3)

                total_size = len(r1) + len(r2) + len(r3)
                cursors, total_ingested, total_dupes = [], 0, 0
                for _ in range(5):
                    res = ite.ingest(jsonl, state, max_bytes=120)
                    self.assertEqual(res["exit_code"], ite.EXIT_OK, res)
                    cursors.append(res["cursor"])
                    total_ingested += res["ingested"]
                    total_dupes += res["duplicates"]
                    if res["cursor"] == total_size:
                        break
                self.assertEqual(cursors[-1], total_size)
                self.assertGreater(cursors[0], 0)
                self.assertEqual(total_ingested, 1)
                self.assertEqual(total_dupes, 2)
                api = StateAPI(resolve_db_path(state, "tracker"))
                try:
                    self.assertEqual([e["payload"]["agent_id"] for e in api.get(ite.STREAM)], ["r1", "r2", "r3"])
                    self.assertEqual(len(api.get(ite.LIFECYCLE_STREAM)), 3)
                finally:
                    api.close()

    def test_quarantine_holds_append_lock_during_read_and_append(self):
        qp = self._quarantine_path()
        read_keys, append_rows = ite._quarantined_keys, ite._append_quarantine

        def assert_locked():
            self.assertTrue(qp.with_name(qp.name + ".append.lock").is_file())
            with self.assertRaisesRegex(OSError, "lock busy"):
                with ite._os_lock(qp.with_name(qp.name + ".append"), wait_s=0):
                    self.fail("quarantine append lock was available")

        def read(path):
            assert_locked()
            return read_keys(path)

        def append(path, rows):
            assert_locked()
            return append_rows(path, rows)

        self._write(["bad", _rec("a1", "general-purpose")])
        with mock.patch.object(ite, "_quarantined_keys", read), mock.patch.object(ite, "_append_quarantine", append):
            self.assertEqual(self._ingest()["quarantined"], 1)
        self.assertFalse(qp.with_name(qp.name + ".lock").exists())

    def test_quarantine_is_idempotent_when_cursor_is_lost(self):
        self._write(['{"ts":"2026-10-15T01:0' + _rec("glued", "general-purpose"), _rec("a3", "general-purpose")])
        self._ingest()
        self.cursor.unlink()
        result = self._ingest()
        self.assertEqual(result["quarantined"], 0)
        self.assertEqual(len(self._quarantine_rows()), 1)
        self.assertEqual(len(self._task_events()), 1)

    # --- dedupe key: identical raw lines at distinct offsets ------------------
    def test_byte_identical_lines_are_both_ingested(self):
        line = _rec("dup", "general-purpose", "same bytes")
        self._write([line, line])
        result = self._ingest()
        self.assertEqual(result["ingested"], 2)
        self.assertEqual(result["duplicates"], 0)
        self.assertEqual(len(self._task_events()), 2)

    def test_old_ids_dedupe_replay_but_not_bounded_replacement(self):
        import hashlib
        x, y = _rec("X"), _rec("Y")
        self._write([x, y])
        ids = [hashlib.sha256(b"0:" + x.encode()).hexdigest(), hashlib.sha256(y.encode()).hexdigest()]
        api = StateAPI(resolve_db_path(self.state, "tracker"))
        try:
            for line, event_id in zip((x, y), ids):
                api.append("task", "task_event", dict(json.loads(line), event_id=event_id, kind="agent"), "task_ingest")
        finally:
            api.close()
        self.cursor.write_text(json.dumps({"offset": 0, "file_id": ite._file_id(self.jsonl)}), encoding="utf-8")
        replay = self._ingest()
        self.assertEqual((replay["ingested"], replay["duplicates"]), (0, 2))
        self.assertEqual(len(self._task_events()), 2)

        replacement = self.root / "next.tmp"
        replacement.write_bytes(self.jsonl.read_bytes())
        os.replace(replacement, self.jsonl)
        first = ite.ingest(self.jsonl, self.state, max_bytes=len(x.encode()) + 1)
        self.assertEqual((first["ingested"], first["duplicates"]), (1, 0))
        second = self._ingest()
        self.assertEqual((second["ingested"], second["duplicates"]), (1, 0))
        self.assertEqual(len(self._task_events()), 4)
        self.assertEqual(len(self._lifecycle_events()), 4)

    def test_lost_cursor_after_partial_replacement_keeps_generation_boundary(self):
        import hashlib
        x, y = _rec("X"), _rec("Y")
        self._write([x, y])
        offset_y = len(x.encode("utf-8")) + 1
        ids = [
            hashlib.sha256(b"0:" + x.encode("utf-8")).hexdigest(),
            hashlib.sha256(y.encode("utf-8")).hexdigest(),
            hashlib.sha256(f"{offset_y}:".encode("ascii") + y.encode("utf-8")).hexdigest(),
        ]
        api = StateAPI(resolve_db_path(self.state, "tracker"))
        try:
            api.append("task", "task_event", dict(json.loads(x), event_id=ids[0], kind="agent"), "task_ingest")
            api.append("task", "task_event", dict(json.loads(y), event_id=ids[1], kind="agent"), "task_ingest")
            api.append("task", "task_event", dict(json.loads(y), event_id=ids[2], kind="agent"), "task_ingest")
        finally:
            api.close()
        old_fid = ite._file_id(self.jsonl)
        self.cursor.write_text(json.dumps({"offset": 0, "file_id": old_fid}), encoding="utf-8")
        replay = self._ingest()
        self.assertEqual((replay["ingested"], replay["duplicates"]), (0, 2))
        self.assertEqual(len(self._task_events()), 3)

        replacement = self.root / "next.tmp"
        replacement.write_bytes(self.jsonl.read_bytes())
        os.replace(replacement, self.jsonl)
        self.assertNotEqual(ite._file_id(self.jsonl), old_fid)

        first = ite.ingest(self.jsonl, self.state, max_bytes=len(x.encode("utf-8")) + 1)
        self.assertEqual((first["ingested"], first["duplicates"]), (1, 0))
        lifecycle_after_first = len(self._lifecycle_events())

        self.cursor.unlink()

        second = self._ingest()
        self.assertEqual((second["ingested"], second["duplicates"]), (1, 1))
        self.assertEqual(len(self._task_events()), 5)
        self.assertEqual(len(self._lifecycle_events()), lifecycle_after_first + 1)

    def test_invalid_generation_state_fails_closed(self):
        self._write([_rec("a1", "general-purpose")])
        gen_path = self.state / ite.GENERATION_FILENAME
        for bad_doc in (
            {"last_file_id": 123},
            {"last_file_id": True},
            {"generation_only_fids": "not-a-list"},
            {"generation_only_fids": None},
            {"generation_only_fids": [123]},
        ):
            with self.subTest(bad_doc=bad_doc):
                gen_path.write_text(json.dumps(bad_doc), encoding="utf-8")
                with self.assertRaises(ValueError):
                    self._ingest()

    def test_upgrade_pins_current_duplicate_ingest_after_rotation_crash_before_cursor_write(self):
        """Pin the current behavior when an upgrade replays G despite its stored offset-only IDs."""
        # F was empty at the last checkpoint. Keep its cursor while rotating to G.
        self.jsonl.touch()
        self._ingest()
        old_id = json.loads(self.cursor.read_text(encoding="utf-8"))["file_id"]
        self.jsonl.rename(self.root / "previous.jsonl")
        self._write([_rec("G1"), _rec("G2")])
        self.assertNotEqual(ite._file_id(self.jsonl), old_id)

        # The old ingester committed both streams for G, then crashed before checkpointing.
        api = StateAPI(resolve_db_path(self.state, "tracker"))
        try:
            for start, _, raw, _, record in ite._scan(self.jsonl, 0)[0]:
                event_id = ite._event_id(raw, start)
                payload = dict(record, event_id=event_id, kind="agent")
                api.append(ite.STREAM, ite.EVENT_TYPE, payload, ite.ACTOR)
                ite._append_lifecycle(api, record, event_id, set(), {"lifecycle": 0})
        finally:
            api.close()

        result = self._ingest()
        # matt82198/aesop#1667 tracks this duplicate ingest. When fixed, change the
        # expected list to ["G1", "G2"], the lifecycle count to 2 and the counters to (0, 2).
        self.assertEqual([e["payload"]["agent_id"] for e in self._task_events()], ["G1", "G2", "G1", "G2"])
        self.assertEqual(len(self._lifecycle_events()), 4)
        self.assertEqual((result["ingested"], result["duplicates"]), (2, 0))

    def test_legacy_raw_hash_rows_still_suppress_replay(self):
        # Rows written before the offset-keyed dedupe carry sha256(raw) as event_id.
        # After a lost cursor they must still prevent a duplicate append.
        import hashlib
        line = _rec("old", "general-purpose")
        self._write([line])
        api = StateAPI(resolve_db_path(self.state, "tracker"))
        try:
            api.append("task", "task_event", dict(json.loads(line), event_id=hashlib.sha256(line.encode()).hexdigest(), kind="agent", agent_type="general-purpose"), "task_ingest")
        finally:
            api.close()
        result = self._ingest()
        self.assertEqual(result["ingested"], 0)
        self.assertEqual(len(self._task_events()), 1)

    # --- agent lifecycle stream (agent_lifecycle) -----------------------------
    def _lifecycle_events(self):
        api = StateAPI(resolve_db_path(self.state, "tracker"))
        try:
            return api.get("agent_lifecycle")
        finally:
            api.close()

    def _lifecycle_agents(self):
        return {a["id"]: a for a in project_agent_lifecycle(self._lifecycle_events())["agents"]}

    def test_lane_stop_projects_agent_done(self):
        self._write([_rec("lane1", "general-purpose", "lane work", ts="2026-10-15T01:00:00.000Z")])
        self._ingest()
        agents = self._lifecycle_agents()
        self.assertEqual(set(agents), {"lane1"})
        self.assertEqual(agents["lane1"]["state"], "done")
        self.assertEqual(agents["lane1"]["transitions"], [{"state": "done", "at": "2026-10-15T01:00:00.000Z"}])
        self.assertEqual(len(self._lifecycle_events()), 1)

    def test_second_ingest_adds_zero_lifecycle_rows(self):
        self._write([_rec("lane1", "general-purpose")])
        self._ingest()
        self.cursor.unlink()  # lost cursor forces a full re-scan through the dedupe
        result = self._ingest()
        self.assertEqual(result["ingested"], 0)
        self.assertEqual(len(self._lifecycle_events()), 1)
        self.assertEqual(self._lifecycle_agents()["lane1"]["state"], "done")

    def test_error_stop_reason_projects_agent_stalled(self):
        self._write([_rec("lane2", "general-purpose", stop_reason="error")])
        self._ingest()
        self.assertEqual(self._lifecycle_agents()["lane2"]["state"], "stalled")

    def test_internal_records_emit_no_lifecycle_rows(self):
        self._write([_rec("helper", "", "/mcp")])
        self._ingest()
        self.assertEqual(self._lifecycle_events(), [])

    def test_lifecycle_row_emitted_when_task_row_already_present(self):
        # Crash between the task append and the lifecycle append leaves a task row
        # with no lifecycle row. A re-run must emit the lifecycle row exactly once.
        line = _rec("lane3", "general-purpose")
        self._write([line])
        api = StateAPI(resolve_db_path(self.state, "tracker"))
        try:
            api.append("task", "task_event", dict(json.loads(line), event_id=ite._event_id(line.encode(), 0), kind="agent"), "task_ingest")
        finally:
            api.close()
        self._ingest()
        self._ingest()
        self.assertEqual(len(self._lifecycle_events()), 1)
        self.assertEqual(self._lifecycle_agents()["lane3"]["state"], "done")

    # --- CLI exit codes -------------------------------------------------------
    def _cli(self, *extra):
        return subprocess.run(
            [sys.executable, SCRIPT, "--jsonl", str(self.jsonl), "--state-dir", str(self.state), *extra],
            capture_output=True, text=True, timeout=120,
        )

    def test_cli_exit_codes(self):
        self._write([_rec("a1", "general-purpose")])
        self.assertEqual(self._cli("--check").returncode, 1)
        self.assertEqual(self._cli().returncode, 0)
        self.assertEqual(self._cli("--check").returncode, 0)
        self._write(["broken"])
        self.assertEqual(self._cli().returncode, 3)


class TaskEventIngestLeaseLivenessTests(unittest.TestCase):
    def setUp(self): self._tmp = tempfile.TemporaryDirectory(); self.root = Path(self._tmp.name); self.state = self.root / "state"; self.state.mkdir(); self.jsonl = self.root / "task-events.jsonl"; self.jsonl.write_text("", encoding="utf-8")
    def tearDown(self): self._tmp.cleanup()
    def _run_cli(self, *extra): return subprocess.run([sys.executable, SCRIPT, "--jsonl", str(self.jsonl), "--state-dir", str(self.state), *extra], capture_output=True, encoding="utf-8", errors="replace", timeout=20)
    def _task_ids(self):
        api = StateAPI(resolve_db_path(self.state, "tracker"))
        try: return [e["payload"]["agent_id"] for e in api.get("task")]
        finally: api.close()
    def test_ingest_lock_and_file_identity_rename_vs_shrink(self):
        self.jsonl.write_bytes((_rec("a1", "general-purpose") + "\n").encode("utf-8")); seen_locks, orig_lock = [], ite._os_lock
        with mock.patch.object(ite, "_os_lock", side_effect=lambda p, *a, **kw: (seen_locks.append(Path(p).name), orig_lock(p, *a, **kw))[1]): res1 = ite.ingest(self.jsonl, self.state)
        self.assertEqual(res1["ingested"], 1); self.assertIn("task-events-ingest.ingest", seen_locks); tmp = self.root / "next.tmp"; tmp.write_bytes((_rec("a2", "general-purpose") + "\n").encode("utf-8")); os.replace(tmp, self.jsonl)
        self.assertEqual((ite.check(self.jsonl, self.state), ite.status(self.jsonl, self.state)["lag_bytes"]), (ite.EXIT_CHECK_PENDING, self.jsonl.stat().st_size)); res2 = ite.ingest(self.jsonl, self.state)
        self.assertEqual((res2["exit_code"], res2["ingested"], self._task_ids()), (ite.EXIT_OK, 1, ["a1", "a2"])); self.jsonl.write_bytes(b""); self.assertEqual(ite.ingest(self.jsonl, self.state)["exit_code"], ite.EXIT_FAIL_CLOSED)

    def test_cli_ingest_preserves_live_consumer_lease(self):
        pid = os.getpid()
        holder = ite.write_lease(self.state, self.jsonl, pid, ite.process_birth(pid))
        self.jsonl.write_text(_rec("a1", "general-purpose") + "\n", encoding="utf-8")

        run = self._run_cli()
        self.assertEqual(run.returncode, ite.EXIT_OK, run.stderr)
        self.assertEqual(self._task_ids(), ["a1"])
        self.assertEqual(ite.read_lease(self.state), holder)
        live = ite.consumer_liveness(self.jsonl, self.state)
        self.assertEqual((live["alive"], live["reason"]), (True, "armed_zero_lag"))

    def test_ingest_preserves_holder_when_birth_lookup_is_indeterminate(self):
        pid = os.getpid()
        holder = ite.write_lease(self.state, self.jsonl, pid + 1, "holder")
        with mock.patch.object(ite, "process_birth", side_effect={pid: "caller", pid + 1: None}.__getitem__):
            self.assertEqual(ite.ingest(self.jsonl, self.state)["exit_code"], ite.EXIT_OK)
        self.assertEqual(ite.read_lease(self.state), holder)
        with mock.patch.object(ite, "process_birth", side_effect=["caller", PermissionError()]):
            self.assertEqual(ite.ingest(self.jsonl, self.state)["exit_code"], ite.EXIT_OK)
        self.assertEqual(ite.read_lease(self.state), holder)

    def test_cli_liveness_errors_when_holder_birth_lookup_is_indeterminate(self):
        pid = os.getpid() + 1
        holder = ite.write_lease(self.state, self.jsonl, pid, "holder")
        for result in (None, PermissionError()):
            with self.subTest(result=result), mock.patch.object(ite, "process_birth", side_effect=[result]) as lookup:
                with mock.patch.object(sys, "stdout", new_callable=io.StringIO) as stdout:
                    code = ite.main(["--liveness", "--jsonl", str(self.jsonl), "--state-dir", str(self.state)])
                lookup.assert_called_once_with(pid)
                live = json.loads(stdout.getvalue())
                self.assertEqual((live["status"], live["reason"]), ("ERROR", "process_birth_indeterminate"))
                self.assertEqual((live["alive"], live["holder_id"]), (False, holder["holder_id"]))
                self.assertEqual(code, ite.EXIT_FAIL_CLOSED)

    def test_ingest_replaces_holder_when_birth_confirms_pid_reuse(self):
        pid = os.getpid()
        holder = ite.write_lease(self.state, self.jsonl, pid + 1, "holder")
        with mock.patch.object(ite, "process_birth", side_effect={pid: "caller", pid + 1: "new"}.__getitem__):
            self.assertEqual(ite.ingest(self.jsonl, self.state)["exit_code"], ite.EXIT_OK)
        replacement = ite.read_lease(self.state)
        self.assertEqual((replacement["pid"], replacement["birth"]), (pid, "caller"))
        self.assertEqual(replacement["generation"], holder["generation"] + 1)

    def test_cli_ingest_replaces_lease_for_reused_pid(self):
        stale = ite.write_lease(self.state, self.jsonl, os.getpid(), "previous-birth")
        self.assertEqual(ite.consumer_liveness(self.jsonl, self.state)["reason"], "process_dead")

        run = self._run_cli()
        self.assertEqual(run.returncode, ite.EXIT_OK, run.stderr)
        replacement = ite.read_lease(self.state)
        self.assertNotEqual(replacement["pid"], stale["pid"])
        self.assertNotEqual(replacement["birth"], stale["birth"])
        self.assertEqual(replacement["generation"], stale["generation"] + 1)

    def test_cli_ingest_leaves_lease_for_exited_consumer(self):
        self.jsonl.write_text(_rec("a1", "general-purpose") + "\n", encoding="utf-8")
        run = self._run_cli()
        self.assertEqual(run.returncode, ite.EXIT_OK, run.stderr)
        self.assertTrue((self.state / ite.LEASE_FILENAME).is_file())
        lease = ite.read_lease(self.state)
        self.assertEqual(lease["queue_path"], str(self.jsonl.resolve()))
        self.assertEqual(lease["generation"], 1)
        self.assertGreater(lease["expires_at"], lease["armed_at"])
        probe = self._run_cli("--liveness")
        self.assertEqual(probe.returncode, ite.EXIT_CHECK_PENDING, probe.stderr)
        live = json.loads(probe.stdout)
        self.assertEqual((live["status"], live["reason"]), ("DEAD", "process_dead"))
        self.assertEqual(live["holder_id"], lease["holder_id"])

        self.assertEqual(ite.ingest(self.jsonl, self.state)["exit_code"], ite.EXIT_OK)
        renewed = ite.read_lease(self.state)
        self.assertEqual((renewed["pid"], renewed["birth"]), (os.getpid(), ite.process_birth(os.getpid())))
        self.assertEqual(renewed["generation"], 2)
        self.assertEqual(ite.consumer_liveness(self.jsonl, self.state)["reason"], "armed_zero_lag")

    def _assert_stalled_after_renewals(self, max_bytes, status, reason):
        start = time.time()
        for elapsed in (0, 15, 30, 31):
            with mock.patch.object(ite.time, "time", return_value=start + elapsed):
                run = ite.ingest(self.jsonl, self.state, max_bytes=max_bytes)
                self.assertEqual((run["exit_code"], run["cursor"]), (ite.EXIT_OK, 0))
                self.assertEqual(ite.read_lease(self.state)["armed_at"], start + elapsed)
                live = ite.consumer_liveness(self.jsonl, self.state, sla_s=30)
                if elapsed <= 30:
                    self.assertEqual((live["alive"], live["status"]), (True, "ALIVE"))
        self.assertEqual((live["alive"], live["status"], live["reason"]), (False, status, reason))

    def test_lease_renewals_do_not_mask_oversized_record(self):
        record = (_rec("a1", "general-purpose") + "\n").encode("utf-8")
        self.jsonl.write_bytes(record)
        self._assert_stalled_after_renewals(len(record) - 1, "STALE", "lag_sla_exceeded")

    def test_lease_renewals_do_not_mask_unchanged_partial_tail(self):
        self.jsonl.write_bytes(b'{"agent_id":"a1"')
        self._assert_stalled_after_renewals(0, "ERROR", "torn_tail_stalled")

    def test_cursor_progress_refreshes_sla_with_backlog_remaining(self):
        first = (_rec("a1", "general-purpose") + "\n").encode("utf-8")
        second = (_rec("a2", "general-purpose") + "\n").encode("utf-8")
        self.jsonl.write_bytes(first + second)
        start = time.time()
        with mock.patch.object(ite.time, "time", return_value=start):
            self.assertEqual(ite.ingest(self.jsonl, self.state, max_bytes=1)["cursor"], 0)
            self.assertTrue(ite.consumer_liveness(self.jsonl, self.state, sla_s=30)["alive"])
        with mock.patch.object(ite.time, "time", return_value=start + 31):
            run = ite.ingest(self.jsonl, self.state, max_events=1)
            self.assertEqual((run["exit_code"], run["cursor"]), (ite.EXIT_OK, len(first)))
            live = ite.consumer_liveness(self.jsonl, self.state, sla_s=30)
            self.assertEqual((live["alive"], live["status"], live["lag_bytes"]), (True, "ALIVE", len(second)))

    def test_liveness_sla_missing_queue_and_queue_mismatch(self):
        self.jsonl.write_text(_rec("a1", "general-purpose") + "\n", encoding="utf-8"); r_dead = self._run_cli("--liveness"); self.assertTrue(r_dead.returncode != 0 and json.loads(r_dead.stdout)["status"] == "DEAD"); self.assertEqual(ite.ingest(self.jsonl, self.state)["ingested"], 1)
        pid, old = os.getpid(), time.time() - 120.0; ite.write_lease(self.state, self.jsonl, pid, ite.process_birth(pid), armed_at=old); live = ite.consumer_liveness(self.jsonl, self.state, sla_s=30.0); self.assertTrue(live["alive"] and live["lag_bytes"] == 0)
        q_other = self.root / "other.jsonl"; q_other.write_text("", encoding="utf-8"); self.assertEqual(ite.consumer_liveness(q_other, self.state)["reason"], "queue_mismatch"); self.jsonl.write_text(_rec("a1", "general-purpose") + "\n" + _rec("a2", "general-purpose") + "\n", encoding="utf-8")
        cur_p = self.state / ite.CURSOR_FILENAME; cur = json.loads(cur_p.read_text(encoding="utf-8")); cur["updated_at"] = old; cur_p.write_text(json.dumps(cur), encoding="utf-8"); self.assertEqual(ite.consumer_liveness(self.jsonl, self.state, sla_s=30.0)["reason"], "draining_within_sla")
        (self.state / "task-events-ingest.backlog.json").unlink(missing_ok=True); os.utime(self.jsonl, (old, old)); stale = ite.consumer_liveness(self.jsonl, self.state, sla_s=30.0); self.assertEqual((stale["alive"], stale["status"]), (False, "STALE"))
        self.jsonl.unlink(); missing = ite.consumer_liveness(self.jsonl, self.state, sla_s=30.0); self.assertEqual((missing["alive"], missing["status"], missing["reason"]), (False, "ERROR", "cursor_past_eof")); qdir = self.root / "qdir"; qdir.mkdir(); self.assertEqual(ite.consumer_liveness(qdir, self.state)["status"], "ERROR")
    def test_ps_lstart_requests_separate_columns_and_returns_start_time(self):
        start = "Mon Dec  7 09:08:07 2026"
        result = subprocess.CompletedProcess([], 0, stdout=f"Ss+    {start}\n")
        with mock.patch.object(ite.subprocess, "run", return_value=result) as run:
            self.assertEqual(ite._ps_lstart(42), start)
        self.assertEqual(run.call_args.args[0], ["ps", "-p", "42", "-o", "stat=", "-o", "lstart="])

    def test_ps_lstart_rejects_missing_or_invalid_start_time(self):
        for output in (",lstart=\nSs\n", "Ss\n", "STAT STARTED\n", "S unknown\n",
                       "S Mon Feb 30 09:08:07 2026\n", "Z+ Mon Dec  7 09:08:07 2026\n"):
            with self.subTest(output=output):
                result = subprocess.CompletedProcess([], 0, stdout=output)
                with mock.patch.object(ite.subprocess, "run", return_value=result):
                    self.assertIsNone(ite._ps_lstart(42))

    def test_birth_macos_terminate_bounds_and_mutually_exclusive_cli(self):
        proc, tail = self.root / "proc", " ".join(["0"] * 18 + ["88888", "0"])
        for pid_s, st in (("42", "Z"), ("43", "S")): (proc / pid_s).mkdir(parents=True); (proc / pid_s / "stat").write_text(f"{pid_s} (py) {st} {tail}\n", encoding="utf-8")
        with mock.patch.object(ite, "_PROC_ROOT", proc), mock.patch.object(ite, "_ps_lstart", return_value=None): self.assertEqual((ite._unix_process_birth(42), ite._unix_process_birth(43), ite._unix_process_birth(44)), (None, "88888", None))
        self.assertFalse(ite.terminate_verified(os.getpid(), f"posix:{os.getpid()}")); killed, pidfd_sent, closed_fds = [], [], []
        with mock.patch.object(os, "name", "posix"), mock.patch.object(ite, "_unix_process_birth", return_value="b99"), mock.patch.object(os, "kill", side_effect=lambda p, s: killed.append((p, s))), mock.patch.object(os, "pidfd_open", None, create=True): self.assertFalse(ite.terminate_verified(99999, "b99")); self.assertEqual(killed, [])
        with mock.patch.object(os, "name", "posix"), mock.patch.object(ite, "_unix_process_birth", return_value="b99"), mock.patch.object(os, "pidfd_open", return_value=77, create=True), mock.patch.object(signal, "pidfd_send_signal", side_effect=lambda fd, s: pidfd_sent.append((fd, s)), create=True), mock.patch.object(os, "close", side_effect=lambda fd: closed_fds.append(fd)): self.assertEqual((ite.terminate_verified(99999, "b99"), ite.terminate_verified(99999, "wrong")), (True, False))
        big = (_rec("b1", "general-purpose") + "\n") * 800; self.jsonl.write_bytes((big + '{"partial').encode("utf-8")); self.assertEqual((pidfd_sent, closed_fds, ite._complete_bytes(self.jsonl), self._run_cli("--liveness", "--check").returncode), ([(77, getattr(signal, "SIGKILL", 9))], [77, 77], len(big.encode("utf-8")), 2))
    def test_rotation_single_fd_quarantine_file_id_lease_lock_and_noprogress_sla(self):
        self.jsonl.write_bytes(b"bad1\n" + (_rec("q1", "general-purpose") + "\n").encode("utf-8")); orig_open, q_opens = open, []
        with mock.patch("builtins.open", side_effect=lambda p, *a, **kw: (q_opens.append(1) if Path(p) == self.jsonl else None, orig_open(p, *a, **kw))[1]): r1 = ite.ingest(self.jsonl, self.state)
        self.assertEqual((r1["exit_code"], r1["quarantined"], r1["ingested"], len(q_opens)), (ite.EXIT_OK, 1, 1, 1)); tmp = self.root / "rot2.tmp"; tmp.write_bytes(b"bad2\n" + (_rec("q2", "general-purpose") + "\n").encode("utf-8")); os.replace(tmp, self.jsonl)
        r2 = ite.ingest(self.jsonl, self.state); qrows = [json.loads(ln) for ln in ite._quarantine_path(self.jsonl).read_text(encoding="utf-8").splitlines() if ln.strip()]; self.assertTrue((r2["exit_code"], r2["quarantined"], r2["ingested"]) == (ite.EXIT_OK, 1, 1) and len(qrows) == 2 and all(row.get("file_id") for row in qrows)); lease_locks, orig_lock = [], ite._os_lock
        self.assertEqual(ite.read_lease(self.state)["generation"], 1)
        # Start the concurrent writers on a fresh lease, independent of the two ingests.
        lease_state = self.root / "concurrent-leases"
        with mock.patch.object(ite, "_os_lock", side_effect=lambda p, *a, **kw: (lease_locks.append(Path(p).name), orig_lock(p, *a, **kw))[1]), concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool: gens = [f.result()["generation"] for f in [pool.submit(ite.write_lease, lease_state, self.jsonl, 1000 + i, f"b{i}") for i in range(4)]]
        self.assertEqual(sorted(gens), [1, 2, 3, 4]); self.assertIn(ite.LEASE_FILENAME, lease_locks); pid, old = os.getpid(), time.time() - 120.0; ite.write_lease(self.state, self.jsonl, pid, ite.process_birth(pid), armed_at=old)
        with open(self.jsonl, "ab") as fh: fh.write(b"broken-tail\n")
        os.utime(self.jsonl, (old, old)); cur_p = self.state / ite.CURSOR_FILENAME; c0 = json.loads(cur_p.read_text(encoding="utf-8")); c0["updated_at"] = old; cur_p.write_text(json.dumps(c0), encoding="utf-8"); os.utime(cur_p, (old, old)); self.assertEqual((ite.ingest(self.jsonl, self.state)["exit_code"], ite.ingest(self.jsonl, self.state)["exit_code"]), (ite.EXIT_FAIL_CLOSED, ite.EXIT_FAIL_CLOSED))
        live = ite.consumer_liveness(self.jsonl, self.state, sla_s=30.0); self.assertEqual((live["alive"], live["status"], live["reason"]), (False, "STALE", "lag_sla_exceeded"))
        for bad_off in (None, "", [], {}, True, -10, 12.9):
            with self.assertRaises(ValueError): ite._effective_offset_for_fid({"offset": bad_off}, None)
        self.assertEqual(ite._effective_offset_for_fid({}, None), 0); lp = self.state / ite.LEASE_FILENAME; base_lease = ite.write_lease(self.state, self.jsonl, pid, ite.process_birth(pid), armed_at=old)
        for bad_qp in (123, {"bad": 1}, "", None, "bad\x00path"):
            lp.write_text(json.dumps({**base_lease, "queue_path": bad_qp}), encoding="utf-8"); r = ite.consumer_liveness(self.jsonl, self.state, sla_s=30.0); self.assertEqual((r["status"], r["reason"]), ("ERROR", "invalid_lease:queue_path"))
        lp.write_text(json.dumps(base_lease), encoding="utf-8"); bp = self.state / "task-events-ingest.backlog.json"
        for bad_ts in (True, "bad", None, -1, float("inf"), float("nan")):
            bp.write_text(json.dumps({"key": "k", "pending_since": bad_ts}), encoding="utf-8"); self.assertEqual(ite.consumer_liveness(self.jsonl, self.state, sla_s=30.0)["status"], "ERROR")
            bp.unlink(missing_ok=True); lp.write_text(json.dumps({**base_lease, "armed_at": bad_ts}), encoding="utf-8"); self.assertEqual(ite.consumer_liveness(self.jsonl, self.state, sla_s=30.0)["status"], "ERROR")
            lp.write_text(json.dumps(base_lease), encoding="utf-8"); cur_p.write_text(json.dumps({**c0, "updated_at": bad_ts}), encoding="utf-8"); self.assertEqual(ite.consumer_liveness(self.jsonl, self.state, sla_s=30.0)["status"], "ERROR")
        cur_p.write_text(json.dumps(c0), encoding="utf-8"); self.jsonl.write_bytes(b"ok\n" + b"incomplete-tail-bytes-longer"); cur_p.write_text(json.dumps({"offset": 10, "file_id": ite._file_id(self.jsonl), "updated_at": old}), encoding="utf-8")
        r_part = ite.consumer_liveness(self.jsonl, self.state, sla_s=30.0); self.assertEqual((r_part["status"], r_part["lag_bytes"], r_part["reason"]), ("ERROR", None, "cursor_past_eof"))
        with mock.patch.object(ite, "_file_id", side_effect=AssertionError("extra _file_id")): self.assertEqual(ite.consumer_liveness(self.jsonl, self.state, sla_s=30.0)["reason"], "cursor_past_eof")
        pbad = self.root / "proc_bad"; (pbad / "91").mkdir(parents=True); (pbad / "92").mkdir(parents=True); (pbad / "91" / "stat").write_bytes(b"91 (\xff) S " + b"0 " * 18 + b"77777 0\n"); (pbad / "92" / "stat").write_text("92 truncated", encoding="utf-8")
        with mock.patch.object(ite, "_PROC_ROOT", pbad): self.assertEqual((ite._unix_process_birth(91), ite._unix_process_birth(92)), ("77777", None))
        if os.name == "nt": self.assertEqual(ite._win_k32().OpenProcess.restype, ite.ctypes.wintypes.HANDLE)
        qleg = self.root / "leg.jsonl"; qleg.write_bytes(b"bad1\n" + (_rec("l1", "general-purpose") + "\n").encode("utf-8")); ite._quarantine_path(qleg).write_text(json.dumps({"offset": 0, "error": "legacy"}) + "\n", encoding="utf-8"); sleg = self.root / "sleg"; sleg.mkdir(); (sleg / ite.CURSOR_FILENAME).write_text(json.dumps({"offset": 0, "file_id": "other:1"}), encoding="utf-8"); self.assertEqual(ite.ingest(qleg, sleg)["quarantined"], 1)
        ql2, sl2 = self.root / "leg2.jsonl", self.root / "sl2"; sl2.mkdir(); ql2.write_bytes((_rec("u1", "general-purpose") + "\n" + _rec("u2", "general-purpose") + "\n").encode("utf-8")); self.assertEqual(ite.ingest(ql2, sl2)["ingested"], 2); cp2 = sl2 / ite.CURSOR_FILENAME; d2 = json.loads(cp2.read_text(encoding="utf-8")); d2.pop("file_id", None); cp2.write_text(json.dumps(d2), encoding="utf-8")
        t2 = self.root / "rep.tmp"; t2.write_bytes((_rec("u1", "general-purpose") + "\n" + _rec("u3", "general-purpose") + "\n").encode("utf-8")); os.replace(t2, ql2); ite.write_lease(sl2, ql2, pid, ite.process_birth(pid)); self.assertEqual((ite.consumer_liveness(ql2, sl2)["lag_bytes"], ite.ingest(ql2, sl2)["ingested"], json.loads(cp2.read_text(encoding="utf-8")).get("file_id"), ite.consumer_liveness(ql2, sl2)["lag_bytes"]), (ql2.stat().st_size, 2, ite._file_id(ql2), 0))
        for bad_fid in (123, True, [], {}):
            with self.assertRaises(ValueError): ite._effective_offset_for_fid({"offset": 0, "file_id": bad_fid}, "1:2")
        lp2, bl2 = sl2 / ite.LEASE_FILENAME, ite.write_lease(sl2, ql2, pid, ite.process_birth(pid), armed_at=time.time() - 14401.0)
        rexp = ite.consumer_liveness(ql2, sl2); self.assertEqual((rexp["alive"], rexp["status"], rexp["reason"]), (False, "DEAD", "lease_expired"))
        lp2.write_text(json.dumps({k: v for k, v in bl2.items() if k != "expires_at"}), encoding="utf-8"); self.assertEqual(ite.consumer_liveness(ql2, sl2)["reason"], "invalid_lease:expires_at")
        for be in (None, "bad", -1, True): lp2.write_text(json.dumps({**bl2, "expires_at": be}), encoding="utf-8"); self.assertEqual(ite.consumer_liveness(ql2, sl2)["reason"], "invalid_lease:expires_at")
        now_t = time.time(); fut, sk = now_t + 120.0, now_t + 1.0; bl_ok = ite.write_lease(sl2, ql2, pid, ite.process_birth(pid), armed_at=old); c_ok = {**json.loads(cp2.read_text(encoding="utf-8")), "updated_at": old}
        lp2.write_text(json.dumps({**bl_ok, "armed_at": fut}), encoding="utf-8"); self.assertEqual(ite.consumer_liveness(ql2, sl2)["status"], "ERROR"); lp2.write_text(json.dumps(bl_ok), encoding="utf-8"); cp2.write_text(json.dumps({**c_ok, "updated_at": fut}), encoding="utf-8"); self.assertEqual(ite.consumer_liveness(ql2, sl2)["status"], "ERROR")
        lp2.write_text(json.dumps({**bl_ok, "armed_at": sk}), encoding="utf-8"); cp2.write_text(json.dumps({**c_ok, "updated_at": sk}), encoding="utf-8"); self.assertEqual(ite.consumer_liveness(ql2, sl2)["status"], "ALIVE"); lp2.write_text(json.dumps(bl_ok), encoding="utf-8"); cp2.write_text(json.dumps(c_ok), encoding="utf-8"); bp2 = sl2 / "task-events-ingest.backlog.json"
        with open(ql2, "a", encoding="utf-8") as fh: fh.write(_rec("u4", "general-purpose") + "\n")
        os.utime(ql2, (old, old)); self.assertEqual(ite.consumer_liveness(ql2, sl2)["status"], "STALE"); b02 = json.loads(bp2.read_text(encoding="utf-8"))
        bp2.write_text(json.dumps({**b02, "pending_since": fut}), encoding="utf-8"); self.assertEqual(ite.consumer_liveness(ql2, sl2)["status"], "ERROR")
        bp2.write_text(json.dumps({**b02, "pending_since": sk}), encoding="utf-8"); self.assertEqual(ite.consumer_liveness(ql2, sl2)["status"], "ALIVE")
        ql3, sl3 = self.root / "leg3.jsonl", self.root / "sl3"; sl3.mkdir(); vrec = (_rec("l3", "general-purpose") + "\n").encode("utf-8"); leg_qrow = json.dumps({"offset": 0, "raw": "old-bad", "error": "bad"}) + "\n"
        ql3.write_bytes(b"new-bad\n" + vrec); (sl3 / ite.CURSOR_FILENAME).write_text(json.dumps({"offset": 0}), encoding="utf-8"); ite._quarantine_path(ql3).write_text(leg_qrow, encoding="utf-8"); self.assertEqual((ite.ingest(ql3, sl3)["quarantined"], ite._quarantine_count(ite._quarantine_path(ql3))), (1, 2))
        ql3.write_bytes(b"old-bad\n" + vrec); (sl3 / ite.CURSOR_FILENAME).write_text(json.dumps({"offset": 0}), encoding="utf-8"); ite._quarantine_path(ql3).write_text(leg_qrow, encoding="utf-8"); self.assertEqual(ite.ingest(ql3, sl3)["quarantined"], 0)
        qj, sa, sb = self.root / "shared.jsonl", self.root / "sa", self.root / "sb"; qj.write_bytes(b"bad1\n" + (_rec("s1", "general-purpose") + "\n").encode("utf-8"))
        qp, orig_qk, locks, bar = ite._quarantine_path(qj), ite._quarantined_keys, [], threading.Barrier(2)
        with mock.patch.object(ite, "_os_lock", side_effect=lambda p, *a, **kw: (locks.append(Path(p).name), orig_lock(p, *a, **kw))[1]), mock.patch.object(ite, "_quarantined_keys", side_effect=lambda p: (time.sleep(0.1), orig_qk(p))[1]), concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            res = [f.result() for f in [pool.submit(lambda s: (bar.wait(), ite.ingest(qj, s))[1], d) for d in (sa, sb)]]
        self.assertEqual((sum(r["quarantined"] for r in res), ite._quarantine_count(qp), locks.count(qp.name)), (1, 1, 2))
    def test_corrupt_quarantine_fails_closed_on_valid_batch(self):
        for tag, payload in (("valid_only", _rec("v1", "general-purpose") + "\n"), ("valid_and_malformed", "bad1\n" + _rec("v2", "general-purpose") + "\n")):
            with self.subTest(case=tag):
                jl, st = self.root / f"corrupt_{tag}.jsonl", self.root / f"state_{tag}"; st.mkdir(); jl.write_text(payload, encoding="utf-8"); ite._quarantine_path(jl).write_text("{torn\n", encoding="utf-8")
                with self.assertRaises(json.JSONDecodeError): ite.ingest(jl, st)
                api = StateAPI(resolve_db_path(st, "tracker"))
                try: self.assertEqual((ite._read_cursor(st / ite.CURSOR_FILENAME), api.get(ite.STREAM), api.get(ite.LIFECYCLE_STREAM)), (0, [], []))
                finally: api.close()
        self.jsonl.write_text(_rec("v1", "general-purpose") + "\n", encoding="utf-8"); ite._quarantine_path(self.jsonl).write_text("{torn\n", encoding="utf-8"); self.assertEqual(self._run_cli().returncode, ite.EXIT_FAIL_CLOSED)
    def test_valid_batch_without_quarantine_skips_quarantine_lock_sidecar(self):
        raw = (_rec("ro1", "general-purpose") + "\n").encode("utf-8"); self.jsonl.write_bytes(raw); qp, orig_lock = ite._quarantine_path(self.jsonl), ite._os_lock
        with mock.patch.object(ite, "_os_lock", side_effect=lambda p, *a, **kw: (_ for _ in ()).throw(PermissionError("read-only source dir")) if Path(p) == qp else orig_lock(p, *a, **kw)): res = ite.ingest(self.jsonl, self.state)
        self.assertEqual((res["exit_code"], res["ingested"], res["quarantined"], ite._read_cursor(self.state / ite.CURSOR_FILENAME), list(self.root.glob("*.lock"))), (ite.EXIT_OK, 1, 0, len(raw), []))

    def test_liveness_fails_closed_when_queue_missing_with_absent_or_zero_cursor(self):
        pid = os.getpid()
        holder = ite.write_lease(self.state, self.jsonl, pid, ite.process_birth(pid))
        self.jsonl.unlink()
        cur_p = self.state / ite.CURSOR_FILENAME
        bp = self.state / "task-events-ingest.backlog.json"
        for case, cursor_doc in (("absent_cursor", None), ("zero_offset_cursor", {"offset": 0})):
            with self.subTest(case=case):
                if cursor_doc is None:
                    cur_p.unlink(missing_ok=True)
                else:
                    cur_p.write_text(json.dumps(cursor_doc), encoding="utf-8")
                bp.write_text(json.dumps({"key": "existing", "pending_since": time.time()}), encoding="utf-8")
                live = ite.consumer_liveness(self.jsonl, self.state)
                self.assertEqual(
                    (live["alive"], live["status"], live["reason"], live["lag_bytes"], live["pid"], live["holder_id"]),
                    (False, "ERROR", "queue_missing", None, pid, holder["holder_id"]),
                )
                self.assertTrue(bp.is_file())
                probe = self._run_cli("--liveness")
                self.assertEqual(probe.returncode, ite.EXIT_FAIL_CLOSED, probe.stderr)
                cli_live = json.loads(probe.stdout)
                self.assertEqual(
                    (cli_live["alive"], cli_live["status"], cli_live["reason"], cli_live["lag_bytes"]),
                    (False, "ERROR", "queue_missing", None),
                )
                self.assertTrue(bp.is_file())


if __name__ == "__main__":
    unittest.main()
