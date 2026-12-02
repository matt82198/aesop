#!/usr/bin/env python3
"""
Tests for launch_tui.py — portable git-bash resolver.
"""

import unittest
from unittest import mock
from pathlib import Path
import sys
import os
import tempfile

# Add parent directory to path so we can import launch_tui
sys.path.insert(0, str(Path(__file__).parent.parent / "tools"))

import launch_tui  # noqa: E402
from launch_tui import (  # noqa: E402
    _script_match_patterns,
    find_bash_process_by_script,
    resolve_git_bash_path,
)


class TestResolveGitBashPath(unittest.TestCase):
    """Test portable git-bash resolver with priority order."""

    def test_env_var_wins(self):
        """env var AESOP_GIT_BASH should be returned first."""
        env_path = r"C:\Custom\git-bash.exe"
        with mock.patch.dict(os.environ, {"AESOP_GIT_BASH": env_path}):
            with mock.patch("os.path.exists", return_value=True):
                result = resolve_git_bash_path()
                self.assertEqual(result, env_path)

    def test_which_git_bash_second(self):
        """shutil.which('git-bash') should be tried second."""
        which_path = r"C:\SomeLocation\git-bash.exe"
        with mock.patch.dict(os.environ, {}, clear=True):
            with mock.patch("shutil.which") as mock_which:
                with mock.patch("os.path.exists", return_value=True):
                    # which('git-bash') succeeds
                    mock_which.side_effect = lambda x: (
                        which_path if x == "git-bash" else None
                    )
                    result = resolve_git_bash_path()
                    self.assertEqual(result, which_path)

    def test_git_derived_third(self):
        """Derive from which('git') -> ../git-bash.exe on Windows."""
        git_path = r"C:\Program Files\Git\cmd\git.exe"
        expected_bash = r"C:\Program Files\Git\git-bash.exe"
        with mock.patch.dict(os.environ, {}, clear=True):
            with mock.patch("shutil.which") as mock_which:
                with mock.patch("os.path.exists", return_value=True):
                    # which('git-bash') fails, which('git') succeeds
                    mock_which.side_effect = lambda x: (
                        git_path if x == "git" else None
                    )
                    result = resolve_git_bash_path()
                    # The derived path should be from git_path's parent + git-bash.exe
                    # git_path: C:\Program Files\Git\cmd\git.exe
                    # parent: C:\Program Files\Git\cmd
                    # parent.parent: C:\Program Files\Git
                    # git-bash.exe: C:\Program Files\Git\git-bash.exe
                    self.assertEqual(result, expected_bash)

    def test_default_fallback(self):
        """Default hardcoded path as last resort."""
        default_path = r"C:\Program Files\Git\git-bash.exe"
        with mock.patch.dict(os.environ, {}, clear=True):
            with mock.patch("shutil.which", return_value=None):
                with mock.patch("os.path.exists", return_value=True):
                    result = resolve_git_bash_path()
                    self.assertEqual(result, default_path)

    def test_none_found_error(self):
        """Clear error message when nothing is found."""
        with mock.patch.dict(os.environ, {}, clear=True):
            with mock.patch("shutil.which", return_value=None):
                with mock.patch("os.path.exists", return_value=False):
                    with self.assertRaises(FileNotFoundError) as cm:
                        resolve_git_bash_path()
                    error_msg = str(cm.exception)
                    # Check that error message is informative
                    self.assertIn("git-bash.exe not found", error_msg)
                    self.assertIn("Tried (in order)", error_msg)
                    # Should include the default fallback path
                    self.assertIn("C:\\Program Files\\Git", error_msg)


class TestFindBashProcessShellOnly(unittest.TestCase):
    """Prove find_bash_process_by_script uses /proc, bash, or ps -- never PowerShell."""

    def test_proc_scan_finds_matching_bash_and_prefers_winpid(self):
        import tempfile

        with tempfile.TemporaryDirectory() as proc_dir:
            p1 = Path(proc_dir) / "4201"
            p1.mkdir()
            script = str(Path(proc_dir) / "tui.sh")
            (p1 / "cmdline").write_bytes(f"/usr/bin/bash\x00{script}\x00".encode("utf-8"))
            (p1 / "winpid").write_text("9876\n", encoding="utf-8")

            pid = find_bash_process_by_script(script, proc_root=proc_dir)
            self.assertEqual(pid, 9876)

    def test_windows_fallback_uses_bash_never_powershell(self):
        seen_cmds = []

        def fake_run(cmd, **kwargs):
            seen_cmds.append(cmd)
            res = mock.Mock()
            res.returncode = 0
            res.stdout = "5432\n"
            return res

        with mock.patch("launch_tui.os.name", "nt"), mock.patch(
            "launch_tui._resolve_bash_cli", return_value="/usr/bin/bash"
        ), mock.patch("launch_tui.subprocess.run", side_effect=fake_run):
            pid = find_bash_process_by_script("D:\\demo\\run.sh", proc_root="")
            self.assertEqual(pid, 5432)
            self.assertEqual(len(seen_cmds), 1)
            self.assertNotIn("powershell", seen_cmds[0][0].lower())
            self.assertIn("bash", seen_cmds[0][0].lower())

        patterns = _script_match_patterns("D:\\demo\\run.sh")
        self.assertTrue(any(p.startswith("/d/") for p in patterns))


