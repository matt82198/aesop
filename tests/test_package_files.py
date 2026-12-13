#!/usr/bin/env python3
"""
Regression guard: Assert that all runtime code directories are included in package.json "files" array.

This test prevents the npm packaging bug where runtime directories are inadvertently omitted.
It verifies that:
  1. Every tracked *.py file in runtime directories has a glob pattern in package.json "files"
  2. The driver/*.py pattern is explicitly present (the bug we fixed)
"""

import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path


def _npm_bin() -> str:
    """Resolve the npm executable across Windows and POSIX."""
    if os.name == "nt":
        return shutil.which("npm.cmd") or shutil.which("npm") or "npm.cmd"
    return shutil.which("npm") or "npm"


def _npm_pack_dry_run_paths(repo_root: Path) -> set[str]:
    """Return the set of normalized repo-relative paths reported by npm pack --dry-run --json."""
    with tempfile.TemporaryDirectory(prefix="aesop-npm-cache-") as cache_dir:
        env = dict(os.environ)
        env["npm_config_cache"] = cache_dir
        proc = subprocess.run(
            [_npm_bin(), "pack", "--dry-run", "--json"],
            cwd=str(repo_root),
            env=env,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )
    if proc.returncode != 0:
        raise AssertionError(
            f"npm pack --dry-run --json exited {proc.returncode}: {proc.stderr}"
        )
    idx = proc.stdout.find("[")
    if idx < 0:
        raise AssertionError(f"npm pack --dry-run --json emitted no JSON array: {proc.stdout[:200]}")
    parsed = json.loads(proc.stdout[idx:])
    if not isinstance(parsed, list) or len(parsed) != 1:
        raise AssertionError(f"expected single npm pack entry, got {type(parsed).__name__}")
    return {entry["path"].replace("\\", "/") for entry in parsed[0].get("files", [])}


