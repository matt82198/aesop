import base64, json, os, stat, subprocess, sys, tempfile, unittest
from pathlib import Path
from unittest import mock
from driver.cas_store import CasIntegrityError, inspect_ptr, pin_envelope, raw_bytes, resolve_cas_root, search_ptr, slice_ptr

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXTURES = json.loads((REPO_ROOT / "tests/fixtures/cas-envelope-cases.json").read_text(encoding="utf-8"))

class TestCasStore(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(); self.root = Path(self._tmp.name) / "cas"
    def tearDown(self): self._tmp.cleanup()

    def test_root_and_deterministic_vectors(self):
        with self.assertRaises(ValueError): resolve_cas_root({"AESOP_CAS_ROOT": "rel/cas"})
        self.assertEqual(resolve_cas_root({"AESOP_CAS_ROOT": str(self.root)}), self.root)
        self.assertEqual(resolve_cas_root({"HOME": str(self.root)}), self.root / ".aesop/state/cas")
        for c in FIXTURES:
            res = pin_envelope(c["input"], cas_root=self.root)
            self.assertEqual((res["payload_sha256"], res["ptr_id"]), (c["payload_sha256"], c["ptr_id"]))
            self.assertEqual(inspect_ptr(c["ptr_id"][:12], cas_root=self.root)["ptr_id"], c["ptr_id"])
            self.assertEqual(raw_bytes(c["ptr_id"], cas_root=self.root), c["input"]["body"].encode("utf-8"))
        md = inspect_ptr(FIXTURES[0]["ptr_id"], cas_root=self.root)
        self.assertEqual([s["heading"] for s in md["sections"]], ["# Build Report", "## Metrics"])
        self.assertEqual((md["facts_extract"]["pr_refs"], md["facts_extract"]["exit_code"]), (["#412"], 0))
        self.assertEqual(len(search_ptr(FIXTURES[0]["ptr_id"], "PR #412", cas_root=self.root)["matches"]), 1)

    def test_slice_utf8_chunk_paging_and_tamper(self):
        pid = pin_envelope(FIXTURES[1]["input"], cas_root=self.root)["ptr_id"]
        mid, clean = slice_ptr(pid, offset=0, limit=24, cas_root=self.root), slice_ptr(pid, offset=16, limit=16, cas_root=self.root)
        self.assertEqual((mid["encoding"], base64.b64decode(mid["data"])), ("base64", FIXTURES[1]["input"]["body"].encode("utf-8")[:24]))
        self.assertEqual((clean["encoding"], clean["data"]), ("utf-8", "Alpha 🚀漢字"))
        for bad in (0, 4097):
            with self.assertRaises(ValueError): slice_ptr(pid, limit=bad, cas_root=self.root)
        payload = (b"0123456789abcdef" * 18750) + b"TAIL"
        big = pin_envelope({"body": payload, "created_utc": "2026-11-30T00:00:00Z"}, cas_root=self.root)
        chunks, out, off = big["fields"]["body"]["chunks"], bytearray(), 0
        self.assertEqual(len(chunks), 5)
        while off is not None: p = slice_ptr(big["ptr_id"], offset=off, limit=4096, cas_root=self.root); out.extend(p["data"].encode("utf-8")); off = p["next_offset"]
        self.assertEqual(bytes(out), payload)
        blk = self.root / "chunks" / chunks[2][:2] / f"{chunks[2]}.blk"; blk.write_bytes(b"X" + blk.read_bytes()[1:])
        with self.assertRaises(CasIntegrityError): slice_ptr(big["ptr_id"], offset=131072, limit=32, cas_root=self.root)
        small = pin_envelope(FIXTURES[0]["input"], cas_root=self.root)
        bpath = self.root / "blobs" / small["payload_sha256"][:2] / f"{small['payload_sha256']}.blob"; bpath.write_bytes(b"Z" + bpath.read_bytes()[1:])
        for fn in (lambda: slice_ptr(small["ptr_id"], limit=8, cas_root=self.root), lambda: pin_envelope(FIXTURES[0]["input"], cas_root=self.root)):
            with self.assertRaises(CasIntegrityError): fn()

    def test_symlink_refusal_and_cli(self):
        pid = pin_envelope(FIXTURES[2]["input"], cas_root=self.root)["ptr_id"]
        epath, real_lstat = self.root / "envelopes" / pid[:2] / f"{pid}.json", os.lstat
        for tgt in (self.root, epath.parent, epath):
            with mock.patch("driver.cas_store.os.lstat", side_effect=lambda p, _t=tgt: os.stat_result((stat.S_IFLNK | 0o777,) + tuple(real_lstat(p))[1:]) if Path(p) == _t else real_lstat(p)):
                with self.assertRaises(CasIntegrityError): inspect_ptr(pid, cas_root=self.root)
        env = {**os.environ, "AESOP_CAS_ROOT": str(self.root)}
        run = lambda *a, inp=None: subprocess.run([sys.executable, "-m", "driver.ptr", *a], input=inp, cwd=str(REPO_ROOT), env=env, capture_output=True, encoding="utf-8", errors="replace")
        p_out = json.loads(run("pin", inp="cli-body\n").stdout)["ptr_id"]
        self.assertEqual((json.loads(run("inspect", p_out[:10]).stdout)["ptr_id"], json.loads(run("slice", p_out, "--limit", "4").stdout)["data"], run("raw", p_out).stdout), (p_out, "cli-", "cli-body\n"))
        self.assertEqual((len(json.loads(run("search", p_out, "cli-body").stdout)["matches"]), run("slice", p_out, "--limit", "9999").returncode), (1, 2))
    def test_verified_digest_wins_over_embedded_ptr_id(self):
        # Finding cas_store.py:93 - {"ptr_id": full, **obj} let an envelope's own ptr_id replace the verified digest.
        from driver.cas_store import SCHEMA, _put_cas
        other = pin_envelope(FIXTURES[0]["input"], cas_root=self.root)["ptr_id"]
        forged = _put_cas(self.root, "envelopes", "json", json.dumps({"schema": SCHEMA, "ptr_id": other, "fields": {}, "sections": []}, sort_keys=True).encode("utf-8"))
        self.assertNotEqual(forged, other); self.assertEqual(inspect_ptr(forged, cas_root=self.root)["ptr_id"], forged)
    def test_chunk_length_must_match_its_position(self):
        # Finding cas_store.py:115 - a short, digest-valid chunk silently shifted bytes while next_offset advanced by the full range.
        from driver.cas_store import _put_cas
        payload = (b"0123456789abcdef" * 18750) + b"TAIL"; big = pin_envelope({"body": payload, "created_utc": "2026-11-30T00:00:00Z"}, cas_root=self.root)
        env_path = self.root / "envelopes" / big["ptr_id"][:2] / f"{big['ptr_id']}.json"; forged_env = json.loads(env_path.read_text(encoding="utf-8"))
        short_sha = _put_cas(self.root, "chunks", "blk", b"short")
        forged_env["fields"]["body"]["chunks"][2] = short_sha
        forged = _put_cas(self.root, "envelopes", "json", json.dumps(forged_env, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8"))
        with self.assertRaises(CasIntegrityError): slice_ptr(forged, offset=131072, limit=4096, cas_root=self.root)
        self.assertEqual(slice_ptr(big["ptr_id"], offset=131072, limit=4096, cas_root=self.root)["bytes"], 4096)

    def test_put_cas_exdev_fallback_publishes_via_shard_tmp_and_replace(self):
        import errno
        from driver import cas_store
        direct_targets, shard_tmps = [], []
        orig_write = cas_store._write_excl_fsync
        def spy_write(path, data):
            if Path(path).suffix != ".tmp": direct_targets.append(str(path))
            else: shard_tmps.append(str(path))
            return orig_write(path, data)
        with mock.patch("driver.cas_store.os.link", side_effect=OSError(errno.EXDEV, "cross-device")), \
             mock.patch("driver.cas_store._write_excl_fsync", side_effect=spy_write):
            res = pin_envelope({"body": "exdev-py-fallback", "created_utc": "2026-12-05T00:00:00Z"}, cas_root=self.root)
        self.assertEqual(direct_targets, [])
        self.assertTrue(any((self.root / "blobs") in Path(p).parents for p in shard_tmps))
        self.assertEqual(raw_bytes(res["ptr_id"], cas_root=self.root), b"exdev-py-fallback")

    def test_swapped_full_size_chunks_detected_against_blob_sha256(self):
        from driver.cas_store import CHUNK_BYTES, _put_cas
        payload = (b"A" * CHUNK_BYTES) + (b"B" * CHUNK_BYTES) + (b"C" * CHUNK_BYTES) + (b"D" * CHUNK_BYTES) + b"TAIL"
        big = pin_envelope({"body": payload, "created_utc": "2026-12-05T00:00:00Z"}, cas_root=self.root)
        env_path = self.root / "envelopes" / big["ptr_id"][:2] / f"{big['ptr_id']}.json"
        forged_env = json.loads(env_path.read_text(encoding="utf-8"))
        forged_env["fields"]["body"]["chunks"][0], forged_env["fields"]["body"]["chunks"][1] = (
            forged_env["fields"]["body"]["chunks"][1],
            forged_env["fields"]["body"]["chunks"][0],
        )
        forged = _put_cas(self.root, "envelopes", "json", json.dumps(forged_env, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8"))
        with self.assertRaises(CasIntegrityError):
            slice_ptr(forged, offset=0, limit=64, cas_root=self.root)

    def test_search_ptr_rejects_backtracking_regex_and_honors_timeout(self):
        pid = pin_envelope({"body": ("a" * 24) + "!\nsecond line\n", "created_utc": "2026-12-05T00:00:00Z"}, cas_root=self.root)["ptr_id"]
        with self.assertRaises(ValueError):
            search_ptr(pid, "(a+)+b", regex=True, cas_root=self.root)
        with mock.patch("driver.cas_store.time.monotonic", side_effect=[0.0, 5.0]):
            with self.assertRaises(TimeoutError):
                search_ptr(pid, "second line", cas_root=self.root)