class TestBashIdentityIsArgv0NotArguments(unittest.TestCase):
    """ACR P1: a non-bash process whose ARGUMENTS name the script is not bash; the probe never returns itself."""

    def test_editor_with_script_in_arguments_is_not_bash(self):
        """vim /tmp/bash-tools/start.sh must not be reported as the bash process running start.sh."""
        with tempfile.TemporaryDirectory() as proc_dir:
            script = str(Path(proc_dir) / "bash-tools" / "start.sh")
            p1 = Path(proc_dir) / "5001"
            p1.mkdir()
            (p1 / "cmdline").write_bytes(b"vim\x00" + script.encode("utf-8") + b"\x00")
            self.assertIsNone(find_bash_process_by_script(script, proc_root=proc_dir))

    def test_proc_scan_never_returns_own_pid(self):
        """The Python process itself is never the answer, even when its cmdline names bash and the script."""
        with tempfile.TemporaryDirectory() as proc_dir:
            script = str(Path(proc_dir) / "run.sh")
            p1 = Path(proc_dir) / str(os.getpid())
            p1.mkdir()
            (p1 / "cmdline").write_bytes(f"bash\x00{script}\x00".encode("utf-8"))
            self.assertIsNone(find_bash_process_by_script(script, proc_root=proc_dir))

    def test_ps_fallback_matches_argv0_only(self):
        """The ps fallback must not treat a non-bash argv[0] as bash because the arguments mention bash."""
        script = str(Path(tempfile.gettempdir()) / "bash-tools" / "start.sh")
        res = mock.Mock(returncode=0, stdout=f"4242 vim {script}\n")
        with mock.patch("launch_tui.os.name", "posix"), mock.patch(
            "launch_tui.subprocess.run", return_value=res
        ):
            self.assertIsNone(find_bash_process_by_script(script, proc_root=""))

    def test_windows_probe_ignores_its_own_process(self):
        """The bash probe's own cmdline names the target; it must not report its own PID."""
        script = str(Path(tempfile.gettempdir()) / "aesop-probe-no-such-dir-7c1f" / "run.sh")
        bash_bin = launch_tui._resolve_bash_cli()
        with mock.patch("launch_tui.os.name", "nt"), mock.patch(
            "launch_tui._resolve_bash_cli", return_value=bash_bin
        ):
            self.assertIsNone(find_bash_process_by_script(script, proc_root=""))


class TestResolveBashCliRejectsWslLauncher(unittest.TestCase):
    """A WSL bash.exe on PATH reads WSL's process table; the probe must never use it."""

    WSL_SYSTEM32 = r"C:\Windows\System32\bash.exe"
    WSL_STORE = r"C:\ProgramData\Microsoft\WindowsApps\bash.exe"
    GIT_BASH = r"C:\Program Files\Git\bin\bash.exe"

    def test_wsl_system32_on_path_falls_through_to_git_bash(self):
        with mock.patch("launch_tui.shutil.which", side_effect=lambda x: self.WSL_SYSTEM32 if x == "bash" else None), \
                mock.patch("launch_tui.os.path.exists", return_value=True):
            self.assertEqual(launch_tui._resolve_bash_cli(), self.GIT_BASH)

    def test_wsl_windowsapps_alias_on_path_falls_through_to_git_bash(self):
        with mock.patch("launch_tui.shutil.which", side_effect=lambda x: self.WSL_STORE if x == "bash" else None), \
                mock.patch("launch_tui.os.path.exists", return_value=True):
            self.assertEqual(launch_tui._resolve_bash_cli(), self.GIT_BASH)

    def test_only_wsl_available_reports_unknown(self):
        present = {self.WSL_SYSTEM32}
        with mock.patch("launch_tui.shutil.which", side_effect=lambda x: self.WSL_SYSTEM32 if x == "bash" else None), \
                mock.patch("launch_tui.os.path.exists", side_effect=lambda p: p in present):
            self.assertIsNone(launch_tui._resolve_bash_cli())

    def test_probe_does_not_scan_when_bash_unknown(self):
        """With no usable bash the probe reports None and never runs a process-table scan."""
        calls = []
        with mock.patch("launch_tui._resolve_bash_cli", return_value=None), \
                mock.patch("launch_tui.os.name", "nt"), \
                mock.patch("launch_tui.subprocess.run", side_effect=lambda *a, **k: calls.append(a) or None):
            self.assertIsNone(find_bash_process_by_script("D:\\demo\\run.sh", proc_root=""))
        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
