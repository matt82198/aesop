"""Unit and CLI tests for recoverable context evidence sealing and excerpting."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from driver import context_evidence


class ContextEvidenceUnitTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        env = patch.dict(os.environ, {"AESOP_CAS_ROOT": temp.name, "AESOP_CONTEXT_EXCERPT": "source"})
        env.start()
        self.addCleanup(env.stop)
        self.raw = (b"routine\r\n" * 90 + b"ERROR: repeated\r\n" * 12
                    + "caf\u00e9".encode() + b"\xff\x00" + b"\nroutine\n" * 90 + b"FINAL RESULT: 3 FAILED")

    def test_seal_and_recover_round_trip_and_integrity_guards(self):
        ref = context_evidence.seal(self.raw)
        self.assertEqual(ref["bytes"], len(self.raw))
        self.assertEqual(ref["sha256"], hashlib.sha256(self.raw).hexdigest())
        self.assertEqual(context_evidence.recover(ref["sha256"]), self.raw)
        with self.assertRaises(ValueError):
            context_evidence.recover("../elsewhere")
        Path(ref["path"]).write_bytes(b"damaged")
        with self.assertRaisesRegex(ValueError, "integrity"):
            context_evidence.recover(ref["sha256"])

    def test_excerpt_selector_gets_counts_only_and_copies_source_bytes(self):
        raw = b"private-name\r\n" * 100 + b"ERROR: expected result\n" * 10 + b"# pass 10\r\n# fail 1\r\n"

        def select(argv, **kwargs):
            choices = json.loads(kwargs["input"])
            self.assertGreater(len(choices), 1)
            self.assertNotIn("private-name", kwargs["input"])
            self.assertNotIn("expected result", kwargs["input"])
            self.assertEqual(argv[-1], "qwen-haiku")
            return subprocess.CompletedProcess(
                argv, 0, json.dumps({"backend": "haiku", "status": "selected", "index": 1}),
            )

        with patch.object(context_evidence.subprocess, "run", side_effect=select):
            view, meta = context_evidence.excerpt(raw, 180, "qwen-haiku")
        self.assertEqual(meta["backend"], "haiku")
        self.assertEqual(meta["status"], "selected")
        self.assertEqual(view, "\n...\n".join(raw[a:b].decode() for a, b in meta["ranges"]))
        self.assertIn("# fail 1", view)
        self.assertLessEqual(len(view.encode("utf-8")), 180)

    def test_unavailable_selector_and_tiny_caps_keep_utf8_budget(self):
        with patch.object(context_evidence.subprocess, "run", side_effect=FileNotFoundError):
            view, meta = context_evidence.excerpt(self.raw, 150, "qwen")
        self.assertEqual(meta["backend"], "source")
        self.assertEqual(meta["status"], "unavailable")
        self.assertIn("FINAL RESULT: 3 FAILED", view)
        self.assertIn("ERROR:", view)
        self.assertLessEqual(len(view.encode("utf-8")), 150)
        for cap in (0, 1, 2, 3, 47, 48, 95):
            bounded, _ = context_evidence.excerpt(self.raw, cap, "source")
            self.assertLessEqual(len(bounded.encode("utf-8")), cap)
        with self.assertRaises(ValueError):
            context_evidence.excerpt(self.raw, 100, "invalid")

    def test_cli_pack_and_recover_direct_and_module_round_trip(self):
        script = Path(__file__).resolve().parents[1] / "driver" / "context_evidence.py"
        env = dict(os.environ, AESOP_CAS_ROOT=str(self.root), AESOP_CONTEXT_EXCERPT="source")
        proc = subprocess.run(
            [sys.executable, str(script), "pack", "--cap", "128"],
            input=self.raw, capture_output=True, env=env, timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", errors="replace"))
        payload = json.loads(proc.stdout.decode("utf-8"))
        entry = payload["evidence_manifest"][0]
        self.assertTrue(entry["truncated"])
        self.assertLessEqual(len(payload["evidence"]["log"].encode("utf-8")), 128)
        digest = entry["original"]["sha256"]

        recovered = subprocess.check_output(
            [sys.executable, "-m", "driver.context_evidence", "recover", digest], env=env, timeout=30,
        )
        self.assertEqual(recovered, self.raw)

        out_path = self.root / "restored.bin"
        subprocess.run(
            [sys.executable, "-m", "driver.context_evidence", "recover", digest, "--output", str(out_path)],
            env=env, check=True, timeout=30,
        )
        self.assertEqual(out_path.read_bytes(), self.raw)

        missing = subprocess.run(
            [sys.executable, "-m", "driver.context_evidence", "recover", "0" * 64],
            env=env, capture_output=True, timeout=30,
        )
        self.assertEqual(missing.returncode, 2)

    def test_package_init_assigns_temp_cas_root_over_inherited_or_empty_env(self):
        repo = Path(__file__).resolve().parents[1]
        inherited = str(self.root / "inherited-live-cas")
        env_inherited = dict(os.environ, AESOP_CAS_ROOT=inherited)
        env_inherited.pop("AESOP_TEST_CONDUCTOR_ROOT_PINNED", None)
        env_inherited.pop("AESOP_TEST_CAS_ROOT_PINNED", None)
        proc1 = subprocess.run(
            [sys.executable, "-c", "import os, tests; print(os.environ['AESOP_CAS_ROOT'])"],
            cwd=str(repo), env=env_inherited, capture_output=True, encoding="utf-8", errors="replace", timeout=30,
        )
        self.assertEqual(proc1.returncode, 0, proc1.stderr)
        assigned1 = proc1.stdout.strip()
        self.assertTrue(assigned1)
        self.assertNotEqual(assigned1, inherited)
        self.assertEqual(Path(assigned1).name, "test-cas")

        env_empty = dict(os.environ, AESOP_CAS_ROOT="", AESOP_TEST_CAS_ROOT_PINNED="1")
        proc2 = subprocess.run(
            [sys.executable, "-c", "import os, tests; print(os.environ['AESOP_CAS_ROOT'])"],
            cwd=str(repo), env=env_empty, capture_output=True, encoding="utf-8", errors="replace", timeout=30,
        )
        self.assertEqual(proc2.returncode, 0, proc2.stderr)
        assigned2 = proc2.stdout.strip()
        self.assertTrue(assigned2)
        self.assertEqual(Path(assigned2).name, "test-cas")
class ContextPackWiringTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        env = patch.dict(os.environ, {"AESOP_CAS_ROOT": temp.name, "AESOP_CONTEXT_EXCERPT": "source"})
        env.start()
        self.addCleanup(env.stop)
        self.raw = (b"routine\r\n" * 90 + b"ERROR: repeated\r\n" * 12
                    + "caf\u00e9".encode() + b"\xff\x00" + b"\nroutine\n" * 90 + b"FINAL RESULT: 3 FAILED")

    def test_build_and_add_evidence_seal_and_recover_exact_bytes(self):
        from driver import context_pack
        pack = context_pack.build_context_pack("verify", {}, evidence={"run": self.raw}, evidence_cap=180)
        item = pack.evidence_manifest[0]
        self.assertEqual(context_evidence.recover(item["original"]["sha256"]), self.raw)
        self.assertIn("FINAL RESULT: 3 FAILED", pack.evidence["run"])
        self.assertIn("ERROR:", pack.evidence["run"])
        self.assertLessEqual(pack.evidence_size_bytes, 180)
        context_pack.add_evidence_to_pack(pack, {"new": b"new"}, evidence_cap=9)
        self.assertLessEqual(pack.evidence_size_bytes, 9)
        self.assertEqual(context_evidence.recover(pack.evidence_manifest[0]["original"]["sha256"]), self.raw)
        context_pack.add_evidence_to_pack(pack, {"run": "replacement"}, evidence_cap=100)
        self.assertEqual(pack.evidence, {"run": "replacement", "new": "new"})
        self.assertEqual(pack.evidence_size_bytes, 14)

    def test_prompt_exposes_recovery_digest_and_omits_local_blob_path(self):
        from driver import context_pack
        from driver.orchestrator_driver import _build_decision_prompt
        pack = context_pack.build_context_pack("test", {}, evidence={"log": self.raw}, evidence_cap=150)
        pointer = pack.evidence_manifest[0]["original"]
        prompt = _build_decision_prompt("test", pack)
        self.assertIn(pointer["sha256"], prompt)
        self.assertNotIn(pointer["path"], prompt)

    def test_rebudget_is_atomic_on_corrupted_blob(self):
        from driver import context_pack
        pack = context_pack.build_context_pack("test", {}, evidence={"log": self.raw}, evidence_cap=150)
        original_view = pack.evidence.copy()
        Path(pack.evidence_manifest[0]["original"]["path"]).write_bytes(b"damaged")
        with self.assertRaisesRegex(ValueError, "integrity"):
            context_pack.add_evidence_to_pack(pack, {"another": b"more"}, evidence_cap=40)
        self.assertEqual(pack.evidence, original_view)
        self.assertEqual(pack.evidence_size_cap, 150)
