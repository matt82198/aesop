"""Behavioural tests for the per-project event store core (tools/event_store/)."""
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
PKG_PARENT = REPO / "tools"
if str(PKG_PARENT) not in sys.path:
    sys.path.insert(0, str(PKG_PARENT))

from event_store.store import Store, StoreError  # noqa: E402

CLI = REPO / "tools" / "event_store" / "cli.py"


def sha(b):
    return hashlib.sha256(b).hexdigest()


def make_store(root, project, schema=2):
    root = Path(root)
    (root / "events").mkdir(parents=True, exist_ok=True)
    (root / "store.json").write_text(
        json.dumps({"project": project, "schema": schema}), encoding="utf-8")
    return root


def registry_for(tmp):
    stores = {}
    goals = {"aesop": ["G0", "G1"], "keyrun": ["G2"], "psinasty": ["G3"], "brain": []}
    for name, g in goals.items():
        p = make_store(Path(tmp) / ("s-" + name), name)
        stores[name] = {"path": str(p), "goals": g}
    reg = {"tool": str(REPO), "stores": stores, "frozen": {"log": str(Path(tmp) / "frozen")}}
    rp = Path(tmp) / "event-stores.json"
    rp.write_text(json.dumps(reg), encoding="utf-8")
    return rp, stores


def run_cli(reg, *args):
    env = dict(os.environ)
    env["EVENT_STORES_REGISTRY"] = str(reg)
    return subprocess.run(
        [sys.executable, "-I", str(CLI), *args], env=env,
        capture_output=True, encoding="utf-8", errors="replace")


def count_events(store_path):
    n = 0
    for f in (Path(store_path) / "events").glob("*.jsonl"):
        n += len([x for x in f.read_text(encoding="utf-8").split("\n") if x])
    return n


class StoreChainTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.tmp = self._td.name

    def test_a_v2_chains_across_day_files(self):
        root = make_store(Path(self.tmp) / "st", "keyrun")
        s = Store(root)
        s.append("note", "o", "one", ts="2026-10-01T10:00:00Z")
        s.append("note", "o", "two", ts="2026-10-01T11:00:00Z")
        s.append("note", "o", "three", ts="2026-10-02T09:00:00Z")
        d1 = (root / "events" / "2026-10-01.jsonl").read_bytes()
        d2 = (root / "events" / "2026-10-02.jsonl").read_bytes()
        last1 = [x for x in d1.split(b"\n") if x][-1]
        first2 = json.loads([x for x in d2.split(b"\n") if x][0])
        self.assertEqual(first2["prev"], sha(last1))
        self.assertEqual(first2["seq"], 3)
        self.assertEqual(first2["v"], 2)
        self.assertEqual(s.verify(), [])
        self.assertTrue(d2.endswith(b"\n"))

    def test_b_deleting_first_day_fails_verify(self):
        root = make_store(Path(self.tmp) / "st", "keyrun")
        s = Store(root)
        s.append("note", "o", "one", ts="2026-10-01T10:00:00Z")
        s.append("note", "o", "two", ts="2026-10-02T10:00:00Z")
        self.assertEqual(s.verify(), [])
        (root / "events" / "2026-10-01.jsonl").unlink()
        self.assertTrue(Store(root).verify())

    def test_c_v1_fixture_verifies_under_v1_rules(self):
        root = make_store(Path(self.tmp) / "v1", "frozen", schema=1)
        seq = 0
        for day in ("2026-09-01", "2026-09-02"):
            prev = ""
            lines = []
            for i in range(2):
                seq += 1
                ev = {"ts": day + "T0%d:00:00Z" % i, "seq": seq, "kind": "note",
                      "actor": "a", "session": "s", "text": "t", "refs": {}, "prev": prev}
                line = json.dumps(ev, sort_keys=True).encode("utf-8")
                prev = sha(line)
                lines.append(line)
            (root / "events" / (day + ".jsonl")).write_bytes(b"\n".join(lines) + b"\n")
        self.assertEqual(Store(root).verify(), [])
        # v1 tamper inside a day is still caught
        p = root / "events" / "2026-09-01.jsonl"
        p.write_bytes(p.read_bytes().replace(b'"t"', b'"x"', 1))
        self.assertTrue(Store(root).verify())


class CliTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.tmp = self._td.name
        self.reg, self.stores = registry_for(self.tmp)

    def total(self):
        return sum(count_events(v["path"]) for v in self.stores.values())

    def test_d_no_project_no_goal_exits_2(self):
        r = run_cli(self.reg, "append", "--kind", "note", "--actor", "o", "--text", "x")
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertEqual(self.total(), 0)

    def test_e_goal_ref_resolves_project(self):
        r = run_cli(self.reg, "append", "--kind", "note", "--actor", "o", "--text", "x",
                    "--ref", "goal=G2")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(count_events(self.stores["keyrun"]["path"]), 1)
        r = run_cli(self.reg, "append", "--kind", "note", "--actor", "o", "--text", "y",
                    "--ref", "goal=G2.1")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(count_events(self.stores["keyrun"]["path"]), 2)
        self.assertEqual(count_events(self.stores["aesop"]["path"]), 0)

    def test_f_store_project_mismatch_refused(self):
        make_store(self.stores["keyrun"]["path"], "psinasty")
        r = run_cli(self.reg, "append", "--project", "keyrun", "--kind", "note",
                    "--actor", "o", "--text", "x")
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertEqual(self.total(), 0)

    def test_g_repo_encoded_ref_key_refused(self):
        r = run_cli(self.reg, "append", "--project", "keyrun", "--kind", "note",
                    "--actor", "o", "--text", "x", "--ref", "keyrun_pr_606=1")
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertIn("--project", r.stderr)
        self.assertIn("pr=", r.stderr)
        self.assertEqual(self.total(), 0)

    def test_h_ruling_without_goal_refused(self):
        r = run_cli(self.reg, "append", "--project", "keyrun", "--kind", "ruling",
                    "--actor", "o", "--text", "x")
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertEqual(self.total(), 0)

    def test_append_commits_in_git_store(self):
        path = Path(self.stores["keyrun"]["path"])
        for cmd in (["init", "-q"], ["config", "user.name", "t"],
                    ["config", "user.email", "t@example.com"]):
            subprocess.run(["git", "-C", str(path), *cmd], check=True)
        r = run_cli(self.reg, "append", "--project", "keyrun", "--kind", "note",
                    "--actor", "o", "--text", "x")
        self.assertEqual(r.returncode, 0, r.stderr)
        out = subprocess.run(["git", "-C", str(path), "log", "--oneline"],
                             capture_output=True, encoding="utf-8", errors="replace")
        self.assertEqual(len(out.stdout.strip().splitlines()), 1)


