"""Lossless context-pack log evidence."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from driver import context_pack


class ContextEvidenceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        env = patch.dict(os.environ, {"AESOP_CAS_ROOT": temp.name, "AESOP_CONTEXT_EXCERPT": "source"})
        env.start()
        self.addCleanup(env.stop)
        self.raw = (b"routine\r\n" * 90 + b"ERROR: repeated\r\n" * 12
                    + "caf\u00e9".encode() + b"\xff\x00" + b"\nroutine\n" * 90 + b"FINAL RESULT: 3 FAILED")

    def test_exact_recovery_and_bounded_excerpt(self):
        from driver.context_evidence import recover
        pack = context_pack.build_context_pack("verify", {}, evidence={"run": self.raw}, evidence_cap=180)
        item = pack.evidence_manifest[0]
        self.assertEqual(recover(item["original"]["sha256"]), self.raw)
        self.assertEqual(item["original"]["bytes"], len(self.raw))
        self.assertEqual(hashlib.sha256(self.raw).hexdigest(), item["original"]["sha256"])
        self.assertIn("FINAL RESULT: 3 FAILED", pack.evidence["run"])
        self.assertIn("ERROR:", pack.evidence["run"])
        self.assertLessEqual(pack.evidence_size_bytes, 180)
        self.assertEqual(pack.evidence_size_bytes, len(pack.evidence["run"].encode()))
        Path(item["original"]["path"]).write_bytes(b"damaged")
        with self.assertRaisesRegex(ValueError, "integrity"):
            recover(item["original"]["sha256"])

    def test_recap_and_replace_keep_one_manifest_per_source(self):
        from driver.context_evidence import recover
        pack = context_pack.build_context_pack("verify", {}, evidence={"log": self.raw}, evidence_cap=300)
        context_pack.add_evidence_to_pack(pack, {"new": b"new"}, evidence_cap=9)
        self.assertLessEqual(pack.evidence_size_bytes, 9)
        self.assertEqual(recover(pack.evidence_manifest[0]["original"]["sha256"]), self.raw)
        context_pack.add_evidence_to_pack(pack, {"log": "replacement"}, evidence_cap=100)
        self.assertEqual(len(pack.evidence_manifest), 2)
        self.assertEqual(pack.evidence, {"log": "replacement", "new": "new"})
        self.assertEqual(pack.evidence_size_bytes, 14)

    def test_buildlog_tail_archives_file_before_newline_conversion(self):
        from driver.context_evidence import recover
        raw = b"old\r\n" * 150 + b"finished\r\n"
        (self.root / "BUILDLOG.md").write_bytes(raw)
        pack = context_pack.build_context_pack("verify", {"buildlog_tail:1": None}, repo_root=str(self.root))
        self.assertEqual(pack.content["buildlog_tail:1"], "finished")
        self.assertEqual(recover(pack.manifest[0]["original"]["sha256"]), raw)

    def test_selector_gets_counts_only_and_ranges_copy_original_data(self):
        from driver import context_evidence
        raw = b"private-name\r\n" * 100 + b"ERROR: expected result\n" * 10 + b"# pass 10\r\n# fail 1\r\n"
        def select(argv, **kwargs):
            choices = json.loads(kwargs["input"])
            self.assertGreater(len(choices), 1)
            self.assertNotIn("private-name", kwargs["input"])
            self.assertNotIn("expected result", kwargs["input"])
            self.assertEqual(argv[-1], "qwen-haiku")
            return subprocess.CompletedProcess(argv, 0, json.dumps({"backend": "haiku", "status": "selected", "index": 1}))
        with patch.object(context_evidence.subprocess, "run", side_effect=select):
            pack = context_pack.build_context_pack("verify", {}, evidence={"run": raw}, evidence_cap=180,
                                                   excerpt_mode="qwen-haiku")
        selection = pack.evidence_manifest[0]["excerpt"]
        self.assertEqual(selection["backend"], "haiku")
        self.assertEqual(pack.evidence["run"], "\n...\n".join(raw[a:b].decode() for a, b in selection["ranges"]))
        self.assertIn("# fail 1", pack.evidence["run"])

    def test_no_model_and_tiny_caps_still_recover_in_fresh_process(self):
        from driver import context_evidence
        with patch.object(context_evidence.subprocess, "run", side_effect=FileNotFoundError):
            pack = context_pack.build_context_pack("test", {}, evidence={"log": self.raw}, evidence_cap=150,
                                                   excerpt_mode="qwen")
        entry = pack.evidence_manifest[0]
        self.assertEqual(entry["excerpt"]["status"], "unavailable")
        output = subprocess.check_output([sys.executable, "-m", "driver.context_evidence", "recover",
                                          entry["original"]["sha256"]], timeout=30)
        self.assertEqual(output, self.raw)
        for cap in (0, 1, 2, 3, 47, 48, 95):
            context_pack.add_evidence_to_pack(pack, {}, evidence_cap=cap)
            self.assertLessEqual(pack.evidence_size_bytes, cap)
            self.assertEqual(context_evidence.recover(entry["original"]["sha256"]), self.raw)

    def test_single_line_buildlog_and_filtered_tracker(self):
        from driver.context_evidence import recover
        raw = b"x" * 9000 + b" END"
        (self.root / "BUILDLOG.md").write_bytes(raw)
        (self.root / "state").mkdir()
        (self.root / "state/tracker.json").write_text(json.dumps({"items": [
            {"id": "closed-private", "status": "closed"}, {"id": "open", "description": "x" * 700}]}))
        pack = context_pack.build_context_pack("test", {"buildlog_tail:3": None, "tracker_open": None},
                                               repo_root=str(self.root), size_cap=180)
        self.assertEqual(recover(pack.manifest[0]["original"]["sha256"]), raw)
        tracker = json.loads(recover(pack.manifest[1]["original"]["sha256"]))
        self.assertEqual([item["id"] for item in tracker], ["open"])

    def test_prompt_exposes_recovery_digest_and_omits_local_blob_path(self):
        from driver.orchestrator_driver import _build_decision_prompt
        pack = context_pack.build_context_pack("test", {}, evidence={"log": self.raw}, evidence_cap=150)
        pointer = pack.evidence_manifest[0]["original"]
        prompt = _build_decision_prompt("test", pack)
        self.assertIn(pointer["sha256"], prompt)
        self.assertNotIn(pointer["path"], prompt)

    def test_recover_rejects_paths_and_rebudget_is_atomic_on_corruption(self):
        from driver.context_evidence import recover
        with self.assertRaises(ValueError):
            recover("../elsewhere")
        pack = context_pack.build_context_pack("test", {}, evidence={"log": self.raw}, evidence_cap=150)
        original_view = pack.evidence.copy()
        Path(pack.evidence_manifest[0]["original"]["path"]).write_bytes(b"damaged")
        with self.assertRaisesRegex(ValueError, "integrity"):
            context_pack.add_evidence_to_pack(pack, {"another": b"more"}, evidence_cap=40)
        self.assertEqual(pack.evidence, original_view)
        self.assertEqual(pack.evidence_size_cap, 150)
