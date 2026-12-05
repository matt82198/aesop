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

    def test_model_menu_selects_a_real_hunk_and_caches_duplicate_fields(self):
        item = {"slug": "s", "prompt": "original", "lastTestOutput": self.log,
                "initialFailedTestOutput": self.log, "ownsFilesDiff": self.diff, "ownsFiles": ["private.py"]}
        raw = (json.dumps({"items": [item, item], "unknown": [1, 1]}, indent=2).replace("\n", "\r\n") + "\r\n").encode()
        calls = []
        def select(choices, mode, operation="context-excerpt"):
            calls.append(operation)
            self.assertEqual(mode, "qwen-haiku")
            self.assertNotIn("parse_header", str(choices))
            self.assertNotIn("private.py", str(choices))
            return (0, "haiku", "selected")
        with patch.object(wave.evidence, "select_index", side_effect=select):
            report = wave.prepare(raw, "qwen-haiku")
        self.assertEqual(calls, ["context-excerpt", "repair-diff"])
        self.assertEqual(wave.evidence.recover(report["source"]["sha256"]), raw)
        self.assertEqual(report["manifest"]["unknown"], [1, 1])
        changed = report["manifest"]["items"][0]
        self.assertIn("+parse_header()", changed["ownsFilesDiff"])
        self.assertNotIn("+normalize_name(", changed["ownsFilesDiff"])
        self.assertIn("# fail 1", changed["lastTestOutput"])
        self.assertEqual(changed["prompt"], item["prompt"])
        self.assertEqual(changed["ownsFiles"], item["ownsFiles"])
        for row in report["selections"]:
            view = report["manifest"]["items"][row["item"]][row["field"]]
            self.assertLessEqual(len(view.encode()), wave.VIEW_BYTES)
            self.assertIn(row["source"]["sha256"], view)
            self.assertEqual(wave.evidence.recover(row["source"]["sha256"]), item[row["field"]].encode())

    def test_small_or_unambiguous_inputs_need_no_model_and_corruption_fails_closed(self):
        with patch.object(wave.evidence.subprocess, "run", side_effect=AssertionError("unexpected inference")):
            raw = b'{ "items" : [{"lastTestOutput":"tiny","unknown":42}] }\r\n'
            report = wave.prepare(raw, "qwen-haiku")
            self.assertEqual(report["manifest"], json.loads(raw))
            self.assertEqual(report["selections"], [])
            d = wave.focus(self.diff.encode(), "diff", b"normalize_name", "qwen-haiku")
            self.assertEqual(d["backend"], "source")
            self.assertIn("+normalize_name(", d["text"])
            binary = b"\xff\x00" * 3000
            d = wave.focus(binary, "diff", b"", "qwen")
            self.assertEqual(d["status"], "no-hunks")
            self.assertLessEqual(len(d["text"].encode()), wave.VIEW_BYTES)
            self.assertEqual(wave.evidence.recover(d["source"]["sha256"]), binary)
            pointer = wave.evidence.seal(raw)
            Path(pointer["path"]).write_bytes(b"corrupt")
            with self.assertRaisesRegex(ValueError, "integrity"):
                wave.prepare(raw, "qwen")

    def test_unavailable_model_uses_best_local_match(self):
        with patch.object(wave.evidence.subprocess, "run", side_effect=FileNotFoundError):
            report = wave.focus(self.diff.encode(), "diff", self.log.encode(), "qwen")
        self.assertEqual(report["status"], "unavailable")
        self.assertIn("+normalize_name(parse_header())", report["text"])
        self.assertEqual(wave.evidence.recover(report["source"]["sha256"]), self.diff.encode())