def write_v1_days(root):
    """Two conductor3 v1 day files (no 'v' key, chain restarts per file), no store.json."""
    (root / "events").mkdir(parents=True, exist_ok=True)
    seq = 0
    for day in ("2026-09-01", "2026-09-02"):
        prev, lines = "", []
        for i in range(2):
            seq += 1
            ev = {"ts": day + "T0%d:00:00Z" % i, "seq": seq, "kind": "note",
                  "actor": "a", "session": "s", "text": "t", "refs": {}, "prev": prev}
            line = json.dumps(ev, sort_keys=True).encode("utf-8")
            prev = sha(line)
            lines.append(line)
        (root / "events" / (day + ".jsonl")).write_bytes(b"\n".join(lines) + b"\n")
    return root


class V1NoStoreJsonTests(unittest.TestCase):
    """A v1 log directory (day files, no store.json) opens read-only as schema 1."""

    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.tmp = self._td.name

    def test_l_v1_day_files_without_store_json_open_read_only(self):
        root = write_v1_days(Path(self.tmp) / "events-log")
        s = Store(root)
        self.assertEqual(s.schema, 1)
        self.assertEqual(len(s.load()), 4)
        self.assertEqual(s.verify(), [])

    def test_m_v1_tamper_without_store_json_still_caught(self):
        root = write_v1_days(Path(self.tmp) / "events-log")
        p = root / "events" / "2026-09-01.jsonl"
        p.write_bytes(p.read_bytes().replace(b'"t"', b'"x"', 1))
        self.assertTrue(Store(root).verify())

    def test_n_v1_without_store_json_refuses_append_and_writes_nothing(self):
        root = write_v1_days(Path(self.tmp) / "events-log")
        before = {f.name: f.read_bytes() for f in (root / "events").iterdir()}
        with self.assertRaises(StoreError) as cm:
            Store(root).append("note", "o", "x")
        self.assertIn("store.json", str(cm.exception))
        self.assertFalse((root / "store.json").exists())
        after = {f.name: f.read_bytes() for f in (root / "events").iterdir()}
        self.assertEqual(before, after)

    def test_o_v2_day_files_without_store_json_still_refused(self):
        root = Path(self.tmp) / "v2"
        (root / "events").mkdir(parents=True)
        ev = {"v": 2, "ts": "2026-10-01T10:00:00Z", "seq": 1, "kind": "note", "actor": "o",
              "session": "", "text": "x", "refs": {}, "prev": ""}
        (root / "events" / "2026-10-01.jsonl").write_bytes(encode_line(ev))
        with self.assertRaises(StoreError):
            Store(root)

    def test_p_empty_dir_without_store_json_still_refused(self):
        root = Path(self.tmp) / "empty"
        root.mkdir()
        with self.assertRaises(StoreError):
            Store(root)

    def test_q_cli_verify_v1_dir_without_store_json(self):
        root = write_v1_days(Path(self.tmp) / "events-log")
        reg, _ = registry_for(self.tmp)
        r = run_cli(reg, "verify", "--path", str(root))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("verify: 0 problem(s)", r.stdout)

    def test_r_last_line_text_edit_fails_verify(self):
        # RED on origin/main: verify checks each line's prev against its predecessor only,
        # so the final line's own text is covered by no hash and an edit goes unreported.
        root = make_store(Path(self.tmp) / "st", "keyrun")
        s = Store(root)
        s.append("note", "o", "one", ts="2026-10-01T10:00:00Z")
        s.append("note", "o", "two", ts="2026-10-01T11:00:00Z")
        s.append("note", "o", "three", ts="2026-10-01T12:00:00Z")
        self.assertEqual(s.verify(), [])
        day = root / "events" / "2026-10-01.jsonl"
        lines = [x for x in day.read_bytes().split(b"\n") if x]
        self.assertIn(b'"text":"three"', lines[-1])
        lines[-1] = lines[-1].replace(b'"text":"three"', b'"text":"tampered"')
        json.loads(lines[-1].decode("utf-8"))  # still valid JSON
        day.write_bytes(b"\n".join(lines) + b"\n")
        self.assertTrue(Store(root).verify(),
                        "verify reported 0 problems after the last line was edited")


def _v1_day(root, day, seqs, prev_start=""):
    """Write one v1 day file. Each event gets the given seq; prev is rebuilt over the
    written line order so only the seq check can reject a bad order or number."""
    prev, lines = prev_start, []
    for i, s in enumerate(seqs):
        ev = {"ts": day + "T%02d:00:00Z" % i, "seq": s, "kind": "note",
              "actor": "a", "session": "s", "text": "t%d" % s, "refs": {}, "prev": prev}
        line = json.dumps(ev, sort_keys=True).encode("utf-8")
        prev = sha(line)
        lines.append(line)
    (root / "events" / (day + ".jsonl")).write_bytes(b"\n".join(lines) + b"\n")


