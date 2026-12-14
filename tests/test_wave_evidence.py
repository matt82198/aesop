"""Behavior of worker evidence at the manifest/selector boundary."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from driver import wave_evidence as wave


class WaveEvidenceTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        env = patch.dict(os.environ, {"AESOP_CAS_ROOT": root.name})
        env.start()
        self.addCleanup(env.stop)
        self.log = "noise\r\n" * 800 + "AssertionError: parse_header normalize_name\r\n# fail 1\r\n"
        self.diff = ("diff --git a/private.py b/private.py\r\n@@ -1 +1 @@\r\n-old\r\n+parse_header()\r\n"
                     "@@ -8 +8 @@\r\n-before\r\n+normalize_name(parse_header())\r\n" + " unchanged\r\n" * 600)

    def test_local_rank_selects_a_real_hunk_and_caches_duplicate_fields(self):
        item = {"slug": "s", "prompt": "original", "lastTestOutput": self.log,
                "initialFailedTestOutput": self.log, "ownsFilesDiff": self.diff, "ownsFiles": ["private.py"]}
        raw = (json.dumps({"items": [item, item], "unknown": [1, 1]}, indent=2).replace("\n", "\r\n") + "\r\n").encode()
        with patch.object(wave.evidence, "select_index", side_effect=AssertionError("unexpected model menu")), \
                patch.object(wave, "focus", wraps=wave.focus) as focus:
            report = wave.prepare(raw)
        self.assertEqual(focus.call_count, 2)
        self.assertEqual(wave.evidence.recover(report["source"]["sha256"]), raw)
        self.assertEqual(report["manifest"]["unknown"], [1, 1])
        changed = report["manifest"]["items"][0]
        self.assertNotIn("+parse_header()", changed["ownsFilesDiff"])
        self.assertIn("+normalize_name(parse_header())", changed["ownsFilesDiff"])
        self.assertIn("# fail 1", changed["lastTestOutput"])
        self.assertEqual(changed["prompt"], item["prompt"])
        self.assertEqual(changed["ownsFiles"], item["ownsFiles"])
        self.assertEqual(
            [(row["item"], row["field"]) for row in report["selections"]],
            [
                (0, "initialFailedTestOutput"), (0, "lastTestOutput"), (0, "ownsFilesDiff"),
                (1, "initialFailedTestOutput"), (1, "lastTestOutput"), (1, "ownsFilesDiff"),
            ],
        )
        for row in report["selections"]:
            view = report["manifest"]["items"][row["item"]][row["field"]]
            self.assertLessEqual(len(view.encode()), wave.VIEW_BYTES)
            self.assertIn(row["source"]["sha256"], view)
            self.assertEqual(wave.evidence.recover(row["source"]["sha256"]), item[row["field"]].encode())

    def test_small_or_unambiguous_inputs_need_no_model_and_corruption_fails_closed(self):
        with patch.object(wave.evidence.subprocess, "run", side_effect=AssertionError("unexpected inference")):
            raw = b'{ "items" : [{"lastTestOutput":"tiny","unknown":42}] }\r\n'
            report = wave.prepare(raw)
            self.assertEqual(report["manifest"], json.loads(raw))
            self.assertEqual(report["selections"], [])
            d = wave.focus(self.diff.encode(), "diff", b"normalize_name")
            self.assertEqual(d["backend"], "source")
            self.assertIn("+normalize_name(", d["text"])
            binary = b"\xff\x00" * 3000
            d = wave.focus(binary, "diff", b"")
            self.assertEqual(d["status"], "no-hunks")
            self.assertLessEqual(len(d["text"].encode()), wave.VIEW_BYTES)
            self.assertEqual(wave.evidence.recover(d["source"]["sha256"]), binary)
            pointer = wave.evidence.seal(raw)
            Path(pointer["path"]).write_bytes(b"corrupt")
            with self.assertRaisesRegex(ValueError, "integrity"):
                wave.prepare(raw)

    def test_equal_hunks_pick_first_in_source_order(self):
        raw = b"diff --git a/x b/x\n@@ -1 +1 @@\n-old\n+first\n@@ -9 +9 @@\n-old\n+later\n"
        with patch.object(wave.evidence, "select_index", side_effect=AssertionError("unexpected model menu")):
            view, meta = wave.diff_view(raw, b"", 512)
        self.assertEqual(meta["status"], "deterministic")
        self.assertIn("+first", view)
        self.assertNotIn("+later", view)
        for cap in (-5, 0, 1, 10, 40, 200):
            bounded, _ = wave.diff_view(raw, b"", cap)
            self.assertLessEqual(len(bounded.encode()), max(0, cap))
