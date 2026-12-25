"""Offline Copilot CLI worker and post-merge verification through the real bridge."""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "driver"))

from agent_driver import CommandResult, WorkerRequest
from backend_config import build_driver, load_backend_config
from wave_bridge import build_manifest_item, dispatch_item
from wave_scheduler import resolve_worker_driver


def response(*entries):
    files = [dict(path=p, contents=c) for p, c in entries]
    return CommandResult(exit_code=0, stdout=json.dumps(dict(
        files=files, summary="fixed", done=True)), stderr="")


class CopilotTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.source = self.root / "add.py"
        self.source.write_text("total = 1 - 2\n", encoding="utf-8")
        (self.root / "check.py").write_text("from add import total\nassert total == 3\n", encoding="utf-8")
        self.item = dict(slug="add", workDir=tmp.name, ownsFiles=["add.py"],
                         prompt="expected 3, got -1", testCmd="python check.py")
        self.config = self.root / "config.json"
        self.config.write_text(json.dumps({"seats": {"worker": {
            "backend": "copilot-cli", "model": "auto", "timeout_s": 31,
        }}}), encoding="utf-8")
        self.driver = build_driver(load_backend_config(self.config))

    def test_wave_runs_one_bounded_call_then_real_test(self):
        driver, error = resolve_worker_driver("copilot-cli", str(self.config), execute=True)
        self.assertIsNone(error)
        self.assertEqual(driver.name, "copilot-cli")
        self.assertEqual(driver.probe_capabilities().recommended_verification_tier, 4)
        item = build_manifest_item(driver, self.item)
        with patch.dict(os.environ, {"GH_TOKEN": "private-test-value"}), patch(
            "copilot_driver.run_shell_bounded", return_value=response(("add.py", "total = 1 + 2\n"))
        ) as run:
            outcome = dispatch_item(driver, item)
        self.assertTrue(outcome["verified"], outcome)
        self.assertEqual(outcome["filesWritten"], ["add.py"])
        run.assert_called_once()
        argv = run.call_args.args[0]
        opts = run.call_args.kwargs
        self.assertEqual(argv[:3], ["gh", "copilot", "--"])
        self.assertEqual(argv[argv.index("--model") + 1], "auto")
        self.assertNotIn("--allow-all-tools", argv)
        self.assertEqual(argv.count("--available-tools"), 1)
        self.assertEqual(argv[argv.index("--available-tools") + 1], "none")
        self.assertEqual(argv.count("--deny-tool"), 1)
        deny = argv.index("--deny-tool") + 1
        self.assertEqual(argv[deny:deny + 4], ["shell", "write", "read", "url"])
        self.assertNotIn(self.item["prompt"], " ".join(argv))
        self.assertIn(self.item["prompt"], opts["input_text"])
        self.assertIn("total = 1 - 2", opts["input_text"])
        self.assertNotIn("GH_TOKEN", opts["env"])
        self.assertFalse(opts["shell"])
        self.assertNotEqual(Path(opts["cwd"]), self.root)
        self.assertEqual(opts["timeout_s"], 31)

    def test_claimed_fix_does_not_override_failed_test(self):
        with patch("copilot_driver.run_shell_bounded",
                   return_value=response(("add.py", "total = 0\n"))) as run:
            result = dispatch_item(self.driver, self.item)
        self.assertFalse(result["verified"])
        self.assertEqual(result["testExit"], 1)
        run.assert_called_once()

    def test_refusals_never_write_or_retry(self):
        for reply in (
            response(("add.py", "total = 3"), ("check.py", "")),
            response(("add.py", "total = ")),
            response(("add.py", "total = 2"), ("add.py", "total = 3")),
            CommandResult(0, '{"files": [{"path":"add.py","contents":"oops"}]}', ""),
            CommandResult(0, "done", ""),
            CommandResult(124, "", "timeout"),
            CommandResult(127, "", "missing"),
            CommandResult(1, "", "Access denied by policy settings: private-test-value"),
        ):
            with self.subTest(reply=reply), patch("copilot_driver.run_shell_bounded", return_value=reply) as run:
                result = dispatch_item(self.driver, self.item)
                self.assertFalse(result["ok"])
                self.assertIsNone(result["testExit"])
                self.assertNotIn("private-test-value", result["error"])
                run.assert_called_once()
                self.assertEqual(self.source.read_text(encoding="utf-8"), "total = 1 - 2\n")

    def test_option_and_model_validation(self):
        for bad in (dict(provider="ollama"), dict(model="--yolo"), dict(timeout_s=0)):
            with self.assertRaises(ValueError):
                build_driver({"seats": {"worker": dict(backend="copilot-cli", **bad)}})
        with patch("copilot_driver.run_shell_bounded") as run:
            result = self.driver.dispatch_worker(WorkerRequest(
                "test", ("add.py",), str(self.root), model="--yolo"))
            self.assertFalse(result.ok)
            run.assert_not_called()

    def test_one_shot_uses_real_stdin_and_local_verification(self):
        import io
        from contextlib import redirect_stdout
        from copilot_driver import main
        from proc_util import run_shell_bounded

        # Simulate only the git state and gh executable. Keep the actual pipe,
        # worker, patch checks, file write and local test command.
        (self.root / ".git").write_text("gitdir: fixture", encoding="utf-8")
        calls = []

        def run(argv, **kwargs):
            if argv[0] == "git":
                return CommandResult(0, "fix/add" if argv[1] == "branch" else "")
            calls.append(argv)
            reply = response(("add.py", "total = 1 + 2\n")).stdout
            code = f"import sys; assert 'broken total' in sys.stdin.read(); print({reply!r})"
            return run_shell_bounded([sys.executable, "-c", code], **kwargs)

        out = io.StringIO()
        with patch("copilot_driver.run_shell_bounded", side_effect=run), \
                patch("copilot_driver.Path.cwd", return_value=self.root), \
                patch("sys.stdin", io.StringIO("broken total")), redirect_stdout(out):
            status = main(["--file", "add.py", "--test", "python check.py"])
        self.assertEqual(status, 0, out.getvalue())
        self.assertTrue(json.loads(out.getvalue())["verified"])
        self.assertEqual(len(calls), 1)
        self.assertNotIn("--model", calls[0])

    def test_worktree_checks_ignore_inherited_git_env(self):
        import io
        from copilot_driver import main
        from wave_checks import git_output

        other = self.root / "other"
        git_output(self.root, "init", "-q", "-b", "feature", str(other))
        env = {"GIT_DIR": str(other / ".git"), "GIT_WORK_TREE": str(other),
               "GIT_INDEX_FILE": str(other / ".git" / "index")}
        for branch in ("main", "dirty"):
            target = self.root / branch
            git_output(self.root, "init", "-q", "-b", branch,
                       "--separate-git-dir", str(self.root / (branch + ".git")), str(target))
            if branch == "dirty":
                (target / "add.py").write_text("broken", encoding="utf-8")
            with self.subTest(branch=branch), patch.dict(os.environ, env), \
                    patch("copilot_driver.Path.cwd", return_value=target), \
                    patch("sys.stdin", io.StringIO("failed")), patch("sys.stderr", io.StringIO()) as err, \
                    patch("wave_bridge.dispatch_item", return_value={"verified": True}) as dispatch:
                with self.assertRaises(SystemExit):
                    main(["--file", "add.py", "--test", "python check.py"])
                self.assertIn("a clean feature branch is required", err.getvalue())
                dispatch.assert_not_called()

    def test_no_dispatch_on_main_dirty_or_missing_input(self):
        import io
        from copilot_driver import main

        (self.root / ".git").write_text("gitdir: fixture", encoding="utf-8")
        for branch, status, failure in (("main", "", "failed"), ("fix/a", " M add.py", "failed"),
                                        ("fix/a", "", ""), ("fix/a", "", "x" * 16001)):
            with self.subTest(branch=branch), patch("copilot_driver.Path.cwd", return_value=self.root), \
                    patch("sys.stdin", io.StringIO(failure)), patch("sys.stderr", io.StringIO()), \
                    patch("copilot_driver.run_shell_bounded", side_effect=[
                        CommandResult(0, branch), CommandResult(0, status)]) as run:
                with self.assertRaises(SystemExit) as error:
                    main(["--file", "add.py", "--test", "python check.py"])
                self.assertEqual(error.exception.code, 2)
                self.assertEqual(run.call_count, 2)