class V1PerFileSeqTests(unittest.TestCase):
    """Real v1 logs restart seq at 1 in every day file (README: seq is the 1-based line
    number in the day file). verify must accept that and still reject real damage."""

    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.tmp = self._td.name

    def _root(self):
        root = Path(self.tmp) / "events-log"
        (root / "events").mkdir(parents=True)
        return root

    def test_s_v1_seq_restarting_per_file_verifies(self):
        # RED on origin/main: verify carries last_seq across day files, so the first
        # line of 2026-09-02 (seq 1) reads as "not increasing" after seq 3.
        root = self._root()
        _v1_day(root, "2026-09-01", [1, 2, 3])
        _v1_day(root, "2026-09-02", [1, 2])
        self.assertEqual(Store(root).verify(), [])

    def test_t_v1_broken_prev_link_across_files_fails(self):
        root = self._root()
        _v1_day(root, "2026-09-01", [1, 2])
        _v1_day(root, "2026-09-02", [1, 2], prev_start="0" * 64)
        self.assertTrue(Store(root).verify())

    def test_u_v1_seq_gap_within_file_fails(self):
        # Not caught on origin/main: 1 then 3 is still increasing.
        root = self._root()
        _v1_day(root, "2026-09-01", [1, 3])
        self.assertTrue(Store(root).verify())

    def test_v_v1_duplicate_seq_within_file_fails(self):
        root = self._root()
        _v1_day(root, "2026-09-01", [1, 1])
        self.assertTrue(Store(root).verify())

    def test_w_v1_reordered_lines_within_file_fail(self):
        root = self._root()
        _v1_day(root, "2026-09-01", [1, 3, 2])
        self.assertTrue(Store(root).verify())

    def test_x_v1_swapped_day_files_fail(self):
        # RED on bf78d3dc: prev and seq restart per file, so swapping two valid day files
        # still verifies. The ts date of each event must match its file name.
        root = self._root()
        _v1_day(root, "2026-09-01", [1, 2])
        _v1_day(root, "2026-09-02", [1, 2])
        a = root / "events" / "2026-09-01.jsonl"
        b = root / "events" / "2026-09-02.jsonl"
        a_bytes, b_bytes = a.read_bytes(), b.read_bytes()
        a.write_bytes(b_bytes)
        b.write_bytes(a_bytes)
        self.assertTrue(Store(root).verify())

    def test_y_v1_event_with_other_day_ts_fails(self):
        # RED on bf78d3dc: an event dated 2026-09-02 inside the 2026-09-01 file verifies.
        root = self._root()
        _v1_day(root, "2026-09-01", [1, 2])
        _v1_day(root, "2026-09-02", [1, 2])
        day1 = root / "events" / "2026-09-01.jsonl"
        lines = [x for x in day1.read_bytes().split(b"\n") if x]
        lines[1] = lines[1].replace(b"2026-09-01T01", b"2026-09-02T01")
        day1.write_bytes(b"\n".join(lines) + b"\n")
        self.assertTrue(Store(root).verify())

    def test_z_v1_ts_decreasing_within_file_fails(self):
        # RED on bf78d3dc: timestamps running backwards inside one file verify.
        root = self._root()
        stamps = ["2026-09-01T05:00:00Z", "2026-09-01T02:00:00Z"]
        prev, lines = "", []
        for i, ts in enumerate(stamps, 1):
            ev = {"ts": ts, "seq": i, "kind": "note", "actor": "a", "session": "s",
                  "text": "t%d" % i, "refs": {}, "prev": prev}
            line = json.dumps(ev, sort_keys=True).encode("utf-8")
            prev = sha(line)
            lines.append(line)
        (root / "events" / "2026-09-01.jsonl").write_bytes(b"\n".join(lines) + b"\n")
        self.assertTrue(Store(root).verify())

    def test_known_limit_v1_deleted_middle_day_is_not_detected(self):
        # KNOWN LIMIT (v1): a missing whole day file is not detectable from v1 data alone.
        # prev and seq restart per file and the remaining files stay internally valid.
        # Closing this needs a seal manifest or the v2 cross-file chain. When that lands,
        # this test must be updated to assert detection.
        root = self._root()
        _v1_day(root, "2026-09-01", [1, 2])
        _v1_day(root, "2026-09-02", [1, 2])
        _v1_day(root, "2026-09-03", [1, 2])
        (root / "events" / "2026-09-02.jsonl").unlink()
        self.assertEqual(Store(root).verify(), [])


def encode_line(ev):
    return json.dumps(ev, sort_keys=True).encode("utf-8") + b"\n"