class TestPackageFiles(unittest.TestCase):
    """Verify package.json includes all runtime code directories and subpackages."""

    def setUp(self):
        """Load package.json and identify tracked runtime directories."""
        repo_root = Path(__file__).parent.parent
        self.package_json_path = repo_root / "package.json"

        with open(self.package_json_path, "r", encoding="utf-8") as f:
            self.package_json = json.load(f)

        self.files_array = self.package_json.get("files", [])
        self.repo_root = repo_root

    def test_driver_py_present(self):
        """Explicitly assert that driver/*.py is in the files array."""
        self.assertIn("driver/*.py", self.files_array,
                      "driver/*.py must be in package.json files array (fixes npm ship bug)")

    def test_all_runtime_dirs_covered(self):
        """
        Assert that every runtime directory with tracked *.py files has a matching glob.

        Runtime directories are those that users must be able to import from.
        Excludes: bench/, tests/, and other dev-only directories.
        """
        runtime_dirs = ["driver", "state_store", "tools", "ui"]

        for dir_name in runtime_dirs:
            dir_path = self.repo_root / dir_name
            if not dir_path.exists():
                continue

            py_files = list(dir_path.glob("*.py"))
            if not py_files:
                # No Python files in this directory; skip it
                continue

            # Check if a matching pattern exists in files array
            patterns = [
                f"{dir_name}/*.py",
                f"{dir_name}/**",
                dir_name,  # catches directory-level includes
            ]

            found = False
            for pattern in patterns:
                if pattern in self.files_array:
                    found = True
                    break

            self.assertTrue(
                found,
                f"Directory '{dir_name}/' has {len(py_files)} tracked Python files "
                f"but no matching glob pattern in package.json files array. "
                f"Add one of: {patterns}"
            )

    def test_no_bench_included(self):
        """Verify that bench/ (dev-only) is NOT included in files."""
        bench_patterns = ["bench/*.py", "bench/**", "bench"]

        for pattern in bench_patterns:
            self.assertNotIn(
                pattern,
                self.files_array,
                f"bench/ should NOT be shipped (dev-only benchmark). "
                f"Pattern '{pattern}' must be removed from files array."
            )

    def test_all_runtime_python_subpackages_packed(self):
        """Assert npm pack ships every runtime Python subpackage and required runtime asset."""
        packed_paths = _npm_pack_dry_run_paths(self.repo_root)
        runtime_dirs = ["driver", "mcp", "state_store", "tools", "ui"]
        dev_only_py = {"tools/event_store/migrate.py"}

        missing_py = []
        for dir_name in runtime_dirs:
            dir_path = self.repo_root / dir_name
            if not dir_path.exists():
                continue
            for py_file in sorted(dir_path.rglob("*.py")):
                if "__pycache__" in py_file.parts:
                    continue
                rel = py_file.relative_to(self.repo_root).as_posix()
                if rel in dev_only_py:
                    continue
                if rel not in packed_paths:
                    missing_py.append(rel)

        self.assertEqual(
            missing_py,
            [],
            f"Runtime Python files omitted from npm pack tarball: {missing_py}",
        )

        # Required non-Python runtime assets loaded by packaged Python modules.
        self.assertIn(
            "tools/event_store/guard/events_append_only.sh",
            packed_paths,
            "tools/event_store/guard/events_append_only.sh must be packed for event_store.init",
        )
        decision_schemas = sorted(
            p.relative_to(self.repo_root).as_posix()
            for p in (self.repo_root / "driver" / "decisions").glob("*.schema.json")
        )
        self.assertGreaterEqual(len(decision_schemas), 6, "Expected driver decision schemas")
        missing_schemas = [s for s in decision_schemas if s not in packed_paths]
        self.assertEqual(
            missing_schemas,
            [],
            f"Driver decision schemas omitted from npm pack tarball: {missing_schemas}",
        )

        # Dev-only shadow corpora, one-time migration scripts, and benchmarks must remain excluded.
        leaked_dev = sorted(
            p for p in packed_paths
            if p.startswith("bench/")
            or p.startswith("driver/decisions/shadow/")
            or p in dev_only_py
        )
        self.assertEqual(leaked_dev, [], f"Dev-only files leaked into npm tarball: {leaked_dev}")

    def test_extracted_tarball_clean_env_cli_smoke(self):
        """Pack, extract into a clean temp dir with stripped PYTHONPATH, and smoke-test CLIs."""
        with tempfile.TemporaryDirectory(prefix="aesop-tarball-smoke-") as tmp:
            tmp_path = Path(tmp)
            pack_env = dict(os.environ)
            pack_env["npm_config_cache"] = str(tmp_path / "npm-cache")
            pack_proc = subprocess.run(
                [_npm_bin(), "pack", "--pack-destination", str(tmp_path)],
                cwd=str(self.repo_root),
                env=pack_env,
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                timeout=120,
            )
            self.assertEqual(
                pack_proc.returncode,
                0,
                f"npm pack failed (rc={pack_proc.returncode}): {pack_proc.stderr}",
            )
            tarballs = list(tmp_path.glob("*.tgz"))
            self.assertEqual(len(tarballs), 1, f"Expected one .tgz in {tmp_path}, found {tarballs}")

            extract_dir = tmp_path / "extracted"
            extract_dir.mkdir()
            with tarfile.open(tarballs[0], "r:gz") as tf:
                try:
                    tf.extractall(path=extract_dir, filter="data")
                except TypeError:
                    tf.extractall(path=extract_dir)

            pkg_root = extract_dir / "package"
            self.assertTrue(pkg_root.is_dir(), f"Extracted package dir missing: {pkg_root}")

            clean_env = dict(os.environ)
            for key in ("PYTHONPATH", "PYTHONHOME", "AESOP_ROOT"):
                clean_env.pop(key, None)

            for script in ("tools/verify_handback.py", "tools/record_acr_verdict.py"):
                res = subprocess.run(
                    [sys.executable, script, "--help"],
                    cwd=str(pkg_root),
                    env=clean_env,
                    capture_output=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=60,
                )
                self.assertEqual(
                    res.returncode,
                    0,
                    f"{script} --help failed in extracted tarball (rc={res.returncode}):\n"
                    f"STDOUT: {res.stdout}\nSTDERR: {res.stderr}",
                )
                self.assertIn("usage:", res.stdout.lower(), f"Missing usage output for {script}")

            probe_code = (
                "import json, pathlib, sys; "
                "sys.path.insert(0, 'tools'); "
                "import event_store.init, event_store.store; "
                "guard = pathlib.Path(event_store.__file__).parent / 'guard' / 'events_append_only.sh'; "
                "assert guard.is_file(), f'missing {guard}'; "
                "schemas = list(pathlib.Path('driver/decisions').glob('*.schema.json')); "
                "assert len(schemas) >= 6, f'only {len(schemas)} schemas'; "
                "[json.loads(p.read_text(encoding='utf-8')) for p in schemas]"
            )
            probe = subprocess.run(
                [sys.executable, "-c", probe_code],
                cwd=str(pkg_root),
                env=clean_env,
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                timeout=60,
            )
            self.assertEqual(
                probe.returncode,
                0,
                f"Extracted tarball runtime probe failed (rc={probe.returncode}):\n"
                f"STDOUT: {probe.stdout}\nSTDERR: {probe.stderr}",
            )


if __name__ == "__main__":
    unittest.main()