class AppendFailureModeTests(unittest.TestCase):
    """Append failure modes: a head write failing after the durable line, a torn last
    line, and a store.json.tmp left behind by a failed head write."""

    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.tmp = self._td.name

    def test_ea_head_failure_after_durable_line_is_store_error_do_not_retry(self):
        from unittest import mock
        root = make_store(Path(self.tmp) / "st", "keyrun")
        s = Store(root)
        with mock.patch("event_store.store.os.replace",
                        side_effect=PermissionError(13, "held by a reader")):
            with self.assertRaises(StoreError) as cm:
                s.append("note", "o", "one", ts="2026-10-01T10:00:00Z")
        self.assertIn("durable at seq 1; do not retry", str(cm.exception))
        self.assertEqual(count_events(root), 1)

    def test_eb_cli_head_failure_exits_nonzero_with_durable_message_no_traceback(self):
        import argparse
        import contextlib
        import io
        from unittest import mock
        from event_store import cli as cli_mod
        rp, stores = registry_for(self.tmp)
        args = argparse.Namespace(kind="note", actor="o", text="x", ref=[],
                                  project="keyrun", session="")
        err = io.StringIO()
        with mock.patch.dict(os.environ, {"EVENT_STORES_REGISTRY": str(rp)}), \
                mock.patch("event_store.store.os.replace",
                           side_effect=PermissionError(13, "held by a reader")), \
                contextlib.redirect_stderr(err):
            rc = cli_mod.cmd_append(args)
        self.assertNotEqual(rc, 0)
        self.assertIn("durable at seq 1; do not retry", err.getvalue())
        self.assertNotIn("Traceback", err.getvalue())
        self.assertEqual(count_events(stores["keyrun"]["path"]), 1)

    def test_ec_head_failure_then_verify_reports_head_mismatch(self):
        from unittest import mock
        root = make_store(Path(self.tmp) / "st", "keyrun")
        s = Store(root)
        s.append("note", "o", "one", ts="2026-10-01T10:00:00Z")
        s.append("note", "o", "two", ts="2026-10-01T11:00:00Z")
        self.assertEqual(s.verify(), [])
        with mock.patch("event_store.store.os.replace",
                        side_effect=PermissionError(13, "held by a reader")):
            with self.assertRaises(StoreError):
                s.append("note", "o", "three", ts="2026-10-01T12:00:00Z")
        problems = Store(root).verify()
        self.assertTrue(any("head does not match" in p for p in problems), problems)

    def test_ed_torn_last_line_is_store_error_naming_line_and_writes_nothing(self):
        root = make_store(Path(self.tmp) / "st", "keyrun")
        Store(root).append("note", "o", "one", ts="2026-10-01T10:00:00Z")
        day = root / "events" / "2026-10-01.jsonl"
        with day.open("ab") as fh:
            fh.write(b'{"v":2,"ts":"2026-10-01T1')
        before = day.read_bytes()
        head_before = (root / "store.json").read_bytes()
        with self.assertRaises(StoreError) as cm:
            Store(root).append("note", "o", "two", ts="2026-10-01T11:00:00Z")
        self.assertIn("2026-10-01.jsonl", str(cm.exception))
        self.assertEqual(day.read_bytes(), before)
        self.assertEqual((root / "store.json").read_bytes(), head_before)

    def test_ee_store_json_tmp_removed_when_head_tmp_write_fails(self):
        from unittest import mock
        root = make_store(Path(self.tmp) / "st", "keyrun")
        s = Store(root)
        s.append("note", "o", "one", ts="2026-10-01T10:00:00Z")
        real_write_text = Path.write_text

        def failing_write_text(self_path, data, *args, **kwargs):
            if self_path.name == "store.json.tmp":
                real_write_text(self_path, '{"project": "keyr', encoding="utf-8")
                raise OSError(28, "no space left on device")
            return real_write_text(self_path, data, *args, **kwargs)

        with mock.patch.object(Path, "write_text", failing_write_text):
            with self.assertRaises((OSError, StoreError)):
                s.append("note", "o", "two", ts="2026-10-01T11:00:00Z")
        self.assertFalse((root / "store.json.tmp").exists())

    def test_ef_permission_head_failure_raises_head_permission_error(self):
        from unittest import mock
        from event_store.store import HeadPermissionError
        root = make_store(Path(self.tmp) / "st", "keyrun")
        s = Store(root)
        with mock.patch("event_store.store.os.replace",
                        side_effect=PermissionError(13, "held by a reader")):
            with self.assertRaises(HeadPermissionError) as cm:
                s.append("note", "o", "one", ts="2026-10-01T10:00:00Z")
        self.assertIs(type(cm.exception), HeadPermissionError)

    def test_eg_head_write_error_bases_are_store_error_oserror_and_permission(self):
        from event_store.store import HeadWriteError, HeadPermissionError
        self.assertTrue(issubclass(HeadWriteError, StoreError))
        self.assertTrue(issubclass(HeadWriteError, OSError))
        self.assertTrue(issubclass(HeadPermissionError, HeadWriteError))
        self.assertTrue(issubclass(HeadPermissionError, PermissionError))
        self.assertTrue(issubclass(HeadPermissionError, StoreError))

    def test_eh_head_oserror_gives_head_write_error_not_permission_with_durable_text(self):
        from unittest import mock
        from event_store.store import HeadWriteError, HeadPermissionError
        root = make_store(Path(self.tmp) / "st", "keyrun")
        s = Store(root)
        with mock.patch("event_store.store.os.replace",
                        side_effect=OSError(28, "no space left on device")):
            with self.assertRaises(HeadWriteError) as cm:
                s.append("note", "o", "one", ts="2026-10-01T10:00:00Z")
        self.assertIs(type(cm.exception), HeadWriteError)
        self.assertNotIsInstance(cm.exception, HeadPermissionError)
        self.assertIn("durable at seq 1; do not retry", str(cm.exception))
        self.assertEqual(count_events(root), 1)

    def test_ei_cli_head_oserror_exits_nonzero_with_durable_message_no_traceback(self):
        import argparse
        import contextlib
        import io
        from unittest import mock
        from event_store import cli as cli_mod
        rp, stores = registry_for(self.tmp)
        args = argparse.Namespace(kind="note", actor="o", text="x", ref=[],
                                  project="keyrun", session="")
        err = io.StringIO()
        with mock.patch.dict(os.environ, {"EVENT_STORES_REGISTRY": str(rp)}), \
                mock.patch("event_store.store.os.replace",
                           side_effect=OSError(28, "no space left on device")), \
                contextlib.redirect_stderr(err):
            rc = cli_mod.cmd_append(args)
        self.assertNotEqual(rc, 0)
        self.assertIn("durable at seq 1; do not retry", err.getvalue())
        self.assertNotIn("Traceback", err.getvalue())
        self.assertEqual(count_events(stores["keyrun"]["path"]), 1)

    def test_ej_non_oserror_from_head_write_propagates_unwrapped(self):
        from unittest import mock
        root = make_store(Path(self.tmp) / "st", "keyrun")
        s = Store(root)
        with mock.patch("event_store.store.os.replace",
                        side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                s.append("note", "o", "one", ts="2026-10-01T10:00:00Z")

    def test_ek_torn_non_utf8_last_line_is_store_error_naming_day_file_writes_nothing(self):
        root = make_store(Path(self.tmp) / "st", "keyrun")
        Store(root).append("note", "o", "one", ts="2026-10-01T10:00:00Z")
        day = root / "events" / "2026-10-01.jsonl"
        with day.open("ab") as fh:
            fh.write(b'\xff\xfe{"v":2,"ts":"2026-10-01T1')
        before = day.read_bytes()
        head_before = (root / "store.json").read_bytes()
        with self.assertRaises(StoreError) as cm:
            Store(root).append("note", "o", "two", ts="2026-10-01T11:00:00Z")
        self.assertIn("2026-10-01.jsonl", str(cm.exception))
        self.assertEqual(day.read_bytes(), before)
        self.assertEqual((root / "store.json").read_bytes(), head_before)


class StoreFramingAndRecoveryTests(unittest.TestCase):
    D1, D2 = "2026-10-01.jsonl", "2026-10-02.jsonl"
    T1, T2, T3, T4 = "2026-10-01T10:00:00Z", "2026-10-01T11:00:00Z", "2026-10-01T12:00:00Z", "2026-10-02T09:00:00Z"
    def setUp(self): self._td = tempfile.TemporaryDirectory(); self.addCleanup(self._td.cleanup); self.tmp = Path(self._td.name)
    def _seed(self, name, events):
        root = make_store(self.tmp / name, "keyrun"); s = Store(root)
        for text, ts in events: s.append("note", "o", text, ts=ts)
        return root
    def _app(self, root, text="two", ts=None): return Store(root).append("note", "o", text, ts=ts or self.T2)
    def _set_meta(self, root, head=None):
        (root / "store.json").write_text(json.dumps({"project": "keyrun", "schema": 2, **({"head": head} if head is not None else {})}), encoding="utf-8")
    def _assert_refused(self, root, day, *, expect_prefix="", check_verify=True, check_load=True, next_ts="2026-10-02T10:00:00Z", label=""):
        b_day, b_meta = (day.read_bytes() if day is not None else None), (root / "store.json").read_bytes()
        if check_verify: probs = Store(root).verify(); self.assertTrue(any(p.startswith(expect_prefix) for p in probs) if expect_prefix else bool(probs), "%s: %r" % (label, probs))
        if check_load:
            with self.assertRaises(StoreError): Store(root).load()
        with self.assertRaises(StoreError): self._app(root, "next", next_ts)
        if day is not None: self.assertEqual(day.read_bytes(), b_day)
        self.assertEqual((root / "store.json").read_bytes(), b_meta)
    def test_f1_missing_final_newline_and_delimiter_recovery(self):
        d3 = [("one", self.T1), ("two", self.T2), ("three", self.T4)]
        for label, events, day_name, expect_line in [("single-event", d3[:1], self.D1, 1), ("multi-day", d3, self.D2, 1)]:
            with self.subTest(f1=label):
                root = self._seed("f1-" + label, events); day = root / "events" / day_name; day.write_bytes(day.read_bytes()[:-1])
                self.assertTrue(any("%s:%d:" % (day_name, expect_line) in p and "missing trailing newline" in p for p in Store(root).verify()))
                with self.assertRaises(StoreError): Store(root).load()
        for label, next_ts in [("same-day", self.T3), ("cross-day", self.T4)]:
            with self.subTest(f2=label):
                root = self._seed("f2-" + label, d3[:1]); day1 = root / "events" / self.D1; rec1 = day1.read_bytes()[:-1]; day1.write_bytes(rec1)
                ev2 = self._app(root, "two", next_ts)
                self.assertEqual((ev2["seq"], ev2["prev"], day1.read_bytes().endswith(b"\n"), Store(root).verify(), [e["seq"] for e in Store(root).load()]), (2, sha(rec1), True, [], [1, 2]))
        root = self._seed("f6-fsync", d3[:1]); day1, day2 = root / "events" / self.D1, root / "events" / self.D2
        day1.write_bytes(day1.read_bytes()[:-1]); real_fsync, observed = os.fsync, []
        def spy_fsync(fd): observed.append((os.path.samestat(os.fstat(fd), day1.stat()), day1.read_bytes().endswith(b"\n"), day2.exists())); return real_fsync(fd)
        with mock.patch("event_store.store.os.fsync", side_effect=spy_fsync): ev2 = self._app(root, "two", self.T4)
        self.assertEqual((ev2["seq"], observed, Store(root).verify()), (2, [(True, True, False), (False, True, True)], []))
    def test_f3_ambiguous_tails_and_record_boundaries_refused(self):
        from event_store.store import encode_event
        _mk = lambda prev: encode_event({"v": 2, "ts": self.T2, "seq": 2, "kind": "note", "actor": "o", "session": "", "text": "two", "refs": {}, "prev": prev})
        def _badprev(r, d): r1 = d.read_bytes()[:-1]; bad = _mk("0" * 64); d.write_bytes(r1 + b"\n" + bad); self._set_meta(r, sha(bad))
        for label, fn in [("2-byte-trunc", lambda r, d: d.write_bytes(d.read_bytes()[:-2])), ("uncommitted-seq2", lambda r, d: d.write_bytes(d.read_bytes()[:-1] + b"\n" + _mk(sha(d.read_bytes()[:-1])))),
                          ("trailing-space", lambda r, d: d.write_bytes(d.read_bytes()[:-1] + b" ")), ("missing-head", lambda r, d: (d.write_bytes(d.read_bytes()[:-1]), self._set_meta(r))), ("broken-prev-chain", _badprev)]:
            with self.subTest(f3=label):
                root = self._seed("f3-" + label, [("one", self.T1)]); day = root / "events" / self.D1; fn(root, day)
                self._assert_refused(root, day, check_verify=False, check_load=False, next_ts=self.T3, label=label)
        base = [("one", self.T1), ("two", self.T2), ("three", self.T4)]
        for label, day_name, prefix, fn in [("leading-blank", self.D1, self.D1 + ":1:", lambda b: b"\n" + b), ("middle-blank", self.D1, self.D1 + ":2:", lambda b: b"\n\n".join(b.split(b"\n")[:-1]) + b"\n"),
                                            ("trailing-blank", self.D2, self.D2 + ":2:", lambda b: b + b"\n"), ("earlier-day-missing-lf", self.D1, self.D1 + ":2:", lambda b: b[:-1]),
                                            ("crlf", self.D2, self.D2 + ":1:", lambda b: b.replace(b"\n", b"\r\n")), ("middle-spaces-tabs", self.D1, self.D1 + ":", lambda b: (ls := b.split(b"\n")[:-1])[0] + b"\n   \t  \n" + ls[1] + b"\n"),
                                            ("leading-spaces", self.D1, self.D1 + ":", lambda b: b"   \n" + b)]:
            with self.subTest(f4=label):
                root = self._seed("f4-" + label, base); day = root / "events" / day_name; day.write_bytes(fn(day.read_bytes()))
                self._assert_refused(root, day, expect_prefix=prefix, label=label)
    def test_f7_full_chain_lost_record_joined_line_missing_lf_and_failed_fsync_table(self):
        from event_store.store import encode_event
        d1_only, two_day = [("one", self.T1), ("two", self.T2), ("three", self.T3)], [("one", self.T1), ("two", self.T2), ("three", self.T4)]
        _mut = lambda fn, lf=True: (lambda r: ((d := r / "events" / self.D1).write_bytes(fn(d.read_bytes().split(b"\n")[:-1])), (d, lf))[1])
        def _drop_d1_lf(r): (r / "events" / self.D1).unlink(); d2 = r / "events" / self.D2; d2.write_bytes(d2.read_bytes()[:-1]); return d2, True
        def _uncomm(r): d = r / "events" / self.D1; r1 = d.read_bytes()[:-1]; d.write_bytes(r1 + b"\n" + encode_event({"v": 2, "ts": self.T2, "seq": 2, "kind": "note", "actor": "o", "session": "", "text": "two", "refs": {}, "prev": sha(r1)})); return d, True
        for label, events, mutate in [
            ("lost-first-event-plus-missing-lf", d1_only, _mut(lambda ls: ls[1] + b"\n" + ls[2])), ("lost-first-day-plus-missing-lf", two_day, _drop_d1_lf),
            ("lost-all-day-files-stale-head", d1_only[:2], lambda r: ((r / "events" / self.D1).unlink(), (None, False))[1]),
            ("deleted-last-event-stale-head", d1_only, _mut(lambda ls: b"\n".join(ls[:-1]) + b"\n", False)),
            ("tampered-last-event-text", d1_only, _mut(lambda ls: b"\n".join(ls[:-1] + [ls[-1].replace(b'"three"', b'"tampered"')]) + b"\n", False)),
            ("same-day-joined-1-2-before-3", d1_only, _mut(lambda ls: ls[0] + ls[1] + b"\n" + ls[2] + b"\n")), ("same-day-space-joined-1-2", d1_only, _mut(lambda ls: ls[0] + b" " + ls[1] + b"\n" + ls[2] + b"\n")),
            ("same-day-cr-joined-1-2", d1_only, _mut(lambda ls: ls[0] + b"\r" + ls[1] + b"\n" + ls[2] + b"\n")), ("earlier-day-joined-1-2", two_day, _mut(lambda ls: ls[0] + ls[1] + b"\n")),
            ("tail-joined-2-3", d1_only, _mut(lambda ls: ls[0] + b"\n" + ls[1] + ls[2] + b"\n")), ("non-object-json-line", d1_only[:2], _mut(lambda ls: b"[1,2]\n" + ls[1] + b"\n")),
            ("earlier-day-missing-lf", two_day, _mut(lambda ls: b"\n".join(ls))), ("uncommitted-tail-missing-lf", d1_only[:1], _uncomm)]:
            with self.subTest(case=label):
                root = self._seed("f7-" + label, events); t_day, l_fail = mutate(root); self._assert_refused(root, t_day, check_load=l_fail, label=label)
        real_fsync = os.fsync
        for label, next_ts, fail_calls, check_day2 in [("intact-3-event-missing-lf-recovers", "2026-10-02T10:00:00Z", 0, True), ("failed-fsync-cross-day-retry", "2026-10-02T10:00:00Z", 2, True), ("failed-fsync-same-day-retry", "2026-10-01T13:00:00Z", 2, False)]:
            with self.subTest(case=label):
                root = self._seed("f7-" + label, d1_only); day1, day2 = root / "events" / self.D1, root / "events" / self.D2
                day1.write_bytes(day1.read_bytes()[:-1]); b_meta = (root / "store.json").read_bytes(); calls = {"n": 0, "synced": False}
                def flaky_fsync(fd):
                    calls["n"] += 1
                    if calls["n"] <= fail_calls: raise OSError(5, "simulated fsync failure")
                    if os.path.samestat(os.fstat(fd), day1.stat()) and (not check_day2 or not day2.exists()) and count_events(root) == 3: calls["synced"] = True
                    return real_fsync(fd)
                with mock.patch("event_store.store.os.fsync", side_effect=flaky_fsync):
                    for _ in range(fail_calls):
                        with self.assertRaises(OSError): self._app(root, "four", next_ts)
                        self.assertEqual((count_events(root), (root / "store.json").read_bytes()), (3, b_meta))
                        if check_day2: self.assertFalse(day2.exists())
                    ev4 = self._app(root, "four", next_ts)
                self.assertEqual((ev4["seq"], calls["synced"], Store(root).verify(), (root / ".recovery-sync-pending").exists()), (4, True, [], False))
    def test_f8_consecutive_head_failures_uncertain_fsync_and_float_seq(self):
        from event_store import init as es_init
        from event_store.store import AppendSyncError, HeadWriteError, _append_lock, _replace_with_retry, encode_event
        root, n_rep = self._seed("f8-head", [("one", self.T1)]), {"i": 0}
        def fail_post(src, dst):
            n_rep["i"] += 1
            if n_rep["i"] in (1, 3): raise PermissionError(13, "reader lock")
            return _replace_with_retry(src, dst)
        with mock.patch("event_store.store._replace_with_retry", side_effect=fail_post):
            with self.assertRaises(HeadWriteError): self._app(root, "two", self.T2)
            with self.assertRaises(HeadWriteError): self._app(root, "three", self.T3)
        self.assertEqual((self._app(root, "four", "2026-10-01T13:00:00Z")["seq"], [e["text"] for e in Store(root).load()], Store(root).verify()), (4, ["one", "two", "three", "four"], []))
        r2 = self._seed("f8-repair-fail", [("one", self.T1)])
        with mock.patch("event_store.store._replace_with_retry", side_effect=PermissionError(13, "lock")):
            with self.assertRaises(HeadWriteError): self._app(r2, "two", self.T2)
            with self.assertRaises(StoreError): self._app(r2, "three", self.T3)
        self.assertEqual((count_events(r2), self._app(r2, "three", self.T3)["seq"], Store(r2).verify()), (2, 3, []))
        r3, seen_during, real_fsync = self._seed("f8-fsync-uncertain", [("one", self.T1)]), [], os.fsync
        s_reader, ev, res, errs, main_th, th_box = Store(r3), threading.Event(), [], [], threading.current_thread(), []
        def wrap_lock(*a, **kw):
            if threading.current_thread() is not main_th: ev.set()
            return _append_lock(*a, **kw)
        def reader():
            try: res.append((len(s_reader.load()), Store(r3).verify()))
            except BaseException as exc: errs.append(exc)
            finally: ev.set()
        def check_no_marker(fd):
            seen_during.append((r3 / ".append-uncertain").exists()); th = threading.Thread(target=reader); th_box.append(th); th.start(); ev.wait(2.0); return real_fsync(fd)
        with mock.patch("event_store.store.os.fsync", side_effect=check_no_marker), mock.patch("event_store.store._append_lock", side_effect=wrap_lock): self._app(r3, "ok", "2026-10-01T10:30:00Z")
        for th in th_box: th.join(5.0)
        self.assertEqual((errs, res, any(seen_during)), ([], [(2, [])], False))
        with mock.patch("event_store.store.os.fsync", side_effect=OSError(5, "disk io")), self.assertRaises(AppendSyncError) as cm: self._app(r3, "two", self.T2)
        self.assertNotIsInstance(cm.exception, HeadWriteError)
        with self.assertRaises(StoreError): self._app(r3, "two", self.T2)
        self.assertTrue(any(".append-uncertain" in p for p in Store(r3).verify()))
        with self.assertRaises(StoreError): Store(r3).load()
        r3m, real_wt = self._seed("f8-marker-fail", [("one", self.T1)]), Path.write_text
        meta_before = (r3m / "store.json").read_bytes()
        with mock.patch("event_store.store.os.fsync", side_effect=OSError(5, "disk io")), mock.patch("event_store.store._replace_with_retry", side_effect=OSError(28, "no space")), \
                mock.patch.object(Path, "write_text", lambda p, *a, **kw: (_ for _ in ()).throw(OSError(28, "no space")) if p.name == ".append-uncertain" else real_wt(p, *a, **kw)), self.assertRaises(AppendSyncError):
            self._app(r3m, "two", self.T2)
        with self.assertRaises(StoreError) as cm_l: Store(r3m).load()
        with self.assertRaises(StoreError) as cm_a: self._app(r3m, "three", self.T3)
        self.assertTrue(".recovery-sync-pending" in str(cm_l.exception) and ".recovery-sync-pending" in str(cm_a.exception) and any(".recovery-sync-pending" in p for p in Store(r3m).verify()))
        self.assertEqual(((r3m / ".append-uncertain").exists(), (r3m / ".recovery-sync-pending").exists(), count_events(r3m), (r3m / "store.json").read_bytes()), (False, True, 2, meta_before))
        r4, real_open = self._seed("f8-open-fail", [("one", self.T1)]), open
        with mock.patch("builtins.open", side_effect=lambda p, m="r", *a, **kw: (_ for _ in ()).throw(PermissionError(13, "denied")) if m == "ab" and str(p).endswith(self.D1) else real_open(p, m, *a, **kw)), self.assertRaises(PermissionError):
            self._app(r4, "two", self.T2)
        self.assertEqual(((r4 / ".append-uncertain").exists(), self._app(r4, "two", self.T2)["seq"], Store(r4).verify()), (False, 2, []))
        for label, bad_fields, needle in (("float-seq", {"v": 2, "seq": 1.0}, "seq 1.0, expected 1"), ("float-v", {"v": 2.0, "seq": 1}, "v is not 2")):
            r5 = make_store(self.tmp / f"f8-{label}", "keyrun")
            bad_line = json.dumps({**bad_fields, "ts": self.T1, "kind": "note", "actor": "o", "session": "", "text": "one", "refs": {}, "prev": ""}, separators=(",", ":")).encode("utf-8")
            (r5 / "events" / self.D1).write_bytes(bad_line + b"\n"); self._set_meta(r5, sha(bad_line))
            self.assertTrue(any(needle in p for p in Store(r5).verify()), label)
            with self.assertRaises(StoreError): self._app(r5, "two", self.T2)
        wt_ign = self.tmp / "f8-init-ign"; wt_ign.mkdir(); es_init._write_store_files(wt_ign, "keyrun")
        self.assertTrue({".append.lock", ".append-uncertain", ".recovery-sync-pending"} <= set((wt_ign / ".gitignore").read_text(encoding="utf-8").splitlines()))
        ev2 = {"v": 2, "ts": self.T2, "seq": 2, "kind": "note", "actor": "o", "session": "", "text": "two", "refs": {}}
        for label, bad_obj in (("min-keys", {"v": 2, "seq": 2}), ("extra", {**ev2, "x": 1}), ("bad-refs", {**ev2, "refs": []}), ("bad-text", {**ev2, "text": 9}), ("bad-ts", {**ev2, "ts": 9}), ("bad-day", {**ev2, "ts": "2026-10-02T11:00:00Z"})):
            for mode in ("crash-behind", "unterminated"):
                r6 = self._seed(f"f8-{label}-{mode}", [("one", self.T1)]); d6 = r6 / "events" / self.D1; r1 = d6.read_bytes()[:-1]; bad = encode_event({**bad_obj, "prev": sha(r1)})
                d6.write_bytes(r1 + b"\n" + bad + (b"\n" if mode == "crash-behind" else b""))
                if mode == "unterminated": self._set_meta(r6, sha(bad))
                self._assert_refused(r6, d6, check_verify=False, check_load=False, next_ts=self.T3, label=f"{label}-{mode}")
    def test_f9_inflight_reconciliation_post_fsync_unlink_and_unicode_guards(self):
        for label, seed_evs, mseq, next_ts in (("nonempty", [("one", self.T1)], 2, self.T2), ("empty", [], 1, self.T1)):
            with self.subTest(prewrite=label):
                r = self._seed("f9-pre-" + label, seed_evs); (r / ".recovery-sync-pending").write_text(f"inflight:{self.D1}:{mseq}\n", encoding="utf-8")
                self.assertEqual((Store(r).verify(), len(Store(r).load())), ([], len(seed_evs)))
                self.assertEqual((self._app(r, "next", next_ts)["seq"], (r / ".recovery-sync-pending").exists(), Store(r).verify()), (mseq, False, []))
        for label, mbytes, chop_lf in (("malformed-inflight", b"inflight:bad\xff\n", False), ("unterminated-inflight", f"inflight:{self.D1}:2\n".encode(), True), ("huge-inflight", f"inflight:{self.D1}:{'9' * 4301}\n".encode(), False)):
            with self.subTest(bad_inflight=label):
                r = self._seed("f9-" + label, [("one", self.T1)])
                if chop_lf: d = r / "events" / self.D1; d.write_bytes(d.read_bytes()[:-1])
                (r / ".recovery-sync-pending").write_bytes(mbytes)
                with self.assertRaises(StoreError) as cm_l: Store(r).load()
                with self.assertRaises(StoreError) as cm_a: self._app(r, "two", self.T2)
                self.assertTrue(".recovery-sync-pending" in str(cm_l.exception) and ".recovery-sync-pending" in str(cm_a.exception) and any(".recovery-sync-pending" in p for p in Store(r).verify()))
        with self.subTest(toctou="uncertain"), mock.patch.object(Store, "day_files", lambda s: [(s.path / ".append-uncertain").write_text("u", encoding="utf-8")] and list(s.events_dir.glob("*.jsonl"))):
            with self.assertRaises(StoreError): Store(self._seed("f9-toctou", [("one", self.T1)])).load()
        with self.subTest(post_fsync="unlink-permission-error"):
            r_u, real_unlink, fails = self._seed("f9-unlink", [("one", self.T1)]), Path.unlink, {"left": 1}
            def fl_unlink(p, *a, **kw):
                if p.name == ".recovery-sync-pending" and fails["left"] > 0: fails["left"] -= 1; raise PermissionError(13, "antivirus")
                return real_unlink(p, *a, **kw)
            with mock.patch("event_store.store.time.sleep"), mock.patch.object(Path, "unlink", fl_unlink): ev2 = self._app(r_u, "two", self.T2)
            self.assertEqual((ev2["seq"], (r_u / ".append-uncertain").exists(), (r_u / ".recovery-sync-pending").exists(), Store(r_u).verify()), (2, False, False, []))
            with mock.patch("event_store.store.time.sleep"), mock.patch.object(Path, "unlink", lambda p, *a, **kw: (_ for _ in ()).throw(PermissionError(13, "held")) if p.name == ".recovery-sync-pending" else real_unlink(p, *a, **kw)):
                ev3 = self._app(r_u, "three", self.T3)
            self.assertEqual((ev3["seq"], (r_u / ".append-uncertain").exists(), Store(r_u).verify(), len(Store(r_u).load())), (3, False, [], 3))
            self.assertEqual(self._app(r_u, "four", "2026-10-01T13:00:00Z")["seq"], 4)
        with self.subTest(unicode="bad-marker-and-tails"):
            r_b = self._seed("f9-bad-marker", [("one", self.T1)]); (r_b / ".recovery-sync-pending").write_bytes(b"\xff\xfe\x80")
            self.assertEqual((self._app(r_b, "two", self.T2)["seq"], (r_b / ".recovery-sync-pending").exists(), Store(r_b).verify()), (2, False, []))
            r_s = make_store(self.tmp / "f9-surrogate", "keyrun"); s_line = b'{"actor":"o","kind":"note","prev":"","refs":{},"seq":1,"session":"","text":"\\ud800","ts":"2026-10-01T10:00:00Z","v":2}'
            d_s = r_s / "events" / self.D1; d_s.write_bytes(s_line + b"\n"); self._set_meta(r_s, sha(s_line))
            with self.assertRaises(StoreError) as cm_s: self._app(r_s, "two", self.T2)
            self.assertIn(self.D1 + ":1", str(cm_s.exception)); self.assertEqual(d_s.read_bytes(), s_line + b"\n")
            r_nu = self._seed("f9-nonutf8", [("one", self.T1)]); (r_nu / "events" / self.D1).write_bytes(b'\xff\xfe{"v":2}\n')
            with self.assertRaises(StoreError): Store(r_nu).load()


if __name__ == "__main__":
    unittest.main()
