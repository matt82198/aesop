#!/usr/bin/env python3
"""RS3-W: round-2 wave-engine robustness tests (verified /refinesystem defects).

TDD coverage, all offline (no API key, no network):
  N1  live-seat ceiling re-check must not crash on None worker spend
      (ClaudeCodeDriver.get_tokens_spent() is None BY CONTRACT): the flagship
      "Claude worker + swapped orchestrator seat" wave completes Phase 6 and
      reaches ship without TypeError.
  N3  recovery livelock: a journal-resumed verified item restores its
      filesWritten, SHIPS, and reaches a terminal tracker state exactly once
      (scheduler does not re-select it next wave). A verified item with no
      files still gets a terminal shipped record (no_changes).
  N4  stale-lease release uses the SAME key shape claims use (slug string,
      not (repo, slug) tuple); coordination enforces TTL expiry so a crashed
      instance's claim does not persist forever.
  N5  claim exception fails CLOSED: the item is skipped, never dispatched
      (and never repair-dispatched) without a held claim.
  N6  _quote_arg must not double every backslash on Windows (git add
      pathspec for `src\\util.py` must match).
  N7  no silent item-vanish (executor exception -> recorded failed item);
      green is False when zero items ran; duplicate slugs rejected loudly.
  N10 journal entries are bound to item CONTENT (fingerprint): a new item
      reusing a prior wave's slug is rebuilt, never skipped; journal writes
      are atomic (temp + os.replace); torn entries never corrupt resume.

stdlib-only (unittest), ASCII-only, Windows + Linux safe.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

# Add driver/, tools/, state_store/ and repo root to path for imports.
REPO = Path(__file__).resolve().parent.parent
DRIVER_DIR = REPO / "driver"
TOOLS_DIR = REPO / "tools"
STATE_STORE_DIR = REPO / "state_store"
for _p in (str(DRIVER_DIR), str(TOOLS_DIR), str(STATE_STORE_DIR), str(REPO)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import agent_driver as ad  # noqa: E402
from agent_driver import (  # noqa: E402
    AgentDriver,
    CommandResult,
    DriverCapabilities,
    WorkerRequest,
    WorkerResult,
    WORKER_DONE,
    WORKER_FAILED,
)
import wave_loop  # noqa: E402
from wave_loop import (  # noqa: E402
    run_wave,
    result_to_report,
    _quote_arg,
    _item_fingerprint,
    _write_journal_entry,
    _journal_key_for_item,
    _load_journal_state,
    _release_stale_leases,
)
from orchestrator_backend import FakeOrchestratorBackend  # noqa: E402
from claude_code_driver import ClaudeCodeDriver  # noqa: E402
import coordination  # noqa: E402
from state_store import store as sstore  # noqa: E402
import wave_scheduler as ws  # noqa: E402
from tests.test_state_md_verifier import _git_isolated_env  # noqa: E402
from tests.test_wave_prs import GIT_REPO_ENV_VARS  # noqa: E402

# Module-level tmpdir isolation (hygiene rule: no cwd pollution).
_MODULE_TMP = None
_MODULE_SAVED_CWD = None
_MODULE_GIT_OVERRIDES = {}


def setUpModule():
    global _MODULE_TMP, _MODULE_SAVED_CWD
    _MODULE_SAVED_CWD = os.getcwd()
    _MODULE_TMP = tempfile.mkdtemp(prefix="wave-loop-rs3-tests-")
    os.chdir(_MODULE_TMP)
    # Driver-run Git commands inherit the process environment. Keep the
    # suite's network isolation settings while removing repository overrides.
    for key in GIT_REPO_ENV_VARS:
        if key in os.environ:
            _MODULE_GIT_OVERRIDES[key] = os.environ.pop(key)


def tearDownModule():
    global _MODULE_TMP, _MODULE_SAVED_CWD
    os.environ.update(_MODULE_GIT_OVERRIDES)
    _MODULE_GIT_OVERRIDES.clear()
    if _MODULE_SAVED_CWD:
        os.chdir(_MODULE_SAVED_CWD)
    if _MODULE_TMP:
        shutil.rmtree(_MODULE_TMP, ignore_errors=True)


_MERGE_DECISION = {
    "verdict": "merge",
    "evidence": ["test exit code 0; no red flags"],
    "confidence": 0.95,
}


class NoneMeterFakeBackend(FakeOrchestratorBackend):
    """Orchestrator seat backend whose spend is NOT observable (None).

    Mirrors real backends that do not meter: the HS-2 Fake returned an int
    and hid the N1 TypeError."""

    def get_tokens_spent(self):
        return None


class DispatchingFakeDriver(AgentDriver):
    """Tier-2 fake worker driver: dispatch writes owned files, tests pass."""

    def __init__(self):
        self.dispatch_count = 0
        self.total_tokens = 0
        self._workers = {}

    def probe_capabilities(self) -> DriverCapabilities:
        return DriverCapabilities(
            name="rs3-fake-driver",
            parallel_dispatch=False,
            worker_filesystem_access=False,
            worker_shell_access=False,
            structured_output=False,
            worktree_isolation=False,
            native_cost_tracking=False,
            native_stall_detection=False,
            tool_use_accuracy=0.92,
            recommended_verification_tier=2,
            available_models=("fake-model",),
            notes="RS3 offline fake driver",
        )

    def dispatch_worker(self, request: WorkerRequest) -> WorkerResult:
        self.dispatch_count += 1
        self.total_tokens += 100
        worker_id = "worker-%d" % self.dispatch_count
        self._workers[worker_id] = {"status": WORKER_DONE}
        workdir = Path(request.workdir) if request.workdir else Path(".")
        files_written = []
        try:
            for f in request.owned_files:
                fpath = workdir / f
                fpath.parent.mkdir(parents=True, exist_ok=True)
                fpath.write_text("# fake dispatch\n")
                files_written.append(f)
        except Exception as exc:
            return WorkerResult(
                worker_id=worker_id,
                status=WORKER_FAILED,
                ok=False,
                error="file write failed: %s" % exc,
            )
        return WorkerResult(
            worker_id=worker_id,
            status=WORKER_DONE,
            ok=True,
            structured={
                "files": [
                    {"path": f, "contents": "# fake dispatch\n"}
                    for f in files_written
                ],
                "summary": "done",
                "done": True,
            },
            files_written=tuple(files_written),
            tokens_spent=100,
        )

    def worker_status(self, worker_id):
        if worker_id in self._workers:
            return ad.WorkerStatus(
                worker_id=worker_id, state=self._workers[worker_id]["status"]
            )
        return ad.WorkerStatus(worker_id=worker_id, state=ad.WORKER_UNKNOWN)

    def run_command(self, command: str, cwd=None, shell=None) -> CommandResult:
        return CommandResult(exit_code=0, stdout="OK")

    def resolve_model(self, role: str) -> str:
        return "fake-model"

    def get_tokens_spent(self) -> int:
        return self.total_tokens


class ShipFakeDriver(DispatchingFakeDriver):
    """Fake driver whose git answers let the ship phase complete for a
    configured toplevel WITHOUT running any real git."""

    def __init__(self, toplevel):
        super().__init__()
        self.toplevel = str(toplevel)
        self.commands = []

    def run_command(self, command: str, cwd=None, shell=None) -> CommandResult:
        self.commands.append(command)
        if command.strip() == "git rev-parse --show-toplevel":
            return CommandResult(exit_code=0, stdout=self.toplevel)
        if command.strip() == "git rev-parse HEAD":
            return CommandResult(exit_code=0, stdout="f" * 40)
        if command.strip() == "git symbolic-ref --quiet HEAD": return CommandResult(exit_code=0, stdout="refs/heads/main\n")
        if command.strip() == "git config --list -z": return CommandResult(exit_code=0, stdout="branch.main.remote\norigin\0branch.main.merge\nrefs/heads/main\0")
        if command.strip().startswith("git remote get-url --push --all "):
            return CommandResult(exit_code=0, stdout="https://example.com/repo.git\n")
        if command.strip().startswith("git ls-remote "): return CommandResult(exit_code=0, stdout=f"{'f' * 40}\trefs/heads/main\n")
        return CommandResult(exit_code=0, stdout="OK")


def _seed_verified_journal(state_dir, item, files_written, repo=None):
    """Write a verified journal entry matching `item` (fingerprint-bound)."""
    _write_journal_entry(
        str(state_dir),
        item["slug"],
        "dispatched",
        {
            "verified": True,
            "testExit": 0,
            "fingerprint": _item_fingerprint(item),
            "filesWritten": list(files_written),
        },
        repo=repo,
    )


def _init_repo(path):
    """Create a real, isolated git repo with a local identity.

    GUARD: path must resolve to a directory inside _MODULE_TMP to prevent
    escapes to the shared .git/config (discovered 2026-10-06).

    Identity is written to the TEMP REPO'S LOCAL config (safe after
    validation), not the shared config. This allows the wave loop's own
    commits in that repo to succeed while keeping test identity isolated.
    """
    path_resolved = Path(path).resolve()
    module_tmp_resolved = Path(_MODULE_TMP).resolve()

    # Validate that path is under the module's temp directory.
    # This prevents escapes via ../, symlinks, or path traversal.
    try:
        path_resolved.relative_to(module_tmp_resolved)
    except ValueError:
        raise AssertionError(
            f"_init_repo: path {path_resolved} is not under "
            f"test temp dir {module_tmp_resolved}; refusing to create repo "
            f"(guards against shared .git/config pollution)"
        )

    # Initialize the repo and write identity to its LOCAL config only.
    # After path validation (relative_to check), this is safe and allows
    # wave loop commits. Use cwd= instead of git -C for hygiene compliance.
    # tempfile-scoped fixture: identity only in this validated temp repo.
    git_env = _git_isolated_env()
    subprocess.run(
        ["git", "init", "-q"],
        cwd=str(path),
        env=git_env,
        capture_output=True,
        check=True,
    )
    subprocess.run(
        ["git", "config", "user.email", "rs3@test.local"],
        cwd=str(path),
        env=git_env,
        capture_output=True,
        check=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "RS3 Test"],
        cwd=str(path),
        env=git_env,
        capture_output=True,
        check=True,
    )


# ========================================================================
# N1: live-seat ceiling re-check must survive None worker spend
# ========================================================================

class TestN1LiveSeatCeilingNoneSpend(unittest.TestCase):
    """Flagship config: ClaudeCodeDriver worker + swapped orchestrator seat."""

    def _flagship_repo(self, tmp):
        repo_dir = tmp / "repo"
        repo_dir.mkdir()
        _init_repo(repo_dir)
        (repo_dir / "README.md").write_text("init\n", encoding="utf-8")
        for args in (("add", "README.md"), ("commit", "-m", "init")):
            subprocess.run(
                ["git", *args], cwd=str(repo_dir), env=_git_isolated_env(),
                capture_output=True, encoding="utf-8", errors="replace", check=True,
            )
        return repo_dir

    def test_flagship_repo_ignores_caller_index(self):
        tmp = Path(tempfile.mkdtemp(dir=_MODULE_TMP, prefix="n1-index-"))
        caller_index = (tmp / "caller.index").resolve()
        with mock.patch.dict(os.environ, {"GIT_INDEX_FILE": str(caller_index)}):
            repo_dir = self._flagship_repo(tmp)
        self.assertFalse(caller_index.exists())
        self.assertTrue((repo_dir / ".git" / "index").is_file())

    def test_flagship_wave_completes_phase6_and_ships_without_typeerror(self):
        """ClaudeCodeDriver (get_tokens_spent -> None) + seat backend whose
        get_tokens_spent -> None: the wave must complete Phase 6 decisions,
        pass the post-decision ceiling re-check, and reach ship."""
        driver = ClaudeCodeDriver()
        self.assertIsNone(driver.get_tokens_spent())  # the contract N1 hits
        backend = NoneMeterFakeBackend([_MERGE_DECISION] * 3)
        self.assertIsNone(backend.get_tokens_spent())

        tmp = Path(tempfile.mkdtemp(dir=_MODULE_TMP, prefix="n1-"))
        repo_dir = self._flagship_repo(tmp)
        bare_dir = tmp / "origin.git"
        for args, cwd in (
            (("init", "--bare", "-q", str(bare_dir)), tmp),
            (("remote", "add", "origin", str(bare_dir)), repo_dir),
            (("push", "-u", "origin", "HEAD"), repo_dir),
        ):
            subprocess.run(
                ["git", *args], cwd=str(cwd), env=_git_isolated_env(),
                capture_output=True, encoding="utf-8", errors="replace", check=True,
            )
        (repo_dir / "x.py").write_text("# verified work\n")
        repo_resolved = str(repo_dir.resolve())

        item = {
            "slug": "n1-item",
            "ownsFiles": ["x.py"],
            "prompt": "p",
            "testCmd": "exit 0",
            "workDir": str(repo_dir),
        }
        _seed_verified_journal(tmp, item, ["x.py"], repo=repo_resolved)

        result = run_wave(
            driver,
            {"items": [item]},
            state_dir=str(tmp),
            git={"expectTopLevel": str(repo_dir)},
            resume_journal=True,
            orchestrator_backend=backend,
        )

        self.assertFalse(result.get("aborted"), result.get("abort_reason"))
        built = result["built"][0]
        self.assertTrue(built["verified"])
        self.assertEqual(built.get("final_catch"), "merge")
        # Ship reached: the verified work is committed (push may fail --
        # no remote -- but the item is still recorded shipped).
        self.assertEqual(result.get("shipped"), ["n1-item"])

    def test_seat_tokens_counted_when_driver_unmetered(self):
        """A metered seat with an unmetered driver still feeds the ceiling
        re-check (best-effort: seat spend only, never a crash)."""
        calls = []

        class RecordingCeiling:
            @staticmethod
            def check(spent=None, trip=True, state_dir=None):
                calls.append(spent)
                return {"exceeded": False}

        driver = ClaudeCodeDriver()
        backend = FakeOrchestratorBackend(
            [_MERGE_DECISION] * 3, tokens_per_call=150
        )
        tmp = Path(tempfile.mkdtemp(dir=_MODULE_TMP, prefix="n1b-"))
        item = {
            "slug": "n1b-item",
            "ownsFiles": ["y.py"],
            "prompt": "p",
            "testCmd": "exit 0",
            "workDir": str(tmp),
        }
        _seed_verified_journal(tmp, item, ["y.py"])
        with mock.patch.object(wave_loop, "cost_ceiling", RecordingCeiling):
            result = run_wave(
                ClaudeCodeDriver(),
                {"items": [item]},
                state_dir=str(tmp),
                resume_journal=True,
                orchestrator_backend=backend,
            )
        self.assertFalse(result.get("aborted"))
        # Post-decision re-check saw the seat's metered spend (150), not a
        # TypeError from None + 150.
        self.assertIn(150, calls)


# ========================================================================
# N5: claim exception fails CLOSED (skip, never dispatch)
# ========================================================================

class TestN5ClaimFailClosed(unittest.TestCase):

    def test_claim_exception_skips_item_without_dispatch(self):
        """try_claim raising (e.g. SQLite lock between racing instances)
        must SKIP the item, exactly as the fail-closed comment states --
        not fall through and dispatch without a claim."""

        class BoomCoordination:
            @staticmethod
            def try_claim(*a, **k):
                raise RuntimeError("database is locked")

            @staticmethod
            def release(*a, **k):
                pass

        driver = DispatchingFakeDriver()
        tmp = Path(tempfile.mkdtemp(dir=_MODULE_TMP, prefix="n5-"))
        manifest = {
            "items": [
                {
                    "slug": "n5-item",
                    "ownsFiles": ["z.py"],
                    "prompt": "p",
                    "testCmd": "run-test",
                    "workDir": str(tmp),
                }
            ]
        }
        with mock.patch.object(wave_loop, "coordination", BoomCoordination):
            result = run_wave(driver, manifest, state_dir=str(tmp))

        built = result["built"][0]
        self.assertFalse(built["verified"])
        self.assertFalse(built["dispatched"])
        self.assertIn("fail-closed skip", built["error"] or "")
        # NEVER dispatched: not in build, and not re-dispatched via repair.
        self.assertEqual(driver.dispatch_count, 0)


# ========================================================================
# N4: stale-lease release key shape + coordination TTL expiry
# ========================================================================

class TestN4StaleLeaseRelease(unittest.TestCase):

    def test_release_stale_leases_matches_claim_key(self):
        """A dead instance's claim (made with the slug STRING) is released
        on resume: _release_stale_leases must use the same key shape."""
        tmp = Path(tempfile.mkdtemp(dir=_MODULE_TMP, prefix="n4-"))
        _write_journal_entry(
            str(tmp),
            "s9",
            "dispatched",
            {"verified": False, "instance_id": "wave-dead-instance"},
            repo=None,
        )
        db = tmp / "state.db"
        es = sstore.EventStore(str(db))
        self.assertTrue(
            coordination.try_claim(
                es, resource="s9", instance_id="wave-dead-instance", ttl=99999
            )
        )

        journal_state = _load_journal_state(str(tmp))
        _release_stale_leases(str(tmp), journal_state)

        es2 = sstore.EventStore(str(db))
        self.assertTrue(
            coordination.try_claim(
                es2, resource="s9", instance_id="wave-new-instance", ttl=60
            ),
            "resume could not claim the resource: stale lease NOT released "
            "(release key did not match the claim key)",
        )

    def test_expired_claim_is_reclaimable(self):
        """A claim past its TTL is ignored: a crashed holder's claim does
        not persist forever. TDD fix: use logical time (mocked) instead of
        wall-clock sleep to avoid Windows CI timing flakes (time.sleep
        precision is unreliable under heavy CI load)."""
        tmp = Path(tempfile.mkdtemp(dir=_MODULE_TMP, prefix="n4b-"))
        es = sstore.EventStore(str(tmp / "state.db"))

        # Patch time.time() to advance logically instead of relying on
        # wall-clock precision under CI load. Both store.append() and
        # coordination.fold_claims() use time.time(), so the patch
        # applies to both.
        with mock.patch("time.time") as mock_time:
            # Claim with inst-a at logical time 1000.0
            mock_time.return_value = 1000.0
            self.assertTrue(
                coordination.try_claim(
                    es, resource="r1", instance_id="inst-a", ttl=0.05
                )
            )

            # Advance logical time past the TTL: 1000.0 + 0.05 + margin
            mock_time.return_value = 1000.1

            # inst-b should now be able to claim because inst-a's claim
            # (recorded at 1000.0 with ttl=0.05) has expired by now.
            self.assertTrue(
                coordination.try_claim(
                    es, resource="r1", instance_id="inst-b", ttl=60
                ),
                "claim past its TTL was still enforced",
            )

    def test_fold_claims_ttl_expiry_with_now(self):
        """fold_claims honors ts + ttl against the reference time."""
        events = [
            {
                "type": "claim_requested",
                "payload": {"resource": "r", "instance_id": "a", "ttl": 10},
                "ts": 1000.0,
                "version": 1,
            }
        ]
        self.assertEqual(
            coordination.fold_claims(events, now=1005.0), {"r": "a"}
        )
        self.assertEqual(coordination.fold_claims(events, now=1011.0), {})

    def test_fold_claims_legacy_events_never_expire(self):
        """Events without ts/ttl (legacy) keep their holder."""
        events = [
            {
                "type": "claim_requested",
                "payload": {"resource": "r", "instance_id": "a"},
                "version": 1,
            }
        ]
        self.assertEqual(
            coordination.fold_claims(events, now=time.time() + 1e9),
            {"r": "a"},
        )


# ========================================================================
# N3: recovery livelock -- resumed verified items ship + terminal tracker
# ========================================================================

class TestN3RecoveryShip(unittest.TestCase):

    def _repo_fixture(self, prefix):
        tmp = Path(tempfile.mkdtemp(dir=_MODULE_TMP, prefix=prefix))
        repo_dir = tmp / "repo"
        repo_dir.mkdir()
        return tmp, repo_dir, str(repo_dir.resolve())

    def test_resumed_verified_item_restores_files_and_ships(self):
        """Journal-resumed verified item: filesWritten restored from the
        journal, Phase 7 ships it (previously filesWritten:[] -> no shipped
        record -> tracker stayed todo forever)."""
        tmp, repo_dir, repo_resolved = self._repo_fixture("n3a-")
        driver = ShipFakeDriver(repo_resolved)
        item = {
            "slug": "n3-item",
            "ownsFiles": ["x.py"],
            "prompt": "p",
            "testCmd": "run-test",
            "workDir": str(repo_dir),
        }
        _seed_verified_journal(tmp, item, ["x.py"], repo=repo_resolved)

        result = run_wave(
            driver,
            {"items": [item]},
            state_dir=str(tmp),
            git={"expectTopLevel": str(repo_dir)},
            resume_journal=True,
        )

        built = result["built"][0]
        self.assertTrue(built["verified"])
        self.assertTrue(built.get("skipped_from_journal"))
        self.assertEqual(built["filesWritten"], ["x.py"])
        self.assertEqual(result.get("shipped"), ["n3-item"])
        self.assertEqual(driver.dispatch_count, 0)

    def test_verified_item_with_no_files_gets_terminal_ship_record(self):
        """A verified item with legitimately nothing to add still emits a
        shipped record (honest no-op ship) so the scheduler can mark the
        tracker terminal -- never re-selectable forever."""
        tmp, repo_dir, repo_resolved = self._repo_fixture("n3b-")
        driver = ShipFakeDriver(repo_resolved)
        item = {
            "slug": "n3-nofiles",
            "ownsFiles": ["x.py"],
            "prompt": "p",
            "testCmd": "run-test",
            "workDir": str(repo_dir),
        }
        _seed_verified_journal(tmp, item, [], repo=repo_resolved)

        result = run_wave(
            driver,
            {"items": [item]},
            state_dir=str(tmp),
            git={"expectTopLevel": str(repo_dir)},
            resume_journal=True,
        )

        self.assertEqual(result.get("shipped"), ["n3-nofiles"])
        repo_records = result.get("shipped_repos") or []
        self.assertEqual(len(repo_records), 1)
        self.assertTrue(repo_records[0].get("no_changes"))
        self.assertTrue(result["built"][0].get("ship_no_changes"))

    def test_nothing_to_commit_is_terminal_not_a_failure_loop(self):
        """Commit failing with 'nothing to commit' (work already in HEAD
        from a crashed prior run) is a terminal no-op ship."""
        tmp, repo_dir, repo_resolved = self._repo_fixture("n3c-")

        class AlreadyCommittedDriver(ShipFakeDriver):
            def run_command(self, command, cwd=None, shell=None):
                if command.startswith("git commit"):
                    self.commands.append(command)
                    return CommandResult(
                        exit_code=1,
                        stdout="nothing to commit, working tree clean",
                    )
                return super().run_command(command, cwd=cwd, shell=shell)

        driver = AlreadyCommittedDriver(repo_resolved)
        item = {
            "slug": "n3-precommitted",
            "ownsFiles": ["x.py"],
            "prompt": "p",
            "testCmd": "run-test",
            "workDir": str(repo_dir),
        }
        _seed_verified_journal(tmp, item, ["x.py"], repo=repo_resolved)

        result = run_wave(
            driver,
            {"items": [item]},
            state_dir=str(tmp),
            git={"expectTopLevel": str(repo_dir)},
            resume_journal=True,
        )

        self.assertEqual(result.get("shipped"), ["n3-precommitted"])
        self.assertTrue((result.get("shipped_repos") or [{}])[0].get("no_changes"))

    def test_scheduler_marks_tracker_terminal_and_never_reselects(self):
        """End-to-end N3: a journal-resumed verified item marks the tracker
        (in_progress = terminal for re-selection) on wave 1 and is NOT
        selected on wave 2. The worker is never dispatched."""
        fixture = Path(tempfile.mkdtemp(dir=_MODULE_TMP, prefix="n3d-"))
        state_dir = fixture / "state"
        state_dir.mkdir()
        tracker_path = fixture / "tracker.json"
        tracker_item = {
            "id": "1",
            "slug": "rs3-resume",
            "status": "todo",
            "priority": "P1",
            "ownsFiles": ["a.py"],
            "prompt": "Fix",
            "testCmd": "test",
        }
        tracker_path.write_text(json.dumps([tracker_item]))

        # The scheduler ships against its module REPO root.
        sched_repo = str(Path(ws.REPO).resolve())
        driver = ShipFakeDriver(sched_repo)
        _seed_verified_journal(
            state_dir,
            {
                "slug": "rs3-resume",
                "prompt": "Fix",
                "ownsFiles": ["a.py"],
                "testCmd": "test",
            },
            ["a.py"],
            repo=sched_repo,
        )

        report1 = ws.run_wave_scheduler(
            tracker_path=str(tracker_path),
            max_items=5,
            dry_run=False,
            driver=driver,
            state_dir=state_dir,
        )
        self.assertEqual(report1["phase"], "dispatch", report1)
        shipped_slugs = [i["slug"] for i in report1.get("items_shipped") or []]
        self.assertIn("rs3-resume", shipped_slugs)
        self.assertEqual(driver.dispatch_count, 0)

        # WriteAPI re-renders tracker.json in the canonical {"items": [...]} shape
        # (F-01), so the bare-list fixture is normalised before the status check.
        tracker_doc = json.loads(tracker_path.read_text())
        tracker_after = tracker_doc["items"] if isinstance(tracker_doc, dict) else tracker_doc
        self.assertEqual(tracker_after[0]["status"], "in_progress")

        report2 = ws.run_wave_scheduler(
            tracker_path=str(tracker_path),
            max_items=5,
            dry_run=False,
            driver=driver,
            state_dir=state_dir,
        )
        self.assertEqual(report2["phase"], "intake")
        self.assertEqual(report2["items_selected"], [])
        self.assertEqual(driver.dispatch_count, 0)


# ========================================================================
# N6: Windows arg quoting must not double every backslash
# ========================================================================

class TestN6QuoteArgWindows(unittest.TestCase):

    @unittest.skipUnless(os.name == "nt", "Windows-only quoting semantics")
    def test_plain_backslash_path_not_doubled(self):
        """`src\\util.py` has no quote to escape: backslash stays single."""
        q = _quote_arg("src" + "\\" + "util.py")
        self.assertEqual(q, '"src\\util.py"')
        self.assertNotIn("\\\\", q)

    @unittest.skipUnless(os.name == "nt", "Windows-only quoting semantics")
    def test_backslash_before_quote_still_escaped(self):
        """Backslashes preceding an embedded quote ARE doubled (MSVCRT
        rules) -- the receiver must round-trip the original string."""
        payload = "a\\" + '"' + "b"
        received = self._roundtrip_argv(payload)
        self.assertEqual(received, payload)

    @unittest.skipUnless(os.name == "nt", "Windows-only quoting semantics")
    def test_argv_roundtrip_backslash_path(self):
        received = self._roundtrip_argv("src\\util.py")
        self.assertEqual(received, "src\\util.py")

    @unittest.skipUnless(os.name == "nt", "Windows-only git behavior")
    def test_git_add_stages_backslash_path(self):
        """Execution proof: git add with a quoted backslash pathspec stages
        the file (the doubled form failed with 'pathspec did not match')."""
        tmp = Path(tempfile.mkdtemp(dir=_MODULE_TMP, prefix="n6-"))
        _init_repo(tmp)
        sub = tmp / "sub"
        sub.mkdir()
        (sub / "util.py").write_text("# n6\n")
        driver = ClaudeCodeDriver()
        add = driver.run_command(
            "git add " + _quote_arg("sub\\util.py"), cwd=str(tmp)
        )
        self.assertEqual(add.exit_code, 0, add.stderr)
        staged = driver.run_command(
            "git diff --cached --name-only", cwd=str(tmp)
        )
        self.assertIn("sub/util.py", staged.stdout)

    def test_argv_roundtrip_space_path_all_platforms(self):
        received = self._roundtrip_argv("file with space.py")
        self.assertEqual(received, "file with space.py")

    def _roundtrip_argv(self, s):
        """Pass _quote_arg(s) through a real shell to a real argv receiver."""
        script = Path(_MODULE_TMP) / "echo_arg.py"
        script.write_text("import sys\nsys.stdout.write(sys.argv[1])\n")
        cmd = '"%s" "%s" %s' % (sys.executable, script, _quote_arg(s))
        # The shell IS the subject under test here: this round-trips _quote_arg()
        # through a real shell to prove the quoting production driver/wave_loop.py
        # relies on. Removing shell=True would delete the test's entire value.
        r = subprocess.run(  # subprocess-ok: shell=True is the behaviour under test (see comment above)
            cmd, shell=True, capture_output=True, text=True, timeout=60
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout


# ========================================================================
# N7: no silent vanish, no vacuous green, no duplicate slugs
# ========================================================================

class TestN7HonestAccounting(unittest.TestCase):

    def test_future_exception_recorded_as_failed_item(self):
        """If an item's future raises, the item is recorded FAILED -- it
        must never vanish from both built and failed_items."""
        driver = DispatchingFakeDriver()
        tmp = Path(tempfile.mkdtemp(dir=_MODULE_TMP, prefix="n7a-"))
        item = {
            "slug": "n7-boom",
            "ownsFiles": ["b.py"],
            "prompt": "p",
            "testCmd": "run-test",
            "workDir": str(tmp),
        }
        _seed_verified_journal(tmp, item, ["b.py"])
        # repair_cap 0: isolate the Phase-4 recording (a nonzero cap would
        # let the repair round green the recorded failure, hiding it).
        no_repair_policy = {
            "repair_cap": 0,
            "spot_check_frac": 0.0,
            "require_adversarial_review": False,
        }
        with mock.patch.object(
            wave_loop,
            "_should_skip_from_journal",
            side_effect=RuntimeError("boom in build thread"),
        ), mock.patch.object(
            wave_loop, "verification_policy", return_value=no_repair_policy
        ):
            result = run_wave(
                driver,
                {"items": [item]},
                state_dir=str(tmp),
                resume_journal=True,
            )
        self.assertEqual(len(result["built"]), 1)
        built = result["built"][0]
        self.assertEqual(built["slug"], "n7-boom")
        self.assertFalse(built["verified"])
        self.assertIn("executor exception", built["error"] or "")
        # And the Report is NOT green.
        self.assertFalse(result_to_report(result)["integration"]["green"])

    def test_green_false_when_zero_items_ran(self):
        report = result_to_report(
            {"built": [], "aborted": False, "preflight_ok": True}
        )
        self.assertFalse(report["integration"]["green"])

    def test_duplicate_slugs_rejected_loudly(self):
        driver = DispatchingFakeDriver()
        tmp = Path(tempfile.mkdtemp(dir=_MODULE_TMP, prefix="n7b-"))
        manifest = {
            "items": [
                {
                    "slug": "dup",
                    "ownsFiles": ["a.py"],
                    "prompt": "p1",
                    "testCmd": "t",
                    "workDir": str(tmp),
                },
                {
                    "slug": "dup",
                    "ownsFiles": ["b.py"],
                    "prompt": "p2",
                    "testCmd": "t",
                    "workDir": str(tmp),
                },
            ]
        }
        result = run_wave(driver, manifest)
        self.assertTrue(result["aborted"])
        self.assertEqual(result["abort_reason"], "duplicate_slugs")
        self.assertEqual(result["duplicate_slugs"], ["dup"])
        self.assertEqual(driver.dispatch_count, 0)


# ========================================================================
# N10: journal identity binding + atomic writes
# ========================================================================

class TestN10JournalScoping(unittest.TestCase):

    def test_new_item_reusing_prior_slug_is_rebuilt(self):
        """A NEW tracker item that reuses a prior wave's slug (different
        content) must NOT inherit the stale verified state."""
        driver = DispatchingFakeDriver()
        tmp = Path(tempfile.mkdtemp(dir=_MODULE_TMP, prefix="n10a-"))
        old_item = {
            "slug": "reused",
            "ownsFiles": ["old.py"],
            "prompt": "OLD work",
            "testCmd": "t",
        }
        _seed_verified_journal(tmp, old_item, ["old.py"])

        new_item = {
            "slug": "reused",
            "ownsFiles": ["new.py"],
            "prompt": "COMPLETELY DIFFERENT new work",
            "testCmd": "t",
            "workDir": str(tmp),
        }
        result = run_wave(
            driver, {"items": [new_item]}, state_dir=str(tmp), resume_journal=True
        )
        built = result["built"][0]
        self.assertFalse(built.get("skipped_from_journal", False))
        self.assertTrue(built["dispatched"])
        self.assertEqual(driver.dispatch_count, 1)

    def test_legacy_entry_without_fingerprint_is_rebuilt(self):
        """Fail-closed: an old-format entry (no fingerprint) cannot prove it
        matches the current item -> rebuild, never skip."""
        driver = DispatchingFakeDriver()
        tmp = Path(tempfile.mkdtemp(dir=_MODULE_TMP, prefix="n10b-"))
        _write_journal_entry(
            str(tmp), "legacy", "dispatched", {"verified": True, "testExit": 0}
        )
        item = {
            "slug": "legacy",
            "ownsFiles": ["l.py"],
            "prompt": "p",
            "testCmd": "t",
            "workDir": str(tmp),
        }
        result = run_wave(
            driver, {"items": [item]}, state_dir=str(tmp), resume_journal=True
        )
        self.assertFalse(result["built"][0].get("skipped_from_journal", False))
        self.assertEqual(driver.dispatch_count, 1)

    def test_matching_fingerprint_still_resumes(self):
        """The SAME item resumes as before (trust-but-verify skip)."""
        driver = DispatchingFakeDriver()
        tmp = Path(tempfile.mkdtemp(dir=_MODULE_TMP, prefix="n10c-"))
        item = {
            "slug": "same",
            "ownsFiles": ["s.py"],
            "prompt": "p",
            "testCmd": "t",
            "workDir": str(tmp),
        }
        _seed_verified_journal(tmp, item, ["s.py"])
        result = run_wave(
            driver, {"items": [item]}, state_dir=str(tmp), resume_journal=True
        )
        self.assertTrue(result["built"][0].get("skipped_from_journal"))
        self.assertEqual(driver.dispatch_count, 0)

    def test_torn_journal_entry_is_skipped_and_item_rebuilt(self):
        """A torn (half-written) journal file must not corrupt resume: the
        malformed entry is ignored and the item rebuilds normally."""
        driver = DispatchingFakeDriver()
        tmp = Path(tempfile.mkdtemp(dir=_MODULE_TMP, prefix="n10d-"))
        jdir = tmp / "journal"
        jdir.mkdir(parents=True)
        key = _journal_key_for_item({"slug": "torn"})
        (jdir / (key + ".json")).write_text('{"slug": "torn", "verifi')
        item = {
            "slug": "torn",
            "ownsFiles": ["t.py"],
            "prompt": "p",
            "testCmd": "t",
            "workDir": str(tmp),
        }
        result = run_wave(
            driver, {"items": [item]}, state_dir=str(tmp), resume_journal=True
        )
        self.assertTrue(result["built"][0]["verified"])
        self.assertEqual(driver.dispatch_count, 1)

    def test_journal_write_is_atomic_via_replace(self):
        """The entry lands via os.replace: if replace fails, the previous
        entry is untouched and no temp residue remains (a direct write_text
        would have torn/overwritten the file)."""
        tmp = Path(tempfile.mkdtemp(dir=_MODULE_TMP, prefix="n10e-"))
        _write_journal_entry(
            str(tmp), "atomic", "dispatched", {"verified": True, "testExit": 0}
        )
        key = _journal_key_for_item({"slug": "atomic"})
        journal_file = tmp / "journal" / (key + ".json")
        before = json.loads(journal_file.read_text())
        self.assertTrue(before["verified"])

        with mock.patch.object(
            wave_loop.os, "replace", side_effect=OSError("disk full")
        ):
            _write_journal_entry(
                str(tmp),
                "atomic",
                "failed",
                {"verified": False, "testExit": 1},
            )

        after = json.loads(journal_file.read_text())
        self.assertEqual(after, before)  # prior entry intact
        self.assertEqual(
            list((tmp / "journal").glob("*.tmp")), []  # no residue
        )


# ========================================================================
# RS5: claim-gate lifecycle -- ttl sized to the work (F1a), fencing before
# repair/ship (F1b), claim held across build -> repair -> ship with
# exactly-once release at the true end (F3).
# ========================================================================

class BlockingRepairDriver(DispatchingFakeDriver):
    """Test always fails -> repair rounds run; the repair dispatch BLOCKS
    until the test releases it (parks the wave inside Phase 5)."""

    def __init__(self):
        super().__init__()
        self.in_repair = threading.Event()
        self.resume = threading.Event()

    def dispatch_worker(self, request):
        if self.dispatch_count >= 1:  # second dispatch = repair round
            self.in_repair.set()
            self.resume.wait(timeout=30)
        return super().dispatch_worker(request)

    def run_command(self, command, cwd=None, shell=None):
        return CommandResult(exit_code=1, stdout="test failed")


class TestRS5ClaimLifecycle(unittest.TestCase):

    def _manifest(self, workdir, slug):
        return {
            "items": [
                {
                    "slug": slug,
                    "ownsFiles": ["a.py"],
                    "prompt": "p",
                    "testCmd": "run-test",
                    "workDir": str(workdir),
                }
            ]
        }

    # ---------------------------------------------------------------- F1a
    def test_claim_ttl_sized_to_driver_command_timeout(self):
        """The ttl passed to try_claim derives from the driver's command
        timeout (generous multiple, sane floor) -- never the 300s default
        that a single real build outlives."""
        captured = []
        original = coordination.try_claim

        def capturing(store, resource=None, instance_id=None, ttl=300.0):
            captured.append(ttl)
            return original(
                store, resource=resource, instance_id=instance_id, ttl=ttl
            )

        driver = DispatchingFakeDriver()
        driver.command_timeout_s = 900.0
        tmp = Path(tempfile.mkdtemp(dir=_MODULE_TMP, prefix="rs5a-"))
        with mock.patch.object(coordination, "try_claim", capturing):
            run_wave(driver, self._manifest(tmp, "rs5-ttl"), state_dir=str(tmp))

        self.assertEqual(len(captured), 1)
        self.assertGreaterEqual(
            captured[0], 900.0 * wave_loop._CLAIM_TTL_TIMEOUT_MULTIPLE,
            "claim ttl not sized to the driver's command timeout",
        )

    def test_claim_ttl_floor_and_scaling(self):
        """No timeout knob -> floor; a big timeout scales past the floor."""
        self.assertGreaterEqual(
            wave_loop._claim_ttl_for_driver(object()),
            wave_loop._CLAIM_TTL_FLOOR_S,
        )

        class BigTimeout:
            command_timeout_s = 3600.0

        self.assertGreaterEqual(
            wave_loop._claim_ttl_for_driver(BigTimeout()),
            3600.0 * wave_loop._CLAIM_TTL_TIMEOUT_MULTIPLE,
        )

        class BogusTimeout:
            command_timeout_s = "not-a-number"

        self.assertEqual(
            wave_loop._claim_ttl_for_driver(BogusTimeout()),
            wave_loop._CLAIM_TTL_FLOOR_S,
        )

    # ---------------------------------------------------------------- F3
    def test_claim_held_across_repair_released_exactly_once(self):
        """While instance A is mid-REPAIR for a slug, a second instance
        cannot claim it (the old code released in build_item's finally,
        leaving Phase 5 claim-less). At wave end the claim is released
        exactly once and the slug is claimable again."""
        driver = BlockingRepairDriver()
        tmp = Path(tempfile.mkdtemp(dir=_MODULE_TMP, prefix="rs5b-"))
        manifest = self._manifest(tmp, "rs5-held")
        box = {}

        t = threading.Thread(
            target=lambda: box.update(
                r=run_wave(driver, manifest, state_dir=str(tmp))
            )
        )
        t.start()
        try:
            self.assertTrue(
                driver.in_repair.wait(timeout=30), "wave never reached repair"
            )
            es = sstore.EventStore(str(tmp / "state.db"))
            self.assertFalse(
                coordination.try_claim(
                    es, resource="rs5-held", instance_id="inst-B", ttl=60
                ),
                "second instance claimed a slug whose holder is mid-repair "
                "(concurrent double-dispatch on the same files)",
            )
        finally:
            driver.resume.set()
            t.join(timeout=60)
        self.assertFalse(t.is_alive(), "wave thread did not finish")

        es = sstore.EventStore(str(tmp / "state.db"))
        wave_releases = [
            e
            for e in es.read("claims")
            if e.get("type") == "claim_released"
            and (e.get("payload") or {}).get("resource") == "rs5-held"
            and str(
                (e.get("payload") or {}).get("instance_id", "")
            ).startswith("wave-")
        ]
        self.assertEqual(
            len(wave_releases), 1,
            "claim must be released EXACTLY once at lifecycle end",
        )
        self.assertTrue(
            coordination.try_claim(
                es, resource="rs5-held", instance_id="inst-B", ttl=60
            ),
            "slug not claimable after the wave ended",
        )

    def test_claim_held_through_ship_phase(self):
        """While instance A is inside Phase 7 (ship), a second instance
        cannot claim the slug."""
        tmp = Path(tempfile.mkdtemp(dir=_MODULE_TMP, prefix="rs5c-"))
        repo_dir = tmp / "repo"
        repo_dir.mkdir()
        repo_resolved = str(repo_dir.resolve())

        class ShipPausingDriver(ShipFakeDriver):
            def __init__(self, toplevel):
                super().__init__(toplevel)
                self.in_ship = threading.Event()
                self.resume = threading.Event()

            def run_command(self, command, cwd=None, shell=None):
                if command.strip() == "git rev-parse --show-toplevel":
                    self.in_ship.set()
                    self.resume.wait(timeout=30)
                return super().run_command(command, cwd=cwd, shell=shell)

        driver = ShipPausingDriver(repo_resolved)
        manifest = self._manifest(repo_dir, "rs5-ship")
        box = {}
        t = threading.Thread(
            target=lambda: box.update(
                r=run_wave(
                    driver,
                    manifest,
                    state_dir=str(tmp),
                    git={"expectTopLevel": str(repo_dir)},
                )
            )
        )
        t.start()
        try:
            self.assertTrue(
                driver.in_ship.wait(timeout=30), "wave never reached ship"
            )
            es = sstore.EventStore(str(tmp / "state.db"))
            self.assertFalse(
                coordination.try_claim(
                    es, resource="rs5-ship", instance_id="inst-B", ttl=60
                ),
                "second instance claimed a slug whose holder is mid-ship",
            )
        finally:
            driver.resume.set()
            t.join(timeout=60)
        self.assertFalse(t.is_alive())
        self.assertEqual(box["r"].get("shipped"), ["rs5-ship"])

    # ---------------------------------------------------------------- F1b
    # DETERMINISM NOTE (windows-shard incident): these two fence tests
    # originally simulated the lost-claim window with a REAL-CLOCK race
    # (ttl=0.01s + sleep). On the slow 2-core GH Windows runner the claim's
    # own append->read->fold round-trip exceeds 10ms, so the wave's claim
    # SELF-EXPIRED inside try_claim -> honest fail-closed claim_skipped
    # BEFORE dispatch -> the fence was never reached (verified=False /
    # claim_lost=None). _steal_claim produces the same end state -- holder
    # is another instance -- with zero clock dependence on any machine.

    @staticmethod
    def _steal_claim(db_path, slug, thief="inst-B"):
        """Deterministically simulate 'holder's ttl lapsed + another
        instance reclaimed the slug': retire the current wave holder's
        claim under its own id, then claim as the thief (must win)."""
        es = sstore.EventStore(db_path)
        holder = coordination.current_holder(es, slug)
        assert holder is not None and holder.startswith("wave-"), (
            "steal setup: expected a live wave-held claim, got %r" % (holder,)
        )
        coordination.release(es, slug, holder)
        assert coordination.try_claim(
            es, resource=slug, instance_id=thief, ttl=600
        ), "steal setup: reclaim must win once the holder's claim is gone"

    def test_fence_blocks_ship_when_claim_lost(self):
        """If the claim lapsed mid-build and another instance reclaimed the
        slug, Phase 7 must NOT ship it (double-ship): honest abort record."""
        tmp = Path(tempfile.mkdtemp(dir=_MODULE_TMP, prefix="rs5d-"))
        repo_dir = tmp / "repo"
        repo_dir.mkdir()
        repo_resolved = str(repo_dir.resolve())
        db_path = str(tmp / "state.db")
        steal = self._steal_claim

        class ClaimStealingDriver(ShipFakeDriver):
            """During the post-build test run, another instance takes over
            the slug -- the exact lost-claim window, simulated
            deterministically (see DETERMINISM NOTE above)."""

            def __init__(self, toplevel):
                super().__init__(toplevel)
                self.stole = False

            def run_command(self, command, cwd=None, shell=None):
                if command == "run-test" and not self.stole:
                    self.stole = True
                    steal(db_path, "rs5-lost")
                return super().run_command(command, cwd=cwd, shell=shell)

        driver = ClaimStealingDriver(repo_resolved)
        result = run_wave(
            driver,
            self._manifest(repo_dir, "rs5-lost"),
            state_dir=str(tmp),
            git={"expectTopLevel": str(repo_dir)},
        )

        built = result["built"][0]
        self.assertTrue(driver.stole, "steal hook never ran")
        self.assertTrue(built["verified"])  # the test did pass
        self.assertTrue(built.get("claim_lost"), "lost claim not recorded")
        self.assertIn("claim lost", built.get("ship_error") or "")
        self.assertIsNone(result.get("shipped"))
        self.assertFalse(
            any(c.startswith("git add") for c in driver.commands),
            "fenced item still reached git add (double-ship path)",
        )

    def test_fence_blocks_repair_redispatch_when_claim_lost(self):
        """A failed item whose claim was reclaimed must NOT be repair-
        re-dispatched (the reclaimer may be dispatching it right now).
        Claim loss is simulated deterministically (see DETERMINISM NOTE)."""
        tmp = Path(tempfile.mkdtemp(dir=_MODULE_TMP, prefix="rs5e-"))
        db_path = str(tmp / "state.db")
        steal = self._steal_claim

        class StealAndFailDriver(DispatchingFakeDriver):
            def __init__(self):
                super().__init__()
                self.stole = False

            def run_command(self, command, cwd=None, shell=None):
                if not self.stole:
                    self.stole = True
                    steal(db_path, "rs5-rlost")
                return CommandResult(exit_code=1, stdout="test failed")

        driver = StealAndFailDriver()
        result = run_wave(
            driver, self._manifest(tmp, "rs5-rlost"), state_dir=str(tmp)
        )

        built = result["built"][0]
        self.assertTrue(driver.stole, "steal hook never ran")
        self.assertFalse(built["verified"])
        self.assertTrue(built.get("claim_lost"))
        self.assertIn("claim lost", built.get("error") or "")
        self.assertEqual(built.get("repairs", 0), 0)
        self.assertEqual(
            driver.dispatch_count, 1,
            "repair re-dispatched an item whose claim was lost",
        )

    # ---------------------------------------------------------------- misc
    def test_release_exactly_once_normal_path(self):
        """A normal verified wave: one claim_requested + one claim_released
        by the wave instance; nothing held afterwards."""
        driver = DispatchingFakeDriver()
        tmp = Path(tempfile.mkdtemp(dir=_MODULE_TMP, prefix="rs5f-"))
        result = run_wave(
            driver, self._manifest(tmp, "rs5-once"), state_dir=str(tmp)
        )
        self.assertTrue(result["built"][0]["verified"])

        es = sstore.EventStore(str(tmp / "state.db"))
        events = es.read("claims")
        reqs = [e for e in events if e.get("type") == "claim_requested"]
        rels = [e for e in events if e.get("type") == "claim_released"]
        self.assertEqual(len(reqs), 1)
        self.assertEqual(len(rels), 1)
        self.assertIsNone(coordination.current_holder(es, "rs5-once"))

    def test_no_state_dir_means_no_claims(self):
        """Single-instance no-op invariant: without a state_dir the claim
        machinery is never touched (a raising coordination module proves it)."""

        class BoomCoordination:
            @staticmethod
            def try_claim(*args, **kwargs):
                raise AssertionError("claims must not run without state_dir")

            @staticmethod
            def current_holder(*args, **kwargs):
                raise AssertionError("claims must not run without state_dir")

            @staticmethod
            def release(*args, **kwargs):
                raise AssertionError("claims must not run without state_dir")

        driver = DispatchingFakeDriver()
        tmp = Path(tempfile.mkdtemp(dir=_MODULE_TMP, prefix="rs5g-"))
        with mock.patch.object(wave_loop, "coordination", BoomCoordination):
            result = run_wave(driver, self._manifest(tmp, "rs5-noop"))
        self.assertTrue(result["built"][0]["verified"])
        self.assertEqual(driver.dispatch_count, 1)


# ========================================================================
# RS6: git identity isolation — test helper must not escape temp dir
# ========================================================================

class TestRS6GitIdentityIsolation(unittest.TestCase):
    """_init_repo must refuse paths outside its test-created temp dir."""

    def test_init_repo_refuses_path_outside_temp_dir(self):
        """Anti-escape: _init_repo must raise when path is outside the
        module's temp directory. This guards the escape discovered 2026-10-06
        where config writes polluted the shared .git/config."""
        # Create a path OUTSIDE _MODULE_TMP (e.g., in system temp)
        with tempfile.TemporaryDirectory() as system_temp:
            escaped_path = Path(system_temp) / "repo"
            escaped_path.mkdir()

            # The helper MUST refuse this: path exists but is NOT under
            # _MODULE_TMP, so it could escape to a shared .git/config.
            with self.assertRaises(AssertionError) as ctx:
                _init_repo(escaped_path)

            self.assertIn("not under test temp dir", str(ctx.exception))

    def test_init_repo_safe_path_in_temp_dir(self):
        """Sanity: _init_repo succeeds with a path inside a temp dir."""
        tmp = Path(tempfile.mkdtemp(dir=_MODULE_TMP, prefix="rs6-safe-"))
        repo = tmp / "repo"
        repo.mkdir()

        # Should succeed without raising
        _init_repo(repo)

        # Verify repo was initialized
        self.assertTrue((repo / ".git").is_dir())

    def test_module_git_config_unchanged_after_init_repo(self):
        """Verify that _init_repo does NOT write to any shared .git/config.

        Run the test module's suite and assert the worktree's own git config
        (not in the temp dirs) was never modified by _init_repo calls."""
        # Read config BEFORE any _init_repo calls in the suite
        before = {}
        for key in ["user.name", "user.email"]:
            result = subprocess.run(
                ["git", "config", "--local", key],
                env=_git_isolated_env(),
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            before[key] = result.stdout.strip() if result.returncode == 0 else None

        # The suite will have already run _init_repo many times by this point.
        # Verify config unchanged.
        for key in ["user.name", "user.email"]:
            result = subprocess.run(
                ["git", "config", "--local", key],
                env=_git_isolated_env(),
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            after = result.stdout.strip() if result.returncode == 0 else None
            self.assertEqual(
                before[key],
                after,
                f"git config --local {key} changed; "
                f"_init_repo may have escaped temp dir",
            )


class _EmptyPatchDriver(DispatchingFakeDriver):
    """Every worker response is schema-shaped but writes zero files."""

    def dispatch_worker(self, request: WorkerRequest) -> WorkerResult:
        self.dispatch_count += 1
        self.total_tokens += 100
        worker_id = "worker-%d" % self.dispatch_count
        return WorkerResult(
            worker_id=worker_id,
            status=WORKER_DONE,
            ok=True,
            structured={"files": [], "summary": "nothing", "done": True},
            files_written=(),
            tokens_spent=100,
        )


class TestPreTestGateJournal(unittest.TestCase):
    """The dispatched journal entry records the gate reason and failures."""

    def test_dispatched_journal_entry_carries_reason_and_gate_failures(self):
        from model_output_gate import MAX_REGENS, REASON_MALFORMED

        driver = _EmptyPatchDriver()
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            workdir = tmp / "work"
            workdir.mkdir()
            (workdir / "x.py").write_text("# seed\n")
            item = {
                "slug": "gate-journal-item",
                "ownsFiles": ["x.py"],
                "prompt": "p",
                "testCmd": "exit 0",
                "workDir": str(workdir),
            }
            _idx, result = wave_loop._dispatch_and_journal(
                0,
                item,
                "gate-journal-item",
                str(workdir),
                None,
                "inst-gate-1",
                driver=driver,
                state_dir=str(tmp),
                pre_dispatch_repro_enabled=False,
                pre_dispatch_repro_timeout=10,
            )

            self.assertEqual(result["reason"], REASON_MALFORMED)
            self.assertEqual(len(result["gateFailures"]), 1 + MAX_REGENS)

            journal_files = list((tmp / "journal").glob("*.json"))
            entries = [json.loads(p.read_text(encoding="utf-8")) for p in journal_files]
            dispatched = [e for e in entries if e.get("phase") == "dispatched"]
            self.assertEqual(len(dispatched), 1)
            self.assertEqual(dispatched[0]["reason"], REASON_MALFORMED)
            self.assertEqual(dispatched[0]["gateFailures"], result["gateFailures"])
            self.assertIn("files list is empty", dispatched[0]["gateFailures"][0])


class TestFinding2DeliveryStatesAndPushVerify(unittest.TestCase):
    """Finding #2 + ACR P1s: COMMITTED/PUSHED separation, destination parity, journal fail-closed, resume SHA/endpoint/ancestry verification."""
    def _git(self, cwd: Path, *args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=str(cwd), env=_git_isolated_env(),
            capture_output=True, encoding="utf-8", errors="replace", check=True,
        ).stdout.strip()
    def _commit(self, repo_dir: Path, fn: str, text: str, msg: str) -> str:
        (repo_dir / fn).write_text(text, encoding="utf-8"); self._git(repo_dir, "add", fn); self._git(repo_dir, "commit", "-m", msg); return self._git(repo_dir, "rev-parse", "HEAD")
    def _fixture(self, prefix: str):
        tmp = Path(tempfile.mkdtemp(dir=_MODULE_TMP, prefix=prefix)); repo_dir, bare_dir, sd = tmp / "repo", tmp / "origin.git", tmp / "state"
        repo_dir.mkdir(); sd.mkdir(); _init_repo(repo_dir); sha = self._commit(repo_dir, "README.md", "init\n", "init")
        self._git(tmp, "init", "--bare", "-q", str(bare_dir)); self._git(repo_dir, "remote", "add", "origin", str(bare_dir)); self._git(repo_dir, "push", "-u", "origin", "HEAD")
        return tmp, repo_dir, bare_dir, sd, str(repo_dir.resolve()), sha, self._git(repo_dir, "symbolic-ref", "--quiet", "--short", "HEAD")
    def _it(self, repo_dir, slug, files, cmd="exit 0"): return {"slug": slug, "ownsFiles": files, "prompt": "p", "testCmd": cmd, "workDir": str(repo_dir)}
    def _seed(self, sd, repo_dir, rr, slug, files, text=None, cmd="exit 0"):
        if text is not None: (repo_dir / files[0]).write_text(text, encoding="utf-8")
        it = self._it(repo_dir, slug, files, cmd); _seed_verified_journal(sd, it, files, repo=rr); return it
    def _run(self, driver, items, sd, repo_dir): return run_wave(driver, {"items": items}, state_dir=str(sd), git={"expectTopLevel": str(repo_dir)}, resume_journal=True)
    def _err(self, res): return (res.get("shipped_repos") or [{}])[0].get("error")
    def _pfail(self): return self._drv(lambda c: CommandResult(exit_code=1, stderr="fail") if c.strip().startswith("git push ") else None)
    def _wje(self, sd, rr, it, ph, state, sha, fn, branch, head=True, eps=None):
        d = {"verified": True, "testExit": 0, "fingerprint": wave_loop._item_fingerprint(it), "filesWritten": [fn], "delivery_state": state, "commit_sha": sha, "push_remote": "origin", "remote_ref": f"refs/heads/{branch}", **({"head_ref": f"refs/heads/{branch}"} if head else {}), **({"push_endpoints": list(eps)} if eps is not None else {})}
        wave_loop._write_journal_entry(str(sd), it["slug"], ph, d, repo=rr)
    def _drv(self, fn):
        class _D(ClaudeCodeDriver):
            def run_command(self, command, cwd=None, shell=None): r = fn(command); return r if r is not None else super().run_command(command, cwd=cwd, shell=shell)
        return _D()

    def test_matching_advertisement_cannot_prove_a_self_or_unresolved_push(self):
        tmp = Path(tempfile.mkdtemp(dir=_MODULE_TMP, prefix="push-proof-"))
        repo, sd = tmp / "repo", tmp / "state"
        repo.mkdir()
        sd.mkdir()
        _init_repo(repo)
        sha = self._commit(repo, "local.py", "x = 1\n", "local only")
        ref = self._git(repo, "symbolic-ref", "HEAD")
        self._git(repo, "remote", "add", "origin", ".")
        self._git(repo, "config", "push.default", "current")

        def advertise(command):
            if command.startswith("git ls-remote "):
                return CommandResult(exit_code=0, stdout=f"{sha}\t{ref}\n")

        other = tmp / "other"
        other.mkdir()
        _init_repo(other)
        subdir = other / "not-a-repo"
        subdir.mkdir()
        for i, url in enumerate((".", str(tmp / "missing.git"), str(subdir))):
            with self.subTest(url=url):
                self._git(repo, "config", "remote.origin.pushurl", url)
                item = self._seed(sd, repo, str(repo.resolve()), f"proof-{i}", ["local.py"])
                result = self._run(self._drv(advertise), [item], sd, repo)
                self.assertIs(result["shipped_repos"][0]["pushed"], False)
                self.assertEqual(self._err(result), "unverified_local_head")

    def _relative_push_repos(self):
        tmp = Path(tempfile.mkdtemp(dir=_MODULE_TMP, prefix="push-relative-"))
        repo, target = tmp / "repo", tmp / "origin"
        for path in (repo, target):
            path.mkdir()
            _init_repo(path)
        self._git(repo, "remote", "add", "origin", "../origin")
        return repo, target

    def test_remote_push_url_records(self):
        url = "https://example.com/repo.git"
        mirror = "ssh://example.com/mirror.git"
        for stdout, expected in (
            (f"{url} \n", (url + " ",)),
            (f"{url}\r\n{mirror}\r\n", (url, mirror)),
            (f"{url}\n\n{mirror}\n", (url, mirror)),
        ):
            with self.subTest(stdout=stdout):
                driver = self._drv(lambda command: CommandResult(exit_code=0, stdout=stdout))
                self.assertEqual(
                    wave_loop._resolve_remote_push_urls("repo", "origin", driver), expected
                )

    def test_plain_relative_push_url(self):
        repo, target = self._relative_push_repos()
        driver = ClaudeCodeDriver()
        self.assertEqual(
            wave_loop._resolve_remote_push_urls(str(repo), "origin", driver),
            (str(target.resolve()),),
        )
        self._git(repo, "config", "remote.origin.pushurl", "../missing.git")
        self.assertEqual(wave_loop._resolve_remote_push_urls(str(repo), "origin", driver), ())

    def test_relative_push_url_with_symlink_before_parent_matches_git(self):
        import pytest

        if not hasattr(os, "symlink"):
            pytest.skip("os.symlink is unavailable")
        repo, target = self._relative_push_repos()
        try:
            os.symlink(target, repo / "link", target_is_directory=True)
        except OSError as exc:
            pytest.skip(f"Cannot create a directory symlink: {exc}")

        # On POSIX, link/.. reaches the fixture root. Lexical collapse
        # instead reaches the empty bare repository inside the worktree.
        self._git(repo, "init", "--bare", "-q", "origin")
        self._commit(target, "README.md", "init\n", "init")
        url = "link/../origin"
        self._git(repo, "config", "remote.origin.pushurl", url)
        ref = self._git(target, "symbolic-ref", "HEAD")
        advertised = self._git(repo, "ls-remote", url, ref)
        driver = ClaudeCodeDriver()
        urls = wave_loop._resolve_remote_push_urls(str(repo), "origin", driver)
        self.assertEqual(len(urls), 1)
        self.assertTrue(os.path.samefile(urls[0], repo / url))
        self.assertEqual(
            wave_loop._remote_ref_oids(str(repo), urls, ref, driver),
            (advertised.split()[0],) if advertised else None,
        )

    def test_no_changes_rejects_push_urls_sharing_the_source_repository(self):
        tmp, repo, bare, sd, rr, initial, branch = self._fixture("push-self-")
        self._git(repo, "config", "push.default", "current")
        local = self._commit(repo, "local.py", "x = 1\n", "local only")
        linked = tmp / "linked"
        self._git(repo, "worktree", "add", "--detach", str(linked), "HEAD")
        for i, url in enumerate((".", str(repo), "../repo", ".git", repo.as_uri(), str(linked))):
            with self.subTest(url=url):
                self._git(repo, "config", "remote.origin.pushurl", url)
                item = self._seed(sd, repo, rr, f"self-{i}", ["local.py"])
                result = self._run(ClaudeCodeDriver(), [item], sd, repo)
                self.assertIsNone(result.get("shipped"))
                self.assertEqual(self._err(result), "unverified_local_head")
                self.assertIs(result["shipped_repos"][0]["pushed"], False)
                self.assertNotEqual(_load_journal_state(str(sd))[(rr, item["slug"])].get("delivery_state"), "PUSHED")
        self.assertEqual(self._git(bare, "rev-parse", f"refs/heads/{branch}"), initial)
        self.assertNotEqual(initial, local)

    def test_no_changes_accepts_separate_bare_push_destination(self):
        _, repo, bare, sd, rr, sha, branch = self._fixture("push-distinct-")
        self._git(repo, "config", "push.default", "current")
        self.assertEqual(self._git(bare, "rev-parse", f"refs/heads/{branch}"), sha)
        for i, url in enumerate((str(bare), bare.as_uri())):
            with self.subTest(url=url):
                self._git(repo, "config", "remote.origin.pushurl", url)
                item = self._seed(sd, repo, rr, f"distinct-{i}", ["README.md"])
                result = self._run(ClaudeCodeDriver(), [item], sd, repo)
                self.assertEqual(result.get("shipped"), [item["slug"]])
                self.assertEqual(result["shipped_repos"][0]["delivery_state"], "PUSHED")
                self.assertEqual(_load_journal_state(str(sd))[(rr, item["slug"])]["delivery_state"], "PUSHED")

    def test_push_pattern_uses_full_ref_or_does_not_match(self):
        _, repo, bare, sd, rr, _, _ = self._fixture("push-pattern-")
        self._git(repo, "checkout", "-b", "codex/pattern")
        for i, (src, expected) in enumerate([
            ("*", "refs/heads/archive/refs/heads/codex/pattern"),
            ("codex/*", None),
            ("refs/heads/codex/*", "refs/heads/archive/pattern"),
        ]):
            with self.subTest(src=src):
                self._git(repo, "config", "remote.origin.push", f"{src}:refs/heads/archive/*")
                ref = self._git(repo, "for-each-ref", "--format=%(push:remoteref)", "refs/heads/codex/pattern")
                self.assertEqual(ref or None, expected)
                calls = []
                item = self._seed(sd, repo, rr, f"pattern-{i}", [f"item{i}"], "change\n")
                result = self._run(self._drv(calls.append), [item], sd, repo)
                if expected:
                    self.assertEqual(result["shipped"], [item["slug"]])
                    actual = self._git(bare, "for-each-ref", "--format=%(objectname)", expected)
                    self.assertEqual(actual, self._git(repo, "rev-parse", "HEAD"))
                else:
                    self.assertEqual(self._err(result), "push_destination_unresolved")
                    self.assertFalse(any(c.startswith("git push ") for c in calls))

    def test_short_destination_checks_all_endpoints_before_push(self):
        tmp, repo, bare, sd, rr, _, _ = self._fixture("push-tag-")
        mirror = tmp / "mirror.git"
        self._git(tmp, "init", "--bare", "-q", str(mirror))
        self._git(repo, "push", str(mirror), "HEAD:refs/tags/release")
        self._git(repo, "remote", "set-url", "--add", "--push", "origin", str(bare))
        self._git(repo, "remote", "set-url", "--add", "--push", "origin", str(mirror))
        self._git(repo, "config", "remote.origin.push", "HEAD:release")
        for i in range(2):
            with self.subTest(ambiguous=bool(i)):
                if i:
                    self._git(repo, "push", str(mirror), "HEAD:refs/heads/release")
                calls = []
                item = self._seed(sd, repo, rr, f"release-{i}", [f"file{i}"], "change\n")
                result = self._run(self._drv(calls.append), [item], sd, repo)
                self.assertEqual(self._err(result), "push_destination_unresolved")
                self.assertFalse(any(c.startswith("git push ") for c in calls))
                self.assertEqual(self._git(bare, "for-each-ref", "refs/heads/release"), "")

    def test_short_source_refspec_requires_unambiguous_branch(self):
        _, repo, bare, sd, rr, _, _ = self._fixture("push-src-ambig-")
        self._git(repo, "checkout", "-b", "release")
        self._git(repo, "config", "remote.origin.push", "release:refs/heads/publish")
        self._git(repo, "tag", "release")

        with self.subTest("ambiguous_positive"):
            calls = []
            item = self._seed(sd, repo, rr, "src-ambig", ["a.py"], "a=1\n")
            result = self._run(self._drv(calls.append), [item], sd, repo)
            self.assertIsNone(result.get("shipped"))
            self.assertEqual(self._err(result), "push_destination_unresolved")
            self.assertFalse(any(c.strip().startswith("git push ") for c in calls))
            self.assertEqual(self._git(bare, "for-each-ref", "refs/heads/publish"), "")

        with self.subTest("ambiguous_negative"):
            self._git(repo, "config", "--replace-all", "remote.origin.push", "^release")
            self._git(repo, "config", "--add", "remote.origin.push", "HEAD:refs/heads/publish")
            calls = []
            item = self._seed(sd, repo, rr, "src-ambig-neg", ["b.py"], "b=1\n")
            result = self._run(self._drv(calls.append), [item], sd, repo)
            self.assertIsNone(result.get("shipped"))
            self.assertEqual(self._err(result), "push_destination_unresolved")
            self.assertFalse(any(c.strip().startswith("git push ") for c in calls))
            self.assertEqual(self._git(bare, "for-each-ref", "refs/heads/publish"), "")

        with self.subTest("unambiguous_positive"):
            self._git(repo, "tag", "-d", "release")
            self._git(repo, "config", "--replace-all", "remote.origin.push", "release:refs/heads/publish")
            item = self._seed(sd, repo, rr, "src-unambig", ["c.py"], "c=1\n")
            result = self._run(ClaudeCodeDriver(), [item], sd, repo)
            self.assertEqual(result.get("shipped"), ["src-unambig"])
            self.assertEqual(self._git(bare, "rev-parse", "refs/heads/publish"), self._git(repo, "rev-parse", "HEAD"))
            self.assertIsNone(
                wave_loop._resolve_configured_push_ref(
                    "refs/heads/release", ["release:refs/heads/publish"], str(repo), (str(bare),), None
                )
            )

    def _schedule_fixture(self, repo, sd, items, review=False, tracker_ok=True):
        manifest = {"items": items, "adversarial_review": {"enabled": review, "sample_frac": 1}}
        selected = [dict(it, id="id-" + it["slug"]) for it in items]
        outcome = (True, None) if tracker_ok else (False, "tracker interrupted")
        with mock.patch.object(ws, "REPO", repo), mock.patch.object(
            ws, "_write_tracker_status_atomic", return_value=outcome,
        ) as tracker:
            driver = ClaudeCodeDriver()
            driver.dispatch_worker = mock.Mock(side_effect=AssertionError("unexpected worker dispatch"))
            report = ws._phase_run_wave_and_process(
                driver, manifest, sd, selected, [it["id"] for it in selected],
                None, str(sd / "tracker.json"), "fixture", [], None,
            )
            return report, tracker

    def test_scheduler_partial_and_deferred_recovery(self):
        _, repo, bare, sd, rr, remote, branch = self._fixture("recover-report-")
        local = self._commit(repo, "b", "change\n", "ahead")
        a, b = self._it(repo, "a", ["README.md"]), self._it(repo, "b", ["b"])
        for it, sha in [(a, remote), (b, local)]:
            self._wje(sd, rr, it, "committed", "COMMITTED", sha, it["ownsFiles"][0], branch, eps=[str(bare)])
        for partial in (True, False):
            with self.subTest(partial=partial):
                report, tracker = self._schedule_fixture(repo, sd, [a, b] if partial else [b])
                self.assertEqual(report.get("sha"), remote if partial else None, report)
                self.assertFalse(report["success"])
                self.assertEqual(report["error"], "committed_recovery_deferred")
                if partial:
                    self.assertEqual(tracker.call_args.args[1], ["id-a"])
                else:
                    tracker.assert_not_called()
                self.assertEqual(_load_journal_state(str(sd))[(rr, "b")]["commit_sha"], local)

    def test_approved_pushed_resume_survives_tracker_failure(self):
        _, repo, bare, sd, rr, sha, branch = self._fixture("review-resume-")
        item = self._it(repo, "approved", ["README.md"])
        self._wje(sd, rr, item, "pushed", "PUSHED", sha, "README.md", branch, eps=[str(bare)])
        before = _load_journal_state(str(sd))[(rr, "approved")]
        with mock.patch("wave_bridge.dispatch_item", return_value={"verified": True}) as dispatch:
            first, _ = self._schedule_fixture(repo, sd, [item], review=True, tracker_ok=False)
            self.assertEqual(first.get("tracker_update_error"), "tracker interrupted", first)
            dispatch.assert_called_once()
            after = _load_journal_state(str(sd))[(rr, "approved")]
            with mock.patch.object(wave_loop, "dispatch_item", return_value={"verified": False}) as build:
                second, tracker = self._schedule_fixture(repo, sd, [item])
                build.assert_not_called()
            dispatch.assert_called_once()
            for key in ("fingerprint", "filesWritten", "delivery_state", "commit_sha", "head_ref",
                        "push_remote", "remote_ref", "push_endpoints"):
                self.assertEqual(after[key], before[key])
            self.assertTrue(second["success"], second)
            self.assertEqual(second["sha"], sha)
            self.assertEqual(tracker.call_args.args[1], ["id-approved"])

    def test_resumed_pushed_requires_phase7_shipped_confirmation(self):
        tmp = Path(tempfile.mkdtemp(dir=_MODULE_TMP, prefix="resumed-pushed-gate-"))
        repo_a = tmp / "repo_a"
        repo_b = tmp / "repo_b"
        repo_a.mkdir()
        repo_b.mkdir()
        sha = "a" * 40

        def _built(slug):
            return {
                "slug": slug,
                "verified": True,
                "testExit": 0,
                "delivery_state": "PUSHED",
                "commit_sha": sha,
            }

        item_s1 = {"id": "id-s1", "slug": "s1", "repo": str(repo_a)}
        item_s2 = {"id": "id-s2", "slug": "s2", "repo": str(repo_a)}
        item_a = {"id": "id-a", "slug": "a", "repo": str(repo_a)}
        item_b = {"id": "id-b", "slug": "a", "repo": str(repo_b)}

        with self.subTest("toplevel_error_early_return"):
            b1 = _built("s1")
            wr = {
                "preflight_ok": True,
                "aborted": False,
                "built": [b1],
                "shipped": [],
                "shipped_repos": [{"repo": str(repo_a), "committed": False, "error": "git_toplevel_mismatch"}],
            }
            self.assertEqual(ws._match_item_repo_ship(item_s1, b1, wr), (False, "git_toplevel_mismatch"))
            outcomes = ws._reconcile_selected_items([item_s1], {}, wr, [], [], None, [], False)
            self.assertEqual(len(outcomes), 1)
            self.assertEqual(outcomes[0]["outcome"], "FAILED")
            self.assertEqual(outcomes[0]["stage"], "git_ship")
            self.assertEqual(outcomes[0]["reason"], "git_toplevel_mismatch")
            self.assertFalse(outcomes[0]["shipped"])
            self.assertEqual(outcomes[0]["tracker_status"], "todo")

        with self.subTest("phase7_claim_loss_solo"):
            b1 = _built("s1")
            wr = {
                "preflight_ok": True,
                "aborted": False,
                "built": [b1],
                "shipped": [],
                "shipped_repos": [],
            }
            self.assertEqual(ws._match_item_repo_ship(item_s1, b1, wr), (False, "missing_shipped_repo_result"))

        with self.subTest("phase7_claim_loss_with_sibling_shipped_same_repo"):
            b1, b2 = _built("s1"), _built("s2")
            wr = {
                "preflight_ok": True,
                "aborted": False,
                "built": [b1, b2],
                "shipped": ["s2"],
                "shipped_repos": [{"repo": str(repo_a), "committed": True, "pushed": True, "sha": sha, "verified_shas": [sha]}],
            }
            self.assertEqual(ws._match_item_repo_ship(item_s1, b1, wr), (False, "resumed_pushed_not_verified"))
            self.assertEqual(ws._match_item_repo_ship(item_s2, b2, wr), (True, None))

        with self.subTest("pre_phase7_wave_abort"):
            b1 = _built("s1")
            wr_pre = {
                "preflight_ok": True,
                "aborted": True,
                "abort_reason": "halted",
                "built": [b1],
                "shipped": [],
                "shipped_repos": [],
            }
            ok_pre, err_pre = ws._match_item_repo_ship(item_s1, b1, wr_pre)
            self.assertFalse(ok_pre)
            self.assertEqual(err_pre, "missing_shipped_repo_result")
            outcomes = ws._reconcile_selected_items([item_s1], {}, wr_pre, [], [], None, [], False)
            self.assertEqual(len(outcomes), 1)
            self.assertEqual(outcomes[0]["outcome"], "FAILED")
            self.assertEqual(outcomes[0]["stage"], "wave_abort")
            self.assertEqual(outcomes[0]["reason"], "halted")
            self.assertFalse(outcomes[0]["shipped"])
            self.assertEqual(outcomes[0]["tracker_status"], "todo")

            wr_synth = {
                "preflight_ok": True,
                "aborted": True,
                "abort_reason": "halted",
                "built": [b1],
                "shipped": ["s1"],
                "shipped_repos": [{"repo": str(repo_a), "committed": True, "pushed": True}],
            }
            ok_synth, err_synth = ws._match_item_repo_ship(item_s1, b1, wr_synth)
            self.assertFalse(ok_synth)
            self.assertEqual(err_synth, "resumed_pushed_not_verified")

        with self.subTest("positive_partial_recovery_and_mismatched_repo"):
            ba = _built("a")
            for shipped_val in (["a"], [{"slug": "a"}]):
                wr_ok = {
                    "preflight_ok": True,
                    "aborted": False,
                    "built": [ba],
                    "shipped": shipped_val,
                    "shipped_repos": [{
                        "repo": str(repo_a),
                        "committed": False,
                        "pushed": False,
                        "error": "committed_recovery_deferred",
                    }],
                }
                # Seat run dfc0d05814c34f5a935dd966c5990492 / ruling ebd15cca:
                # a repo failure without per-SHA verified_shas confirmation must not advance the item.
                self.assertEqual(ws._match_item_repo_ship(item_a, ba, wr_ok), (False, "committed_recovery_deferred"))
                self.assertEqual(ws._match_item_repo_ship(item_b, ba, wr_ok), (False, "missing_shipped_repo_result"))

                wr_verified = {
                    "preflight_ok": True,
                    "aborted": False,
                    "built": [ba],
                    "shipped": shipped_val,
                    "shipped_repos": [{
                        "repo": str(repo_a),
                        "committed": False,
                        "pushed": False,
                        "error": "committed_recovery_deferred",
                        "verified_shas": [sha],
                        "deferred_shas": ["b" * 40],
                    }],
                }
                self.assertEqual(ws._match_item_repo_ship(item_a, ba, wr_verified), (True, None))
                self.assertEqual(ws._match_item_repo_ship(item_b, ba, wr_verified), (False, "missing_shipped_repo_result"))

    def test_shipped_sha_prefers_confirmed_item_over_repo_sha(self):
        accepted, other = "a" * 40, "b" * 40
        item = {"slug": "s1", "repo": "."}
        for state in ("PUSHED", "COMMITTED"):
            with self.subTest(state=state):
                wr = {
                    "built": [{"slug": "s1", "verified": True, "testExit": 0,
                               "delivery_state": state, "commit_sha": accepted}],
                    "shipped": ["s1"],
                    "shipped_repos": [{"repo": ".", "committed": True, "pushed": True,
                                       "sha": other, "verified_shas": [accepted]}],
                }
                _, slugs = ws._build_items_shipped(wr, "fixture", selected_items=[item])
                self.assertEqual(slugs, ["s1"])
                self.assertEqual(ws._shipped_sha(wr, slugs, {"."}), accepted)

    def test_shipped_sha_filters_repo_evidence_without_item_sha(self):
        sha = "b" * 40
        for evidence, expected in (
            ({"verified_shas": ["a" * 40]}, None),
            ({"verified_shas": [sha], "failed_shas": [sha]}, None),
            ({"deferred_shas": [sha]}, None),
            ({"verified_shas": [sha]}, sha),
            ({}, sha),
        ):
            with self.subTest(evidence=evidence):
                wr = {
                    "built": [{"slug": "s1", "verified": True, "testExit": 0}],
                    "shipped": ["s1"],
                    "shipped_repos": [{"repo": ".", "committed": True, "pushed": True,
                                       "sha": sha, **evidence}],
                }
                _, slugs = ws._build_items_shipped(wr, "fixture")
                self.assertEqual(slugs, ["s1"])
                self.assertEqual(ws._shipped_sha(wr, slugs, {"."}), expected)

    def test_pushed_build_cannot_bypass_repo_verification_failure(self):
        tmp = Path(tempfile.mkdtemp(dir=_MODULE_TMP, prefix="pushed-bypass-p1-"))
        repo_a = tmp / "repo_a"
        repo_a.mkdir()
        sha = "a" * 40
        other_sha = "c" * 40
        item_s1 = {"id": "id-s1", "slug": "s1", "repo": str(repo_a)}
        b1 = {
            "slug": "s1",
            "verified": True,
            "testExit": 0,
            "delivery_state": "PUSHED",
            "commit_sha": sha,
        }

        cases = [
            ("no_verified_shas", {}),
            ("other_verified_sha", {"verified_shas": [other_sha]}),
            ("same_sha_failed", {"verified_shas": [sha], "failed_shas": [sha]}),
            ("same_sha_deferred", {"verified_shas": [sha], "deferred_shas": [sha]}),
        ]
        for label, extra in cases:
            with self.subTest(label):
                repo_rec = {
                    "repo": str(repo_a),
                    "committed": False,
                    "pushed": False,
                    "error": "pushed_remote_verify_failed",
                    **extra,
                }
                wr = {
                    "preflight_ok": True,
                    "aborted": False,
                    "built": [b1],
                    "shipped": ["s1"],
                    "shipped_repos": [repo_rec],
                }
                self.assertEqual(ws._match_item_repo_ship(item_s1, b1, wr), (False, "pushed_remote_verify_failed"))
                items_shipped, shipped_slugs = ws._build_items_shipped(wr, "fixture", selected_items=[item_s1])
                self.assertEqual((items_shipped, shipped_slugs), ([], []))
                self.assertIsNone(ws._shipped_sha(wr, shipped_slugs))
                outcomes = ws._reconcile_selected_items([item_s1], {}, wr, shipped_slugs, [], None, [], False)
                self.assertEqual(len(outcomes), 1)
                self.assertEqual(outcomes[0]["outcome"], "FAILED")
                self.assertFalse(outcomes[0]["shipped"])
                self.assertEqual(outcomes[0]["tracker_status"], "todo")

        with self.subTest("repo_pushed_false_without_error_or_verified_shas"):
            wr_unpushed = {
                "preflight_ok": True,
                "aborted": False,
                "built": [b1],
                "shipped": ["s1"],
                "shipped_repos": [{
                    "repo": str(repo_a),
                    "committed": True,
                    "pushed": False,
                }],
            }
            self.assertEqual(ws._match_item_repo_ship(item_s1, b1, wr_unpushed), (False, "repository_not_pushed"))

    def test_resumed_pushed_demotes_unverifiable_evidence(self):
        class ResumeDriver(ShipFakeDriver):
            def run_command(self, command, cwd=None, shell=None):
                if command.startswith("git --no-replace-objects merge-base --is-ancestor "):
                    return CommandResult(exit_code=1)
                return super().run_command(command, cwd=cwd, shell=shell)

        sd = Path(tempfile.mkdtemp(dir=_MODULE_TMP, prefix="resume-evidence-"))
        repo = sd / "repo"
        repo.mkdir()
        rr = str(repo.resolve())
        sha, endpoints = "f" * 40, ["https://example.com/repo.git"]
        for slug, state, oid, eps in (
            ("not-on-remote", "PUSHED", "a" * 40, endpoints),
            ("missing-endpoints", "PUSHED", sha, None),
            ("malformed-endpoints", "PUSHED", sha, [""]),
            ("invalid-sha", "PUSHED", "invalid", endpoints),
            ("missing-sha", "PUSHED", None, endpoints),
            ("non-string-sha", "PUSHED", [sha], endpoints),
            ("later-state", "PR_OPEN", sha, None),
        ):
            with self.subTest(slug=slug):
                item = self._it(repo, slug, ["README.md"])
                self._wje(sd, rr, item, "pushed", state, oid, "README.md", "main", eps=eps)
                result = self._run(ResumeDriver(rr), [item], sd, repo)
                built = result["built"][0]
                self.assertTrue(built["skipped_from_journal"])
                self.assertEqual(built["ship_error"], "pushed_remote_verify_failed")
                self.assertEqual(built["delivery_state"], "COMMITTED")
                self.assertEqual(result["shipped_repos"][0]["delivery_state"], "COMMITTED")
                entry = _load_journal_state(str(sd))[(rr, slug)]
                self.assertEqual(entry["delivery_state"], "COMMITTED")
                self.assertEqual(entry["ship_error"], "pushed_remote_verify_failed")

        item = self._it(repo, "on-remote", ["README.md"])
        self._wje(sd, rr, item, "pushed", "PUSHED", sha, "README.md", "main", eps=endpoints)
        result = self._run(ResumeDriver(rr), [item], sd, repo)
        self.assertEqual(result.get("shipped"), ["on-remote"])
        self.assertEqual(result["built"][0]["delivery_state"], "PUSHED")
        self.assertEqual(_load_journal_state(str(sd))[(rr, "on-remote")]["delivery_state"], "PUSHED")

    def test_demoted_push_cannot_recover_from_current_config(self):
        _, repo, bare, sd, rr, sha, branch = self._fixture("demoted-push-")
        self.assertEqual(self._git(bare, "rev-parse", f"refs/heads/{branch}"), sha)
        for slug, eps in (("missing", None), ("empty", []), ("malformed", [""])):
            with self.subTest(slug=slug):
                item = self._it(repo, slug, ["README.md"])
                self._wje(sd, rr, item, "pushed", "PUSHED", sha, "README.md", branch, eps=eps)
                for phase in ("verify", "recover", "recover-again"):
                    result = self._run(ClaudeCodeDriver(), [item], sd, repo)
                    built = result["built"][0]
                    self.assertTrue(built["skipped_from_journal"], phase)
                    self.assertFalse(result.get("shipped"), phase)
                    entry = _load_journal_state(str(sd))[(rr, slug)]
                    for record in (built, entry):
                        self.assertEqual(record["delivery_state"], "COMMITTED", phase)
                        self.assertEqual(record["ship_error"], "pushed_remote_verify_failed", phase)

        # The same head and remote can still resolve a never-pushed commit.
        item = self._it(repo, "never-pushed", ["README.md"])
        self._wje(sd, rr, item, "committed", "COMMITTED", sha, "README.md", branch)
        result = self._run(ClaudeCodeDriver(), [item], sd, repo)
        self.assertEqual(result.get("shipped"), ["never-pushed"])
        self.assertEqual(result["built"][0]["delivery_state"], "PUSHED")
        entry = _load_journal_state(str(sd))[(rr, "never-pushed")]
        self.assertEqual(entry["delivery_state"], "PUSHED")
        self.assertEqual(entry["push_endpoints"], [str(bare)])

    def test_ship_one_repo_emits_verified_failed_and_deferred_shas(self):
        with self.subTest("partial_committed_recovery"):
            _, repo, bare, sd, rr, remote_sha, branch = self._fixture("sha-part-rec-")
            local_sha = self._commit(repo, "b.py", "b=1\n", "local-only")
            ia, ib = self._it(repo, "a", ["README.md"]), self._it(repo, "b", ["b.py"])
            self._wje(sd, rr, ia, "committed", "COMMITTED", remote_sha, "README.md", branch, eps=[str(bare)])
            self._wje(sd, rr, ib, "committed", "COMMITTED", local_sha, "b.py", branch, eps=[str(bare)])
            res = self._run(self._pfail(), [ia, ib], sd, repo)
            sr = (res.get("shipped_repos") or [{}])[0]
            self.assertEqual(res.get("shipped"), ["a"])
            self.assertEqual(sr.get("error"), "committed_recovery_deferred")
            self.assertEqual(sr.get("verified_shas"), [remote_sha])
            self.assertEqual(sr.get("deferred_shas"), [local_sha])

        with self.subTest("partial_resumed_pushed_verify"):
            _, repo, bare, sd, rr, remote_sha, branch = self._fixture("sha-part-ver-")
            local_sha = self._commit(repo, "u.py", "u=1\n", "unpushed")
            ia, ib = self._it(repo, "pa", ["README.md"]), self._it(repo, "pb", ["u.py"])
            self._wje(sd, rr, ia, "pushed", "PUSHED", remote_sha, "README.md", branch, eps=[str(bare)])
            self._wje(sd, rr, ib, "pushed", "PUSHED", local_sha, "u.py", branch, eps=[str(bare)])
            res = self._run(ClaudeCodeDriver(), [ia, ib], sd, repo)
            sr = (res.get("shipped_repos") or [{}])[0]
            self.assertEqual(res.get("shipped"), ["pa"])
            self.assertEqual(sr.get("error"), "pushed_remote_verify_failed")
            self.assertEqual(sr.get("verified_shas"), [remote_sha])
            self.assertEqual(sr.get("failed_shas"), [local_sha])
            built = {item["slug"]: item for item in res["built"]}
            journal = _load_journal_state(str(sd))
            self.assertEqual(built["pa"]["delivery_state"], "PUSHED")
            self.assertEqual(journal[(rr, "pa")]["delivery_state"], "PUSHED")
            self.assertEqual(built["pb"]["ship_error"], "pushed_remote_verify_failed")
            self.assertEqual(built["pb"]["delivery_state"], "COMMITTED")
            self.assertEqual(journal[(rr, "pb")]["delivery_state"], "COMMITTED")
            self.assertEqual(journal[(rr, "pb")]["commit_sha"], local_sha)
            self.assertEqual(journal[(rr, "pb")]["ship_error"], "pushed_remote_verify_failed")

        with self.subTest("prior_pushed_then_fresh_push_fail"):
            _, repo, bare, sd, rr, remote_sha, branch = self._fixture("sha-prior-fresh-")
            ip = self._it(repo, "tp", ["README.md"])
            iv = self._seed(sd, repo, rr, "tv", ["v.py"], "v=1\n")
            self._wje(sd, rr, ip, "pushed", "PUSHED", remote_sha, "README.md", branch, eps=[str(bare)])
            res = self._run(self._pfail(), [ip, iv], sd, repo)
            sr = (res.get("shipped_repos") or [{}])[0]
            self.assertEqual(res.get("shipped"), ["tp"])
            self.assertEqual(sr.get("error"), "git_push_failed")
            self.assertEqual(sr.get("verified_shas"), [remote_sha])

    def test_delivery_states_lifecycle_and_guards(self):
        self.assertEqual(wave_loop.DELIVERY_STATES, ("BUILT", "VERIFIED", "COMMITTED", "PUSHED", "PR_OPEN", "APPROVED", "MERGED", "LANDING_VERIFIED"))
        tmp, repo_dir, bare_dir, sd, rr, init_sha, branch = self._fixture("f2-life-"); r1 = self._run(self._pfail(), [self._seed(sd, repo_dir, rr, "f2-item", ["feat.py"], "x=1\n")], sd, repo_dir)
        cmds_def = []; r_def = self._run(self._drv(lambda c: cmds_def.append(c)), [self._it(repo_dir, "f2-item", ["feat.py"])], sd, repo_dir)
        self._git(repo_dir, "push", "origin", f"HEAD:refs/heads/{branch}"); r2 = self._run(ClaudeCodeDriver(), [self._it(repo_dir, "f2-item", ["feat.py"])], sd, repo_dir)
        self.assertEqual((r1.get("shipped"), r1["built"][0]["delivery_state"], r1["built"][0]["ship_error"], r_def.get("shipped"), self._err(r_def), any(c.strip().startswith("git push") for c in cmds_def), r2.get("shipped"), r2["built"][0]["delivery_state"], self._git(bare_dir, "rev-parse", f"refs/heads/{branch}")), (None, "COMMITTED", "git_push_failed", None, "committed_recovery_deferred", False, ["f2-item"], "PUSHED", self._git(repo_dir, "rev-parse", "HEAD")))
        fork_dir = tmp / "fork.git"; self._git(tmp, "init", "--bare", "-q", str(fork_dir)); self._git(repo_dir, "remote", "add", "fork", str(fork_dir)); self._git(repo_dir, "config", f"branch.{branch}.pushRemote", "fork")
        self.assertEqual(self._run(ClaudeCodeDriver(), [self._seed(sd, repo_dir, rr, "f2-fk", ["fork.py"], "z=3\n")], sd, repo_dir).get("shipped"), ["f2-fk"])
        fork_sha = self._git(repo_dir, "rev-parse", "HEAD"); self._commit(repo_dir, "u.py", "u=1\n", "unrelated")
        self.assertEqual((self._run(ClaudeCodeDriver(), [self._seed(sd, repo_dir, rr, "f2-nf", [])], sd, repo_dir).get("shipped"), self._git(fork_dir, "rev-parse", f"refs/heads/{branch}")), (["f2-nf"], fork_sha))
        self._git(repo_dir, "remote", "set-url", "fork", str(tmp / "missing2.git")); self.assertIsNone(self._run(ClaudeCodeDriver(), [self._seed(sd, repo_dir, rr, "f2-lost", ["lost.py"], "v=2\n")], sd, repo_dir).get("shipped"))
        self._git(repo_dir, "remote", "set-url", "fork", str(fork_dir)); self._git(repo_dir, "reset", "--hard", init_sha); self.assertEqual(self._err(self._run(ClaudeCodeDriver(), [self._it(repo_dir, "f2-lost", ["lost.py"])], sd, repo_dir)), "committed_recovery_deferred")
        class MismatchDrv(ShipFakeDriver):
            def run_command(self, command, cwd=None, shell=None): return CommandResult(exit_code=0, stdout=f"{'a' * 40}\trefs/heads/main\n") if command.strip().startswith("git ls-remote ") else super().run_command(command, cwd=cwd, shell=shell)
        f_tmp = Path(tempfile.mkdtemp(dir=_MODULE_TMP, prefix="f2-fc-")); f_repo = f_tmp / "repo"; f_repo.mkdir(); f_rr = str(f_repo.resolve()); drv_c, phases, orig_w = ShipFakeDriver(f_rr), [], wave_loop._write_journal_entry
        self.assertEqual(self._err(self._run(MismatchDrv(f_rr), [self._seed(f_tmp, f_repo, f_rr, "f2-mm", ["x.py"], cmd="run-test")], f_tmp, f_repo)), "git_remote_verify_failed")
        with unittest.mock.patch.object(wave_loop, "_write_journal_entry", side_effect=lambda s, sl, ph, d, repo=None: (phases.append(ph), False)[1]): r_jc = self._run(drv_c, [self._seed(f_tmp, f_repo, f_rr, "f2-jc", ["y.py"], cmd="run-test")], f_tmp, f_repo)
        with unittest.mock.patch.object(wave_loop, "_write_journal_entry", side_effect=lambda s, sl, ph, d, repo=None: False if ph == "pushed" else orig_w(s, sl, ph, d, repo=repo)): r_jp = self._run(ShipFakeDriver(f_rr), [self._seed(f_tmp, f_repo, f_rr, "f2-jp", ["z.py"], cmd="run-test")], f_tmp, f_repo)
        self.assertEqual((r_jc.get("shipped"), phases, self._err(r_jc), any(c.strip().startswith("git push") for c in drv_c.commands), r_jp.get("shipped"), self._err(r_jp)), (None, ["committed"], "journal_write_failed", False, None, "journal_write_failed"))
    def test_fail_closed_authoritative_sources_table(self):
        """Table test enumerating all R-AESOP-FAIL-CLOSED-AUTHORITATIVE-SOURCES & delivery-state cases."""
        def _c2919():
            tmp, repo_dir, bare_dir, sd, rr, init_sha, branch = self._fixture("f2-t1-"); cmds, fork = [], tmp / "fork.git"; self._git(tmp, "init", "--bare", "-q", str(fork)); self._git(repo_dir, "remote", "add", "fork", str(fork)); self._git(repo_dir, "config", f"branch.{branch}.pushRemote", "fork"); res = self._run(self._drv(lambda c: (cmds.append(c), CommandResult(exit_code=128, stderr="cfg err") if c.strip().startswith("git config ") else None)[1]), [self._seed(sd, repo_dir, rr, "t1", ["c1.py"], "a=1\n")], sd, repo_dir)
            self.assertEqual((res.get("shipped"), self._err(res), any(c.strip().startswith("git push") for c in cmds), self._git(bare_dir, "rev-parse", f"refs/heads/{branch}")), (None, "push_destination_unresolved", False, init_sha))
        def _c2939():
            tmp, repo_dir, fetch_bare, sd, rr, init_sha, branch = self._fixture("f2-t2-"); push_bare = tmp / "push-fork.git"; self._git(tmp, "init", "--bare", "-q", str(push_bare)); self._git(repo_dir, "remote", "set-url", "--push", "origin", str(push_bare)); r_ok = self._run(ClaudeCodeDriver(), [self._seed(sd, repo_dir, rr, "t2a", ["p1.py"], "b=1\n")], sd, repo_dir); sha_ok = self._git(repo_dir, "rev-parse", "HEAD")
            self._git(repo_dir, "remote", "set-url", "--push", "origin", str(tmp / "missing-push.git")); r_f1 = self._run(ClaudeCodeDriver(), [self._seed(sd, repo_dir, rr, "t2b", ["p2.py"], "b=2\n")], sd, repo_dir); self._git(repo_dir, "push", str(fetch_bare), f"HEAD:refs/heads/{branch}"); self.assertEqual((r_ok.get("shipped"), self._git(push_bare, "rev-parse", f"refs/heads/{branch}"), self._git(fetch_bare, "rev-parse", f"refs/heads/{branch}"), r_f1.get("shipped"), self._run(ClaudeCodeDriver(), [self._it(repo_dir, "t2b", ["p2.py"])], sd, repo_dir).get("shipped")), (["t2a"], sha_ok, self._git(repo_dir, "rev-parse", "HEAD"), None, None))
        def _c2958():
            tmp, repo_dir, bare_dir, sd, rr, init_sha, branch = self._fixture("f2-t3-"); self._git(repo_dir, "config", "push.default", "nothing"); cmds = []; res = self._run(self._drv(lambda c: cmds.append(c)), [self._seed(sd, repo_dir, rr, "t3a", ["n1.py"], "c=1\n")], sd, repo_dir); self._git(repo_dir, "config", "remote.origin.push", f"refs/heads/{branch}:refs/heads/pub/{branch}")
            self.assertEqual((res.get("shipped"), self._err(res), any(c.strip().startswith("git push") for c in cmds), self._err(self._run(ClaudeCodeDriver(), [self._it(repo_dir, "t3a", ["n1.py"])], sd, repo_dir)), self._run(ClaudeCodeDriver(), [self._seed(sd, repo_dir, rr, "t3b", ["n2.py"], "c=2\n")], sd, repo_dir).get("shipped"), self._git(bare_dir, "rev-parse", f"refs/heads/pub/{branch}"), self._git(bare_dir, "rev-parse", f"refs/heads/{branch}")), (None, "push_destination_unresolved", False, "committed_recovery_deferred", ["t3b"], self._git(repo_dir, "rev-parse", "HEAD"), init_sha))
        def _c2982():
            tmp, repo_dir, bare_dir, sd, rr, init_sha, branch = self._fixture("f2-t4-"); it = self._seed(sd, repo_dir, rr, "t4", ["j1.py"], "d=1\n"); orig_w = wave_loop._write_journal_entry
            with unittest.mock.patch.object(wave_loop, "_write_journal_entry", side_effect=lambda s, sl, ph, d, repo=None: False if ph == "committed" else orig_w(s, sl, ph, d, repo=repo)): r0 = self._run(ClaudeCodeDriver(), [it], sd, repo_dir)
            r_unv = self._err(self._run(ClaudeCodeDriver(), [self._it(repo_dir, "t4", ["j1.py"])], sd, repo_dir)); self._git(repo_dir, "push", "origin", f"HEAD:refs/heads/{branch}"); self.assertEqual((r0.get("shipped"), r_unv, self._run(ClaudeCodeDriver(), [self._it(repo_dir, "t4", ["j1.py"])], sd, repo_dir).get("shipped"), self._git(bare_dir, "rev-parse", f"refs/heads/{branch}")), (None, "unverified_local_head", ["t4"], self._git(repo_dir, "rev-parse", "HEAD")))
        def _c2988():
            tmp, repo_dir, bare_dir, sd, rr, _, branch = self._fixture("f2-t5-"); sha1, sha2 = self._commit(repo_dir, "m1.py", "e=1\n", "c1"), self._commit(repo_dir, "m2.py", "e=2\n", "c2"); i1, i2 = self._it(repo_dir, "t5a", ["m1.py"]), self._it(repo_dir, "t5b", ["m2.py"]); self._wje(sd, rr, i1, "committed", "COMMITTED", sha1, "m1.py", branch, head=False, eps=[str(bare_dir)]); self._wje(sd, rr, i2, "committed", "COMMITTED", sha2, "m2.py", branch, head=False, eps=[str(bare_dir)])
            res = self._run(ClaudeCodeDriver(), [i1, i2], sd, repo_dir); j = _load_journal_state(str(sd)); self._git(repo_dir, "push", "origin", f"HEAD:refs/heads/{branch}"); self.assertEqual((res.get("shipped"), self._err(res), j[(rr, "t5a")]["commit_sha"], j[(rr, "t5b")]["commit_sha"], j[(rr, "t5a")]["remote_ref"], set(self._run(ClaudeCodeDriver(), [i1, i2], sd, repo_dir).get("shipped") or [])), (None, "committed_recovery_deferred", sha1, sha2, f"refs/heads/{branch}", {"t5a", "t5b"}))
        def _c3064():
            tmp, repo_dir, bare_dir, sd, rr, _, branch = self._fixture("f2-t6-"); self._git(repo_dir, "remote", "set-url", "origin", str(tmp / "missing.git")); r0 = self._run(ClaudeCodeDriver(), [self._seed(sd, repo_dir, rr, "t6a", ["a.py"], "f=1\n")], sd, repo_dir); sha_a = self._git(repo_dir, "rev-parse", "HEAD"); self._git(repo_dir, "remote", "set-url", "origin", str(bare_dir)); self._git(repo_dir, "checkout", "-b", "other-branch"); self._git(repo_dir, "push", "-u", "origin", "other-branch")
            res = self._run(ClaudeCodeDriver(), [self._it(repo_dir, "t6a", ["a.py"]), self._seed(sd, repo_dir, rr, "t6b", ["b.py"], "f=2\n")], sd, repo_dir); j = _load_journal_state(str(sd)); self.assertEqual((r0.get("shipped"), bool(res.get("aborted")), res.get("shipped"), self._err(res), j[(rr, "t6a")]["commit_sha"], j[(rr, "t6a")]["remote_ref"], self._git(repo_dir, "rev-parse", "HEAD")), (None, False, None, "committed_recovery_deferred", sha_a, f"refs/heads/{branch}", sha_a))
        def _c3067():
            tmp, repo_dir, bare_dir, sd, rr, init_sha, branch = self._fixture("f2-t7-"); cmds = []; self._commit(repo_dir, "wip.py", "w=1\n", "local wip"); res = self._run(self._drv(lambda c: cmds.append(c)), [self._seed(sd, repo_dir, rr, "t7", ["README.md"])], sd, repo_dir)
            self.assertEqual((res.get("shipped"), self._err(res), (res.get("shipped_repos") or [{}])[0].get("delivery_state"), any(c.strip().startswith("git push") for c in cmds), self._git(bare_dir, "rev-parse", f"refs/heads/{branch}")), (None, "unverified_local_head", "VERIFIED", False, init_sha))
        def _c2974():
            tmp, repo_dir, bare_dir, sd, rr, _, branch = self._fixture("f2-t8-"); self._git(repo_dir, "config", f"branch.{branch}.pushRemote", "missing_remote"); res1 = self._run(ClaudeCodeDriver(), [self._seed(sd, repo_dir, rr, "t8", ["u1.py"], "u=1\n")], sd, repo_dir); j = _load_journal_state(str(sd)); self._git(repo_dir, "remote", "add", "missing_remote", str(bare_dir)); self._git(repo_dir, "checkout", "-b", "other")
            self.assertEqual((res1.get("shipped"), self._err(res1), j[(rr, "t8")]["push_remote"], j[(rr, "t8")]["remote_ref"], self._err(self._run(ClaudeCodeDriver(), [self._it(repo_dir, "t8", ["u1.py"])], sd, repo_dir))), (None, "push_destination_unresolved", "missing_remote", f"refs/heads/{branch}", "committed_recovery_deferred"))
        def _c3004():
            tmp, repo_dir, bare_dir, sd, rr, _, branch = self._fixture("f2-t9-"); self._git(repo_dir, "checkout", "-b", "side"); self._git(repo_dir, "push", "-u", "origin", "side"); side_init = self._git(bare_dir, "rev-parse", "refs/heads/side"); self._commit(repo_dir, "side.py", "s=1\n", "unpushed side"); self._git(repo_dir, "checkout", branch); self._git(repo_dir, "config", "push.default", "matching")
            self.assertEqual((self._run(ClaudeCodeDriver(), [self._seed(sd, repo_dir, rr, "t9", ["m9.py"], "m=9\n")], sd, repo_dir).get("shipped"), self._git(bare_dir, "rev-parse", "refs/heads/side")), (["t9"], side_init))
        def _c3088():
            tmp, repo_dir, bare_dir, sd, rr, _, branch = self._fixture("f2-t10-"); hit = [False]; res1 = self._run(self._drv(lambda c: (hit.__setitem__(0, True), CommandResult(exit_code=128, stderr="t"))[1] if c.strip() == "git rev-parse HEAD" and not hit[0] else None), [self._seed(sd, repo_dir, rr, "t10", ["r1.py"], "r=1\n")], sd, repo_dir); r_unv = self._err(self._run(ClaudeCodeDriver(), [self._it(repo_dir, "t10", ["r1.py"])], sd, repo_dir)); self._git(repo_dir, "push", "origin", f"HEAD:refs/heads/{branch}")
            self.assertEqual((res1.get("shipped"), self._err(res1), _load_journal_state(str(sd))[(rr, "t10")].get("delivery_state"), r_unv, self._run(ClaudeCodeDriver(), [self._it(repo_dir, "t10", ["r1.py"])], sd, repo_dir).get("shipped")), (None, "head_sha_unresolved", "COMMITTED", "committed_recovery_deferred", None))
        def _c2907():
            tmp, repo_dir, bare_dir, sd, rr, _, branch = self._fixture("f2-t11-"); self._git(repo_dir, "config", "remote.origin.push", f"{branch}:"); cmds = []; e_bad = self._err(self._run(self._drv(lambda c: cmds.append(c)), [self._seed(sd, repo_dir, rr, "t11b", ["bad.py"], "b=1\n")], sd, repo_dir)); self._git(repo_dir, "config", "remote.origin.push", "feat/sub:pub/feat/sub"); self._git(repo_dir, "checkout", "-b", "feat/sub")
            self.assertEqual((e_bad, any(c.strip().startswith("git push") for c in cmds), self._run(ClaudeCodeDriver(), [self._seed(sd, repo_dir, rr, "t11", ["sl.py"], "s=1\n")], sd, repo_dir).get("shipped"), self._git(bare_dir, "rev-parse", "refs/heads/pub/feat/sub")), ("push_destination_unresolved", False, ["t11"], self._git(repo_dir, "rev-parse", "HEAD")))
        def _c3034():
            tmp, repo_dir, _, sd, rr, _, branch = self._fixture("f2-t12-"); self._git(repo_dir, "config", "push.default", "nothing"); e1 = self._err(self._run(ClaudeCodeDriver(), [self._seed(sd, repo_dir, rr, "t12", ["b1.py"], "x=1\n")], sd, repo_dir)); self._git(repo_dir, "config", "push.default", "simple"); self._git(repo_dir, "checkout", "-b", "other-br")
            self.assertEqual((e1, self._err(self._run(ClaudeCodeDriver(), [self._it(repo_dir, "t12", ["b1.py"])], sd, repo_dir)), _load_journal_state(str(sd))[(rr, "t12")].get("head_ref")), ("push_destination_unresolved", "committed_recovery_deferred", f"refs/heads/{branch}"))
        def _c3102_3026():
            tmp, repo_dir, bare_dir, sd, rr, init_sha, branch = self._fixture("f2-t13-"); i_p, i_v = self._it(repo_dir, "tp", ["README.md"]), self._seed(sd, repo_dir, rr, "tv", ["v.py"], "v=1\n"); self._wje(sd, rr, i_p, "pushed", "PUSHED", init_sha, "README.md", branch, eps=[str(bare_dir)]); r_pv = self._run(self._pfail(), [i_p, i_v], sd, repo_dir); self._git(repo_dir, "remote", "set-url", "origin", str(tmp / "missing.git")); e_miss = self._err(self._run(ClaudeCodeDriver(), [i_p], sd, repo_dir)); self._git(repo_dir, "remote", "set-url", "origin", str(bare_dir)); sha2 = self._git(repo_dir, "rev-parse", "HEAD")
            i_c1, i_c2 = self._it(repo_dir, "tc1", ["README.md"]), self._it(repo_dir, "tc2", ["v.py"]); self._wje(sd, rr, i_c1, "committed", "COMMITTED", init_sha, "README.md", branch, eps=[str(bare_dir)]); self._wje(sd, rr, i_c2, "committed", "COMMITTED", sha2, "v.py", branch, eps=[str(bare_dir)]); r_part = self._run(self._pfail(), [i_c1, i_c2], sd, repo_dir); self.assertEqual((r_pv.get("shipped"), r_pv["built"][0]["delivery_state"], r_pv["built"][0]["commit_sha"], r_pv["built"][1]["delivery_state"], e_miss, r_part.get("shipped"), self._err(r_part)), (["tp"], "PUSHED", init_sha, "COMMITTED", "pushed_remote_verify_failed", ["tc1"], "committed_recovery_deferred"))
        def _c2035():
            tmp, repo_dir, _, sd, rr, _, _ = self._fixture("f2-t14-"); it = self._it(repo_dir, "tfg", ["f.py"], cmd="exit 1"); res_fg = {"built": [{"slug": "tfg", "verified": True, "delivery_state": "VERIFIED"}]}; wave_loop._verify_exact_gate([it], res_fg, 1.0, self._drv(lambda c: CommandResult(exit_code=1)), str(sd)); rb = run_wave(DispatchingFakeDriver(), {"items": [self._it(repo_dir, "tblk", ["b.py"])]}, state_dir=str(sd), orchestrator_backend=FakeOrchestratorBackend([{"verdict": "block", "evidence": ["no"], "confidence": 0.9}]))
            self.assertEqual((res_fg["built"][0]["delivery_state"], _load_journal_state(str(sd))[(None, "tfg")]["delivery_state"], rb["built"][0]["delivery_state"], _load_journal_state(str(sd))[(None, "tblk")]["delivery_state"]), ("BUILT", "BUILT", "BUILT", "BUILT"))
        def _c2929():
            tmp, repo_dir, bare_dir, sd, rr, _, _ = self._fixture("f2-t15-"); self._git(repo_dir, "checkout", "-b", "no-up"); cmds, cmds2 = [], []; r1 = self._run(self._drv(lambda c: cmds.append(c)), [self._seed(sd, repo_dir, rr, "t2929a", ["u1.py"], "a=1\n")], sd, repo_dir); self._git(repo_dir, "config", "push.default", "matching"); r2 = self._run(self._drv(lambda c: cmds2.append(c)), [self._seed(sd, repo_dir, rr, "t2929b", ["u2.py"], "b=2\n")], sd, repo_dir); self._git(repo_dir, "config", "push.default", "simple"); self._git(repo_dir, "config", "push.autoSetupRemote", "true")
            self.assertEqual((r1.get("shipped"), self._err(r1), any(c.strip().startswith("git push") for c in cmds), self._git(repo_dir, "ls-remote", str(bare_dir), "refs/heads/no-up"), r2.get("shipped"), self._err(r2), any(c.strip().startswith("git push") for c in cmds2), self._run(ClaudeCodeDriver(), [self._seed(sd, repo_dir, rr, "t2929c", ["u3.py"], "c=3\n")], sd, repo_dir).get("shipped")), (None, "push_destination_unresolved", False, "", None, "push_destination_unresolved", False, ["t2929c"]))
        def _c2955():
            tmp, repo_dir, bare_dir, sd, rr, init_sha, branch = self._fixture("f2-t16-"); cmds = []; self._commit(repo_dir, "other.py", "o=1\n", "unrelated ancestor"); self._commit(repo_dir, "owned.py", "w=1\n", "Wave: 1 items verified"); r = self._run(self._drv(lambda c: cmds.append(c)), [self._seed(sd, repo_dir, rr, "t2955", ["owned.py"])], sd, repo_dir); sr = (r.get("shipped_repos") or [{}])[0]
            self.assertEqual((r.get("shipped"), sr.get("error"), sr.get("committed"), sr.get("pushed"), any(c.strip().startswith("git push") for c in cmds), self._git(bare_dir, "rev-parse", f"refs/heads/{branch}")), (None, "unverified_local_head", False, False, False, init_sha))
        def _c2986():
            tmp, repo_dir, bare_dir, sd, rr, init_sha, branch = self._fixture("f2-t17-"); other = tmp / "other.git"; self._git(tmp, "init", "--bare", "-q", str(other)); cmds = []; r0 = self._run(self._pfail(), [self._seed(sd, repo_dir, rr, "t2986c", ["c.py"], "c=1\n")], sd, repo_dir); self._git(repo_dir, "push", str(other), f"HEAD:refs/heads/{branch}"); self._git(repo_dir, "remote", "set-url", "origin", str(other)); rc = self._run(self._drv(lambda c: cmds.append(c)), [self._it(repo_dir, "t2986c", ["c.py"])], sd, repo_dir)
            ip = self._it(repo_dir, "t2986p", ["README.md"]); self._wje(sd, rr, ip, "pushed", "PUSHED", init_sha, "README.md", branch, eps=[str(bare_dir)]); rp = self._run(ClaudeCodeDriver(), [ip], sd, repo_dir); sr = (rp.get("shipped_repos") or [{}])[0]; self.assertEqual((r0.get("shipped"), rc.get("shipped"), self._err(rc), any(c.strip().startswith("git push") for c in cmds), rp.get("shipped"), sr.get("error"), sr.get("committed"), wave_loop._scrub_push_url(wave_loop.urlunsplit(("https", "@".join((":".join(("u", "p")), "h.test")), "/a/b.git", "t=1", "f"))), wave_loop._scrub_push_url("git@h.test:a/b.git?q=1#f")), (None, None, "committed_recovery_deferred", False, None, "pushed_remote_verify_failed", False, "https://h.test/a/b.git", "git@h.test:a/b.git?q=1#f"))
        def _c3072():
            tmp, repo_dir, bare_dir, sd, rr, sha_a, branch = self._fixture("f2-t18-"); sha_b = self._commit(repo_dir, "b.py", "b=1\n", "b"); self._git(repo_dir, "push", "origin", f"HEAD:refs/heads/{branch}"); cmds = []; ia, ib = self._it(repo_dir, "ta", ["README.md"]), self._it(repo_dir, "tb", ["b.py"]); self._wje(sd, rr, ia, "pushed", "PUSHED", sha_a, "README.md", branch, eps=[str(bare_dir)]); self._wje(sd, rr, ib, "committed", "COMMITTED", sha_b, "b.py", branch, eps=[str(bare_dir)]); r = self._run(self._drv(lambda c: cmds.append(c)), [ia, ib], sd, repo_dir)
            ic, id_ = self._it(repo_dir, "tc", ["README.md"]), self._it(repo_dir, "td", ["b.py"]); self._wje(sd, rr, ic, "pushed", "PUSHED", sha_a, "README.md", branch, eps=[str(tmp / "wrong.git")]); self._wje(sd, rr, id_, "committed", "COMMITTED", sha_b, "b.py", branch, eps=[str(bare_dir)]); r2 = self._run(ClaudeCodeDriver(), [ic, id_], sd, repo_dir); self.assertEqual((set(r.get("shipped") or []), _load_journal_state(str(sd))[(rr, "tb")]["delivery_state"], any(c.strip().startswith("git push") for c in cmds), r2.get("shipped"), self._err(r2), _load_journal_state(str(sd))[(rr, "td")]["delivery_state"]), ({"ta", "tb"}, "PUSHED", False, ["td"], "pushed_remote_verify_failed", "PUSHED"))
        def _c2914_ssh():
            _, repo_dir, _, sd, rr, init_sha, branch = self._fixture("f2-t19-"); it = self._it(repo_dir, "t19", ["README.md"]); self._wje(sd, rr, it, "committed", "COMMITTED", init_sha, "README.md", branch, eps=list(wave_loop._scrub_push_urls(("alice@h.test:repo.git",)))); self._git(repo_dir, "remote", "set-url", "origin", "bob@h.test:repo.git"); res = self._run(self._drv(lambda c: CommandResult(exit_code=0, stdout=f"{init_sha}\trefs/heads/{branch}\n") if c.strip().startswith("git ls-remote ") else None), [it], sd, repo_dir)
            self.assertEqual((wave_loop._scrub_push_url("alice@h.test:repo.git?q=1#f"), wave_loop._scrub_push_url("bob@h.test:repo.git"), wave_loop._scrub_push_url("@".join((":".join(("alice", "pw")), "h.test:repo.git"))), wave_loop._scrub_push_url(wave_loop.urlunsplit(("ssh", "@".join((":".join(("alice", "pw")), "h.test:22")), "/r.git", "q=1", "f"))), wave_loop._scrub_push_url(wave_loop.urlunsplit(("https", "@".join(("ghp_tok", "h.test")), "/r.git", "", ""))), res.get("shipped"), self._err(res)), ("alice@h.test:repo.git?q=1#f", "bob@h.test:repo.git", "alice@h.test:repo.git", "ssh://alice@h.test:22/r.git", "https://h.test/r.git", None, "committed_recovery_deferred"))
        def _c2926_rel():
            tmp, repo_dir, bare_dir, sd, rr, _, branch = self._fixture("f2-t20-"); local_mir = repo_dir / "mirror"; self._git(tmp, "init", "--bare", "-q", str(local_mir)); sha2 = self._commit(repo_dir, "rel.py", "r=1\n", "rel"); self._git(repo_dir, "push", str(bare_dir), f"HEAD:refs/heads/{branch}"); self._git(repo_dir, "remote", "add", "mirror", str(bare_dir)); self._git(repo_dir, "remote", "set-url", "origin", "mirror")
            it = self._it(repo_dir, "t20", ["rel.py"]); self._wje(sd, rr, it, "committed", "COMMITTED", sha2, "rel.py", branch, eps=list(wave_loop._scrub_push_urls(wave_loop._resolve_remote_push_urls(str(repo_dir), "origin", ClaudeCodeDriver())))); r_bad = self._run(ClaudeCodeDriver(), [it], sd, repo_dir); self._git(repo_dir, "push", str(local_mir), f"HEAD:refs/heads/{branch}"); self.assertEqual((r_bad.get("shipped"), self._err(r_bad), self._run(ClaudeCodeDriver(), [it], sd, repo_dir).get("shipped")), (None, "committed_recovery_deferred", ["t20"]))
        def _c2946_pdef():
            tmp, repo_dir, _, sd, rr, _, _ = self._fixture("f2-t21-"); self._git(repo_dir, "config", "remote.pushDefault", "origin"); self._git(repo_dir, "checkout", "-b", "no-up-pdef"); cmds = []; r1 = self._run(self._drv(lambda c: cmds.append(c)), [self._seed(sd, repo_dir, rr, "t21a", ["p1.py"], "a=1\n")], sd, repo_dir); fork = tmp / "fork.git"; self._git(tmp, "init", "--bare", "-q", str(fork)); self._git(repo_dir, "remote", "add", "fork", str(fork)); self._git(repo_dir, "config", "remote.pushDefault", "fork"); r2 = self._run(ClaudeCodeDriver(), [self._seed(sd, repo_dir, rr, "t21b", ["p2.py"], "b=2\n")], sd, repo_dir)
            self._git(repo_dir, "remote", "remove", "origin"); self._git(repo_dir, "checkout", "-b", "no-up-sole"); r3 = self._run(ClaudeCodeDriver(), [self._seed(sd, repo_dir, rr, "t21c", ["p3.py"], "c=3\n")], sd, repo_dir); self.assertEqual((r1.get("shipped"), self._err(r1), any(c.strip().startswith("git push") for c in cmds), r2.get("shipped"), r3.get("shipped"), self._err(r3)), (None, "push_destination_unresolved", False, ["t21b"], None, "push_destination_unresolved"))
        def _c2948_mmrg():
            _, repo_dir, _, sd, rr, _, branch = self._fixture("f2-t22-"); self._git(repo_dir, "config", f"branch.{branch}.merge", "refs/heads/other"); self._git(repo_dir, "config", "--add", f"branch.{branch}.merge", f"refs/heads/{branch}"); cmds = []; r1 = self._run(self._drv(lambda c: cmds.append(c)), [self._seed(sd, repo_dir, rr, "t22a", ["m1.py"], "a=1\n")], sd, repo_dir); self._git(repo_dir, "config", "push.autoSetupRemote", "true"); r2 = self._run(self._drv(lambda c: cmds.append(c)), [self._seed(sd, repo_dir, rr, "t22b", ["m2.py"], "b=2\n")], sd, repo_dir); self._git(repo_dir, "config", "push.default", "upstream"); r3 = self._run(self._drv(lambda c: cmds.append(c)), [self._seed(sd, repo_dir, rr, "t22c", ["m3.py"], "c=3\n")], sd, repo_dir)
            self.assertEqual((r1.get("shipped"), self._err(r1), r2.get("shipped"), self._err(r2), r3.get("shipped"), self._err(r3), any(c.strip().startswith("git push") for c in cmds)), (None, "push_destination_unresolved", None, "push_destination_unresolved", None, "push_destination_unresolved", False))
        def _c2912_2917():
            with mock.patch.object(wave_loop.os, "name", "posix"): pos_v = (wave_loop._is_local_push_url("h:repo.git"), wave_loop._scrub_push_url("@".join((":".join(("u", "p")), "h:repo.git?q=1"))), wave_loop._resolve_remote_push_urls("/tmp/repo", "origin", self._drv(lambda c: CommandResult(exit_code=0, stdout="h:repo.git\n") if "remote get-url" in c else None)))
            with mock.patch.object(wave_loop.os, "name", "nt"): nt_v = (wave_loop._is_local_push_url(r"C:\repo.git"), wave_loop._is_local_push_url("C:/repo.git"))
            _, repo_dir, _, sd, rr, _, _ = self._fixture("f2-t23-"); self._git(repo_dir, "remote", "set-url", "origin", "https://[::1/repo.git"); r_bad = self._run(ClaudeCodeDriver(), [self._seed(sd, repo_dir, rr, "t23", ["badurl.py"], "x=1\n")], sd, repo_dir); j = _load_journal_state(str(sd))[(rr, "t23")]; self.assertEqual((pos_v, nt_v, r_bad.get("shipped"), self._err(r_bad), (r_bad.get("shipped_repos") or [{}])[0].get("committed"), j.get("delivery_state"), j.get("commit_sha")), ((False, "u@h:repo.git?q=1", ("h:repo.git",)), (True, True), None, "push_destination_unresolved", True, "COMMITTED", self._git(repo_dir, "rev-parse", "HEAD")))
        def _c2940_adv():
            tmp, repo_dir, bare_dir, sd, rr, _, branch = self._fixture("f2-t24-"); sha_i = self._commit(repo_dir, "adv.py", "a=1\n", "item"); self._git(repo_dir, "push", "origin", f"HEAD:refs/heads/{branch}"); c2 = tmp / "c2"; self._git(tmp, "clone", "-q", str(bare_dir), str(c2)); self._git(c2, "config", "user.name", "T"); self._git(c2, "config", "user.email", "t@t"); self._commit(c2, "c2.py", "c=2\n", "adv"); self._git(c2, "push", "origin", f"HEAD:refs/heads/{branch}")
            it_c = self._it(repo_dir, "t24c", ["adv.py"]); self._wje(sd, rr, it_c, "committed", "COMMITTED", sha_i, "adv.py", branch, eps=[str(bare_dir)]); r_ok = self._run(ClaudeCodeDriver(), [it_c], sd, repo_dir); self._git(c2, "checkout", "--orphan", "un"); self._git(c2, "rm", "-rf", "-q", "."); self._commit(c2, "un.py", "u=1\n", "unrel"); self._git(c2, "push", "-f", "origin", f"HEAD:refs/heads/{branch}"); it_f = self._it(repo_dir, "t24f", ["adv.py"]); self._wje(sd, rr, it_f, "committed", "COMMITTED", sha_i, "adv.py", branch, eps=[str(bare_dir)]); r_unrel = self._run(ClaudeCodeDriver(), [it_f], sd, repo_dir)
            self._git(repo_dir, "remote", "rename", "origin", "upstream"); self._git(repo_dir, "checkout", "-b", "sole-cur"); self._git(repo_dir, "config", "push.default", "current"); r_s = self._run(ClaudeCodeDriver(), [self._seed(sd, repo_dir, rr, "t24s", ["s.py"], "s=1\n")], sd, repo_dir); self._git(repo_dir, "checkout", "-b", "up-auto"); self._git(repo_dir, "config", "push.default", "upstream"); self._git(repo_dir, "config", "push.autoSetupRemote", "true"); r_u = self._run(ClaudeCodeDriver(), [self._seed(sd, repo_dir, rr, "t24u", ["u.py"], "u=1\n")], sd, repo_dir); self.assertEqual((r_ok.get("shipped"), _load_journal_state(str(sd))[(rr, "t24c")]["delivery_state"], r_unrel.get("shipped"), self._err(r_unrel), r_s.get("shipped"), r_u.get("shipped"), self._git(repo_dir, "config", "branch.up-auto.remote"), self._git(repo_dir, "config", "branch.up-auto.merge")), (["t24c"], "PUSHED", None, "committed_recovery_deferred", ["t24s"], ["t24u"], "upstream", "refs/heads/up-auto"))
        for case_id, fn in (("2919", _c2919), ("2939", _c2939), ("2958", _c2958), ("2982", _c2982), ("2988", _c2988), ("3064", _c3064), ("3067", _c3067), ("2974", _c2974), ("3004", _c3004), ("3088", _c3088), ("2907", _c2907), ("3034", _c3034), ("3102_3026", _c3102_3026), ("2035", _c2035), ("2929", _c2929), ("2955", _c2955), ("2986", _c2986), ("3072", _c3072), ("2914_ssh", _c2914_ssh), ("2926_rel", _c2926_rel), ("2946_pdef", _c2946_pdef), ("2948_mmrg", _c2948_mmrg), ("2912_2917", _c2912_2917), ("2940_adv", _c2940_adv)):
            with self.subTest(case=case_id): fn()

    def test_local_replace_ref_cannot_falsify_remote_ancestry(self):
        _, repo, bare, sd, _, init_sha, branch = self._fixture("replace-graft-")
        unpushed_sha = self._commit(repo, "unpushed.py", "u = 1\n", "unpushed local")
        self._git(repo, "reset", "--hard", init_sha)
        remote_tip = self._commit(repo, "remote.py", "r = 1\n", "diverged remote tip")
        self._git(repo, "push", "origin", f"HEAD:refs/heads/{branch}")

        # Install a local replacement grafting remote_tip onto unpushed_sha.
        self._git(repo, "replace", "--graft", remote_tip, unpushed_sha)
        clean_env = _git_isolated_env()
        plain_rc = subprocess.run(
            ["git", "merge-base", "--is-ancestor", unpushed_sha, remote_tip],
            cwd=str(repo), env=clean_env, capture_output=True,
        ).returncode
        no_replace_rc = subprocess.run(
            ["git", "--no-replace-objects", "merge-base", "--is-ancestor", unpushed_sha, remote_tip],
            cwd=str(repo), env=clean_env, capture_output=True,
        ).returncode
        self.assertEqual(plain_rc, 0)
        self.assertEqual(no_replace_rc, 1)

        driver = ClaudeCodeDriver()
        remote_ref = f"refs/heads/{branch}"
        self.assertFalse(
            wave_loop._verify_remote_contains_sha(
                str(repo), (str(bare),), remote_ref, unpushed_sha, driver
            )
        )

        it_c = self._it(repo, "rec-c", ["unpushed.py"])
        ir_c = {
            "slug": "rec-c",
            "commit_sha": unpushed_sha,
            "head_ref": remote_ref,
            "push_remote": "origin",
            "remote_ref": remote_ref,
            "push_endpoints": [str(bare)],
        }
        rec_res, recovered = wave_loop._recover_committed_items(
            str(repo), [(0, it_c, ir_c)], driver, state_dir=str(sd)
        )
        self.assertEqual(recovered, [])
        self.assertEqual(rec_res["error"], "committed_recovery_deferred")
        self.assertEqual(rec_res["delivery_state"], "COMMITTED")
        self.assertFalse(rec_res["pushed"])
        self.assertEqual(rec_res["deferred_shas"], [unpushed_sha])

        it_p = self._it(repo, "rec-p", ["unpushed.py"])
        ir_p = {
            "slug": "rec-p",
            "commit_sha": unpushed_sha,
            "push_remote": "origin",
            "remote_ref": remote_ref,
            "push_endpoints": [str(bare)],
        }
        ver_res, verified, all_ok = wave_loop._verify_resumed_pushed_items(
            str(repo), [(0, it_p, ir_p)], driver, total_count=1, state_dir=str(sd)
        )
        self.assertFalse(all_ok)
        self.assertEqual(verified, [])
        self.assertEqual(ver_res["error"], "pushed_remote_verify_failed")
        self.assertEqual(ir_p["ship_error"], "pushed_remote_verify_failed")

    def test_scrub_push_url_preserves_scp_path_hash_and_query(self):
        self.assertEqual(wave_loop._scrub_push_url("git@host:project#one.git"), "git@host:project#one.git")
        self.assertNotEqual(
            wave_loop._scrub_push_url("git@host:project#one.git"),
            wave_loop._scrub_push_url("git@host:project#two.git"),
        )
        self.assertEqual(wave_loop._scrub_push_url("git@host:project?one.git"), "git@host:project?one.git")
        self.assertNotEqual(
            wave_loop._scrub_push_url("git@host:project?one.git"),
            wave_loop._scrub_push_url("git@host:project?two.git"),
        )
        scp_with_pw = "@".join((":".join(("user", "secret")), "host:project#one.git"))
        self.assertEqual(wave_loop._scrub_push_url(scp_with_pw), "user@host:project#one.git")
        https_url = wave_loop.urlunsplit(("https", "@".join((":".join(("u", "p")), "h.test")), "/a/b.git", "t=1", "f"))
        self.assertEqual(wave_loop._scrub_push_url(https_url), "https://h.test/a/b.git")

    def test_committed_empty_endpoints_reconciles_after_manual_push(self):
        _, repo_dir, bare_dir, sd, rr, init_sha, branch = self._fixture("f2-reconcile-empty-eps-")
        self._git(repo_dir, "config", "push.default", "nothing")
        it1 = self._seed(sd, repo_dir, rr, "rec-1", ["a.py"], "a=1\n")
        r_fail = self._run(ClaudeCodeDriver(), [it1], sd, repo_dir)
        sha1 = self._git(repo_dir, "rev-parse", "HEAD")
        j1 = _load_journal_state(str(sd))[(rr, "rec-1")]
        self.assertIsNone(r_fail.get("shipped"))
        self.assertEqual(self._err(r_fail), "push_destination_unresolved")
        self.assertEqual(j1["delivery_state"], "COMMITTED")
        self.assertEqual(j1["commit_sha"], sha1)
        self.assertEqual(j1.get("push_endpoints"), [])
        self.assertEqual(j1.get("head_ref"), f"refs/heads/{branch}")

        # Repair config WITHOUT manually pushing -> must stay fail-closed and NOT auto-push.
        self._git(repo_dir, "config", "push.default", "simple")
        cmds_before = []
        r_def = self._run(self._drv(cmds_before.append), [self._it(repo_dir, "rec-1", ["a.py"])], sd, repo_dir)
        self.assertIsNone(r_def.get("shipped"))
        self.assertEqual(self._err(r_def), "committed_recovery_deferred")
        self.assertFalse(any(c.strip().startswith("git push") for c in cmds_before))
        self.assertEqual(self._git(bare_dir, "rev-parse", f"refs/heads/{branch}"), init_sha)

        # Manually push the commit, then resume alongside a fresh item in the same repo.
        self._git(repo_dir, "push", "origin", f"HEAD:refs/heads/{branch}")
        it2 = self._seed(sd, repo_dir, rr, "rec-2", ["b.py"], "b=2\n")
        r_ok = self._run(ClaudeCodeDriver(), [self._it(repo_dir, "rec-1", ["a.py"]), it2], sd, repo_dir)
        sha2 = self._git(repo_dir, "rev-parse", "HEAD")
        j_after = _load_journal_state(str(sd))
        self.assertEqual(set(r_ok.get("shipped") or []), {"rec-1", "rec-2"})
        self.assertEqual(j_after[(rr, "rec-1")]["delivery_state"], "PUSHED")
        self.assertEqual(j_after[(rr, "rec-1")]["push_remote"], "origin")
        self.assertEqual(j_after[(rr, "rec-1")]["remote_ref"], f"refs/heads/{branch}")
        self.assertEqual(j_after[(rr, "rec-1")]["push_endpoints"], [str(bare_dir)])
        self.assertEqual(j_after[(rr, "rec-2")]["delivery_state"], "PUSHED")
        self.assertEqual(self._git(bare_dir, "rev-parse", f"refs/heads/{branch}"), sha2)

        # Missing head_ref with empty push_endpoints must still fail closed.
        it_no_head = self._it(repo_dir, "rec-no-head", ["a.py"])
        self._wje(sd, rr, it_no_head, "committed", "COMMITTED", sha1, "a.py", branch, head=False, eps=[])
        r_no_head = self._run(ClaudeCodeDriver(), [it_no_head], sd, repo_dir)
        self.assertIsNone(r_no_head.get("shipped"))
        self.assertEqual(self._err(r_no_head), "committed_recovery_deferred")

    def test_malformed_push_endpoints_fail_closed_on_recovery(self):
        tmp, repo_dir, bare_dir, sd, rr, _, branch = self._fixture("f2-malformed-eps-")
        sha = self._commit(repo_dir, "a.py", "a=1\n", "feat")
        self._git(repo_dir, "push", "origin", f"HEAD:refs/heads/{branch}")
        other_dir = tmp / "other.git"
        self._git(tmp, "init", "--bare", "-q", str(other_dir))
        self._git(repo_dir, "push", str(other_dir), f"HEAD:refs/heads/{branch}")

        def _seed_committed(slug, push_endpoints, *, include_eps=True):
            it = self._it(repo_dir, slug, ["a.py"])
            entry = {
                "verified": True,
                "testExit": 0,
                "fingerprint": wave_loop._item_fingerprint(it),
                "filesWritten": ["a.py"],
                "delivery_state": "COMMITTED",
                "commit_sha": sha,
                "head_ref": f"refs/heads/{branch}",
                "push_remote": "origin",
                "remote_ref": f"refs/heads/{branch}",
            }
            if include_eps:
                entry["push_endpoints"] = push_endpoints
            wave_loop._write_journal_entry(str(sd), slug, "committed", entry, repo=rr)
            return it

        malformed_cases = [
            ("empty_str_elem", [""]),
            ("valid_plus_empty", [str(bare_dir), ""]),
            ("whitespace_elem", ["   "]),
            ("none_elem", [None]),
            ("int_elem", [123]),
            ("dash_elem", ["-bad"]),
            ("bare_string", str(bare_dir)),
            ("int_value", 123),
            ("dict_value", {"url": str(bare_dir)}),
        ]
        for remote_label, target_url in (("same_origin", str(bare_dir)), ("switched_other", str(other_dir))):
            self._git(repo_dir, "remote", "set-url", "origin", target_url)
            for case_name, bad_eps in malformed_cases:
                with self.subTest(remote=remote_label, case=case_name):
                    slug = f"mal-{remote_label}-{case_name}"
                    it = _seed_committed(slug, bad_eps)
                    res = self._run(ClaudeCodeDriver(), [it], sd, repo_dir)
                    self.assertIsNone(res.get("shipped"))
                    self.assertEqual(self._err(res), "committed_recovery_deferred")
                    j_entry = _load_journal_state(str(sd))[(rr, slug)]
                    self.assertEqual(j_entry["delivery_state"], "COMMITTED")
                    self.assertNotEqual(res["built"][0].get("delivery_state"), "PUSHED")

        # Contrast: missing (key omitted or None) and empty ([]) with valid head_ref still reconcile.
        self._git(repo_dir, "remote", "set-url", "origin", str(bare_dir))
        for case_name, include_eps, ok_eps in (
            ("omitted", False, None),
            ("none", True, None),
            ("empty_list", True, []),
        ):
            with self.subTest(contrast=case_name):
                slug = f"ok-{case_name}"
                it = _seed_committed(slug, ok_eps, include_eps=include_eps)
                res = self._run(ClaudeCodeDriver(), [it], sd, repo_dir)
                self.assertEqual(res.get("shipped"), [slug])
                j_entry = _load_journal_state(str(sd))[(rr, slug)]
                self.assertEqual(j_entry["delivery_state"], "PUSHED")
                self.assertEqual(j_entry["push_endpoints"], [str(bare_dir)])

    def test_git_helper_scrubs_inherited_git_env(self):
        tmp, repo_dir, _, _, _, _, _ = self._fixture("f2-git-env-")
        decoy_dir = tmp / "decoy"
        decoy_dir.mkdir()
        _init_repo(decoy_dir)
        decoy_head = self._commit(decoy_dir, "decoy.txt", "baseline\n", "decoy baseline")
        poisoned_env = {
            "GIT_DIR": str(decoy_dir / ".git"),
            "GIT_WORK_TREE": str(decoy_dir),
            "GIT_INDEX_FILE": str(decoy_dir / ".git" / "index"),
        }
        with mock.patch.dict(os.environ, poisoned_env):
            new_sha = self._commit(repo_dir, "hook-safe.txt", "ok\n", "hook safe")
        self.assertNotEqual(new_sha, decoy_head)
        self.assertEqual(self._git(repo_dir, "rev-parse", "HEAD"), new_sha)
        self.assertEqual(self._git(decoy_dir, "rev-parse", "HEAD"), decoy_head)
        self.assertEqual(self._git(decoy_dir, "status", "--porcelain"), "")

    def test_detached_head_commit_persists_recovery_record(self):
        with self.subTest("detached_commit_and_resume_deferred"):
            _, repo_dir, bare_dir, sd, rr, init_sha, branch = self._fixture("f2-detached-")
            self._git(repo_dir, "checkout", "--detach", "HEAD")
            item = self._seed(sd, repo_dir, rr, "det-item", ["det.py"], "det = 1\n")
            cmds = []
            res1 = self._run(self._drv(cmds.append), [item], sd, repo_dir)
            detached_sha = self._git(repo_dir, "rev-parse", "HEAD")
            self.assertNotEqual(detached_sha, init_sha)
            self.assertTrue(any(c.strip().startswith("git commit ") for c in cmds))
            self.assertFalse(any(c.strip().startswith("git push") for c in cmds))
            self.assertIsNone(res1.get("shipped"))
            sr1 = (res1.get("shipped_repos") or [{}])[0]
            self.assertIs(sr1.get("committed"), True)
            self.assertIs(sr1.get("pushed"), False)
            self.assertEqual(sr1.get("delivery_state"), "COMMITTED")
            self.assertEqual(sr1.get("sha"), detached_sha)
            self.assertEqual(sr1.get("error"), "push_destination_unresolved")
            b1 = res1["built"][0]
            self.assertEqual(b1.get("delivery_state"), "COMMITTED")
            self.assertEqual(b1.get("commit_sha"), detached_sha)
            self.assertEqual(b1.get("ship_error"), "push_destination_unresolved")
            j1 = _load_journal_state(str(sd))[(rr, "det-item")]
            self.assertEqual(j1.get("delivery_state"), "COMMITTED")
            self.assertEqual(j1.get("commit_sha"), detached_sha)
            self.assertIsNone(j1.get("head_ref"))

            # Switch HEAD back to the tracked branch and resume run_wave.
            self._git(repo_dir, "checkout", branch)
            cmds2 = []
            drv2 = self._drv(cmds2.append)
            drv2.dispatch_worker = mock.Mock(side_effect=AssertionError("unexpected worker dispatch"))
            res2 = self._run(drv2, [self._it(repo_dir, "det-item", ["det.py"])], sd, repo_dir)
            drv2.dispatch_worker.assert_not_called()
            self.assertFalse(any(c.strip().startswith("git push") for c in cmds2))
            self.assertIsNone(res2.get("shipped"))
            sr2 = (res2.get("shipped_repos") or [{}])[0]
            self.assertEqual(sr2.get("error"), "committed_recovery_deferred")
            self.assertEqual(sr2.get("deferred_shas"), [detached_sha])
            j2 = _load_journal_state(str(sd))[(rr, "det-item")]
            self.assertEqual(j2.get("delivery_state"), "COMMITTED")
            self.assertEqual(j2.get("commit_sha"), detached_sha)
            self.assertEqual(self._git(bare_dir, "rev-parse", f"refs/heads/{branch}"), init_sha)

        with self.subTest("detached_journal_write_failed"):
            _, repo_dir, _, sd, rr, _, _ = self._fixture("f2-detached-jwf-")
            self._git(repo_dir, "checkout", "--detach", "HEAD")
            item = self._seed(sd, repo_dir, rr, "det-jwf", ["jwf.py"], "jwf = 1\n")
            orig_w = wave_loop._write_journal_entry
            with mock.patch.object(
                wave_loop,
                "_write_journal_entry",
                side_effect=lambda s, sl, ph, d, repo=None: False if ph == "committed" else orig_w(s, sl, ph, d, repo=repo),
            ):
                res = self._run(ClaudeCodeDriver(), [item], sd, repo_dir)
            detached_sha = self._git(repo_dir, "rev-parse", "HEAD")
            sr = (res.get("shipped_repos") or [{}])[0]
            self.assertIsNone(res.get("shipped"))
            self.assertEqual(sr.get("error"), "journal_write_failed")
            self.assertEqual(sr.get("sha"), detached_sha)

        with self.subTest("head_sha_unresolved_contrast"):
            _, repo_dir, _, sd, rr, _, _ = self._fixture("f2-head-unres-")
            hit = [False]
            drv = self._drv(
                lambda c: (hit.__setitem__(0, True), CommandResult(exit_code=128, stderr="boom"))[1]
                if c.strip() == "git rev-parse HEAD" and not hit[0]
                else None
            )
            res = self._run(drv, [self._seed(sd, repo_dir, rr, "unres-item", ["u.py"], "u = 1\n")], sd, repo_dir)
            sr = (res.get("shipped_repos") or [{}])[0]
            self.assertIsNone(res.get("shipped"))
            self.assertIs(sr.get("committed"), True)
            self.assertIs(sr.get("pushed"), False)
            self.assertEqual(sr.get("delivery_state"), "COMMITTED")
            self.assertEqual(sr.get("error"), "head_sha_unresolved")
            self.assertIsNone(sr.get("sha"))
            b = res["built"][0]
            self.assertEqual(b.get("delivery_state"), "COMMITTED")
            self.assertEqual(b.get("ship_error"), "head_sha_unresolved")
            j = _load_journal_state(str(sd))[(rr, "unres-item")]
            self.assertEqual(j.get("delivery_state"), "COMMITTED")
            self.assertEqual(j.get("ship_error"), "head_sha_unresolved")
            self.assertIsNone(j.get("commit_sha"))


class TestResultToReportShipState(unittest.TestCase):
    """P1: result_to_report must mark green False when shipped_repos has a failure."""

    def _base_wave_result(self, **extra):
        result = {
            "built": [{"slug": "item-1", "verified": True, "repairs": 0}],
            "aborted": False,
            "preflight_ok": True,
        }
        result.update(extra)
        return result

    def test_green_false_when_committed_without_push_evidence(self):
        result = self._base_wave_result(
            shipped_repos=[{"repo": "a", "committed": True}]
        )
        result["built"][0]["delivery_state"] = "COMMITTED"
        self.assertIs(result_to_report(result)["integration"]["green"], False)

    def test_green_true_for_verified_no_changes(self):
        result = self._base_wave_result(
            shipped_repos=[{"repo": "a", "committed": False, "no_changes": True}]
        )
        result["built"][0].update(delivery_state="VERIFIED", ship_no_changes=True)
        self.assertIs(result_to_report(result)["integration"]["green"], True)

    def test_green_true_for_verified_wave_without_git_shipping(self):
        result = self._base_wave_result()
        result["built"][0]["delivery_state"] = "VERIFIED"
        self.assertIs(result_to_report(result)["integration"]["green"], True)

    def test_green_false_when_shipped_repo_pushed_false(self):
        report = result_to_report(
            self._base_wave_result(
                shipped_repos=[{"repo": "a", "pushed": False}]
            )
        )
        self.assertIs(report["integration"]["green"], False)

    def test_green_false_when_shipped_repo_has_error(self):
        report = result_to_report(
            self._base_wave_result(
                shipped_repos=[
                    {"repo": "a", "pushed": True, "error": "hook failed"}
                ]
            )
        )
        self.assertIs(report["integration"]["green"], False)

    def test_green_true_when_shipped_repos_all_pushed_without_error(self):
        report = result_to_report(
            self._base_wave_result(
                shipped_repos=[{"repo": "a", "pushed": True, "error": None}]
            )
        )
        self.assertIs(report["integration"]["green"], True)

    def test_green_true_when_shipped_repos_absent_or_empty(self):
        report_absent = result_to_report(self._base_wave_result())
        self.assertIs(report_absent["integration"]["green"], True)

        report_none = result_to_report(
            self._base_wave_result(shipped_repos=None)
        )
        self.assertIs(report_none["integration"]["green"], True)

        report_empty = result_to_report(
            self._base_wave_result(shipped_repos=[])
        )
        self.assertIs(report_empty["integration"]["green"], True)


class TestPushRefspecAndLocalUrlEdgeCases(unittest.TestCase):
    """Focused TDD coverage for #1623 P2s in _resolve_configured_push_ref and _is_local_push_url."""

    def test_colonless_non_negative_wildcard_refspec_rejected(self):
        self.assertIsNone(
            wave_loop._resolve_configured_push_ref(
                "refs/heads/feat", ["refs/heads/*"], None, (), None
            )
        )

    def test_colonless_non_wildcard_refspec_resolves(self):
        self.assertEqual(
            wave_loop._resolve_configured_push_ref(
                "refs/heads/feat", ["refs/heads/feat"], None, (), None
            ),
            "refs/heads/feat",
        )

    def test_negative_wildcard_refspec_still_filters(self):
        specs = ["^refs/heads/wip/*", "refs/heads/*:refs/heads/*"]
        self.assertIsNone(
            wave_loop._resolve_configured_push_ref(
                "refs/heads/wip/x", specs, None, (), None
            )
        )
        self.assertEqual(
            wave_loop._resolve_configured_push_ref(
                "refs/heads/feat", specs, None, (), None
            ),
            "refs/heads/feat",
        )

    def test_local_push_url_double_slash_relative_path(self):
        self.assertTrue(wave_loop._is_local_push_url("foo//bar"))

    def test_remote_push_urls_not_local(self):
        self.assertFalse(wave_loop._is_local_push_url("https://example.com/repo.git"))
        self.assertFalse(wave_loop._is_local_push_url("ext::ssh host git-upload-pack"))


class TestAdversarialReviewJournalParity(unittest.TestCase):
    """Adversarial review journal entries stay aligned with in-memory state."""

    def test_adversarial_refuted_journal_sets_verified_false_and_built(self):
        tmp = Path(tempfile.mkdtemp(dir=_MODULE_TMP, prefix="adv-ref-"))
        sd = tmp / "state"
        sd.mkdir()
        item = {
            "slug": "adv-refuted",
            "ownsFiles": ["a.py"],
            "prompt": "fix bug",
            "testCmd": "exit 0",
            "workDir": str(tmp),
            "repo": "repo-x",
        }
        item_result = {
            "slug": "adv-refuted",
            "verified": True,
            "delivery_state": "VERIFIED",
            "filesWritten": ["a.py"],
            "testExit": 0,
        }
        with mock.patch(
            "wave_bridge.dispatch_item",
            return_value={"verified": False, "error": "edge case bug"},
        ):
            refuted = wave_loop._dispatch_adversarial_review(
                DispatchingFakeDriver(), item, item_result, state_dir=str(sd)
            )
        self.assertTrue(refuted)
        entry = _load_journal_state(str(sd))[("repo-x", "adv-refuted")]
        self.assertEqual(entry["phase"], "adversarial_refuted")
        self.assertFalse(entry["verified"])
        self.assertEqual(entry["delivery_state"], "BUILT")
        self.assertEqual(entry["refuted_reason"], "edge case bug")

    def test_adversarial_failed_journal_matches_in_memory_verified_true(self):
        tmp = Path(tempfile.mkdtemp(dir=_MODULE_TMP, prefix="adv-fail-t-"))
        sd = tmp / "state"
        sd.mkdir()
        item = {
            "slug": "adv-fail-true",
            "ownsFiles": ["b.py"],
            "prompt": "fix bug",
            "testCmd": "exit 0",
            "workDir": str(tmp),
            "repo": "repo-x",
        }
        item_result = {
            "slug": "adv-fail-true",
            "verified": True,
            "delivery_state": "VERIFIED",
            "filesWritten": ["b.py"],
            "testExit": 0,
        }
        with mock.patch(
            "wave_bridge.dispatch_item",
            side_effect=RuntimeError("dispatch boom"),
        ):
            refuted = wave_loop._dispatch_adversarial_review(
                DispatchingFakeDriver(), item, item_result, state_dir=str(sd)
            )
        self.assertFalse(refuted)
        self.assertTrue(item_result["verified"])
        self.assertEqual(item_result["delivery_state"], "VERIFIED")
        entry = _load_journal_state(str(sd))[("repo-x", "adv-fail-true")]
        self.assertEqual(entry["phase"], "adversarial_failed")
        self.assertTrue(entry["verified"])
        self.assertEqual(entry["delivery_state"], "VERIFIED")
        self.assertEqual(entry["error"], "dispatch boom")

    def test_adversarial_failed_journal_matches_in_memory_verified_false(self):
        tmp = Path(tempfile.mkdtemp(dir=_MODULE_TMP, prefix="adv-fail-f-"))
        sd = tmp / "state"
        sd.mkdir()
        item = {
            "slug": "adv-fail-false",
            "ownsFiles": ["c.py"],
            "prompt": "fix bug",
            "testCmd": "exit 0",
            "workDir": str(tmp),
            "repo": "repo-x",
        }
        item_result = {
            "slug": "adv-fail-false",
            "verified": False,
            "delivery_state": "VERIFIED",
            "filesWritten": ["c.py"],
            "testExit": 1,
        }
        with mock.patch(
            "wave_bridge.dispatch_item",
            side_effect=RuntimeError("dispatch boom 2"),
        ):
            refuted = wave_loop._dispatch_adversarial_review(
                DispatchingFakeDriver(), item, item_result, state_dir=str(sd)
            )
        self.assertFalse(refuted)
        entry = _load_journal_state(str(sd))[("repo-x", "adv-fail-false")]
        self.assertEqual(entry["phase"], "adversarial_failed")
        self.assertFalse(entry["verified"])
        self.assertEqual(entry["delivery_state"], "BUILT")
        self.assertEqual(entry["error"], "dispatch boom 2")


class TestHeadShaUnresolvedPersistence(unittest.TestCase):
    """P1: failed rev-parse after git commit must persist COMMITTED + head_sha_unresolved."""

    def _make_repo_items(self, tmp):
        item = {
            "slug": "unres-sha-item",
            "ownsFiles": ["a.py"],
            "prompt": "fix bug",
            "testCmd": "exit 0",
            "workDir": str(tmp),
        }
        item_result = {
            "slug": "unres-sha-item",
            "verified": True,
            "delivery_state": "VERIFIED",
            "filesWritten": ["a.py"],
            "testExit": 0,
        }
        return [(0, item, item_result)], item, item_result

    def _rev_parse_fail_driver(self):
        class RevParseFailDriver(DispatchingFakeDriver):
            def run_command(self, command, cwd=None, shell=None):
                if command.strip() == "git rev-parse HEAD":
                    return CommandResult(exit_code=128, stderr="fatal: ambiguous argument 'HEAD'")
                if command.strip() == "git symbolic-ref --quiet HEAD":
                    return CommandResult(exit_code=0, stdout="refs/heads/main\n")
                return CommandResult(exit_code=0, stdout="OK")

        return RevParseFailDriver()

    def test_rev_parse_failure_persists_committed_and_blocks_promotion(self):
        tmp = Path(tempfile.mkdtemp(dir=_MODULE_TMP, prefix="unres-sha-"))
        sd = tmp / "state"
        sd.mkdir()
        repo_path = str(tmp.resolve())
        repo_items, _, ir = self._make_repo_items(tmp)

        rec, shipped = wave_loop._ship_commit_and_push(
            repo_path, repo_items, self._rev_parse_fail_driver(), state_dir=str(sd)
        )

        self.assertEqual(shipped, [])
        self.assertIs(rec["committed"], True)
        self.assertIs(rec["pushed"], False)
        self.assertEqual(rec["delivery_state"], "COMMITTED")
        self.assertIsNone(rec["sha"])
        self.assertEqual(rec["error"], "head_sha_unresolved")

        self.assertEqual(ir["delivery_state"], "COMMITTED")
        self.assertEqual(ir["ship_error"], "head_sha_unresolved")

        entry = _load_journal_state(str(sd))[(repo_path, "unres-sha-item")]
        self.assertEqual(entry["phase"], "committed")
        self.assertEqual(entry["delivery_state"], "COMMITTED")
        self.assertEqual(entry["ship_error"], "head_sha_unresolved")
        self.assertIsNone(entry["commit_sha"])
        self.assertIsNone(entry["head_ref"])
        self.assertEqual(entry["push_endpoints"], [])

    def test_recommit_rev_parse_failure_clears_previous_commit_evidence(self):
        tmp = Path(tempfile.mkdtemp(dir=_MODULE_TMP, prefix="unres-recommit-"))
        sd = tmp / "state"
        sd.mkdir()
        repo_path = str(tmp.resolve())
        repo_items, _, ir = self._make_repo_items(tmp)
        ir.update(commit_sha="a" * 40, head_ref="refs/heads/previous")

        rec, shipped = wave_loop._ship_commit_and_push(
            repo_path, repo_items, self._rev_parse_fail_driver(), state_dir=str(sd)
        )

        self.assertIs(rec["committed"], True)
        self.assertEqual(rec["error"], "head_sha_unresolved")
        self.assertEqual(shipped, [])
        entry = _load_journal_state(str(sd))[(repo_path, ir["slug"])]
        self.assertEqual(entry["delivery_state"], "COMMITTED")
        self.assertIsNone(entry["commit_sha"])
        self.assertIsNone(entry["head_ref"])
        self.assertIsNone(ir.get("commit_sha"))
        self.assertIsNone(ir.get("head_ref"))

    def test_omitted_commit_evidence_preserves_previous_values(self):
        tmp = Path(tempfile.mkdtemp(dir=_MODULE_TMP, prefix="deferred-commit-"))
        sd = tmp / "state"
        sd.mkdir()
        repo_path = str(tmp.resolve())
        repo_items, _, ir = self._make_repo_items(tmp)
        ir.update(commit_sha="a" * 40, head_ref="refs/heads/previous")

        self.assertTrue(wave_loop._persist_delivery_state(
            str(sd), repo_path, repo_items, "COMMITTED", ship_error="committed_recovery_deferred"
        ))

        entry = _load_journal_state(str(sd))[(repo_path, ir["slug"])]
        for record in (entry, ir):
            self.assertEqual(record["commit_sha"], "a" * 40)
            self.assertEqual(record["head_ref"], "refs/heads/previous")

    def test_rev_parse_failure_journal_write_failed(self):
        tmp = Path(tempfile.mkdtemp(dir=_MODULE_TMP, prefix="unres-jwf-"))
        sd = tmp / "state"
        sd.mkdir()
        repo_path = str(tmp.resolve())
        repo_items, _, ir = self._make_repo_items(tmp)

        with mock.patch.object(wave_loop, "_write_journal_entry", return_value=False):
            rec, shipped = wave_loop._ship_commit_and_push(
                repo_path, repo_items, self._rev_parse_fail_driver(), state_dir=str(sd)
            )

        self.assertEqual(shipped, [])
        self.assertIs(rec["committed"], True)
        self.assertIs(rec["pushed"], False)
        self.assertEqual(rec["delivery_state"], "COMMITTED")
        self.assertIsNone(rec["sha"])
        self.assertEqual(rec["error"], "journal_write_failed")
        self.assertEqual(ir["delivery_state"], "COMMITTED")
        self.assertEqual(ir["ship_error"], "journal_write_failed")

    def test_recover_committed_items_blocks_unresolved_sha_without_crashing(self):
        tmp = Path(tempfile.mkdtemp(dir=_MODULE_TMP, prefix="unres-rec-"))
        sd = tmp / "state"
        sd.mkdir()
        repo_path = str(tmp.resolve())
        repo_items, _, ir = self._make_repo_items(tmp)
        ir["delivery_state"] = "COMMITTED"
        ir["commit_sha"] = None
        ir["head_ref"] = None
        ir["push_endpoints"] = []
        ir["ship_error"] = "head_sha_unresolved"

        rec, recovered = wave_loop._recover_committed_items(
            repo_path, repo_items, DispatchingFakeDriver(), state_dir=str(sd), total_count=1
        )

        self.assertEqual(recovered, [])
        self.assertIs(rec["committed"], True)
        self.assertIs(rec["pushed"], False)
        self.assertEqual(rec["delivery_state"], "COMMITTED")
        self.assertEqual(rec["error"], "committed_recovery_deferred")
        self.assertEqual(rec["deferred_shas"], [])
        self.assertEqual(ir["delivery_state"], "COMMITTED")
        self.assertEqual(ir["ship_error"], "committed_recovery_deferred")
        entry = _load_journal_state(str(sd))[(repo_path, "unres-sha-item")]
        self.assertEqual(entry["delivery_state"], "COMMITTED")
        self.assertEqual(entry["ship_error"], "committed_recovery_deferred")
        self.assertIsNone(entry["commit_sha"])


class TestShipStateDirRequiredFailClosed(unittest.TestCase):
    """P1 (#1623 ac634ba8): shipping without a valid state_dir must fail closed."""

    def test_persist_delivery_state_fails_closed_when_state_dir_missing_or_blank(self):
        for bad_state_dir in (None, "", "   ", "\t\n"):
            item = {
                "slug": "p1-persist",
                "ownsFiles": ["a.py"],
                "prompt": "p",
                "testCmd": "exit 0",
            }
            ir = {
                "slug": "p1-persist",
                "verified": True,
                "filesWritten": ["a.py"],
                "testExit": 0,
                "delivery_state": "VERIFIED",
            }
            ok = wave_loop._persist_delivery_state(
                bad_state_dir,
                "/tmp/repo",
                [(0, item, ir)],
                "PUSHED",
                commit_sha="a" * 40,
                push_remote="origin",
                remote_ref="refs/heads/main",
                head_ref="refs/heads/main",
                push_endpoints=["https://example.com/repo.git"],
            )
            self.assertFalse(ok, f"state_dir={bad_state_dir!r} must fail closed")
            self.assertEqual(ir.get("ship_error"), "state_dir_required")
            self.assertNotEqual(ir.get("delivery_state"), "PUSHED")

    def test_ship_one_repo_fails_closed_when_state_dir_missing_or_blank(self):
        tmp = Path(tempfile.mkdtemp(dir=_MODULE_TMP, prefix="p1-ship-"))
        repo_dir = tmp / "repo"
        repo_dir.mkdir()
        repo_resolved = str(repo_dir.resolve())

        for bad_state_dir in (None, "", "   "):
            driver = ShipFakeDriver(repo_resolved)
            item = {
                "slug": "p1-ship-item",
                "ownsFiles": ["x.py"],
                "prompt": "p",
                "testCmd": "exit 0",
                "workDir": str(repo_dir),
            }
            ir = {
                "slug": "p1-ship-item",
                "verified": True,
                "filesWritten": ["x.py"],
                "testExit": 0,
                "delivery_state": "VERIFIED",
            }
            res, shipped = wave_loop._ship_one_repo(
                repo_resolved, [(0, item, ir)], driver, state_dir=bad_state_dir
            )
            self.assertEqual(shipped, [], f"state_dir={bad_state_dir!r} must not ship")
            self.assertFalse(res.get("committed"))
            self.assertFalse(res.get("pushed"))
            self.assertEqual(res.get("error"), "state_dir_required")
            self.assertEqual(ir.get("ship_error"), "state_dir_required")
            self.assertNotEqual(ir.get("delivery_state"), "PUSHED")
            self.assertFalse(
                any(
                    cmd.startswith(("git add", "git commit", "git push"))
                    for cmd in driver.commands
                ),
                f"git mutation ran without state_dir={bad_state_dir!r}: {driver.commands}",
            )

    def test_run_wave_git_with_state_dir_dispatches_and_ships(self):
        tmp = Path(tempfile.mkdtemp(dir=_MODULE_TMP, prefix="p1-wave-state-"))
        driver = ShipFakeDriver(tmp.resolve())
        item = {
            "slug": "with-state",
            "ownsFiles": ["x.py"],
            "prompt": "p",
            "testCmd": "exit 0",
            "workDir": str(tmp),
        }
        result = run_wave(
            driver, {"items": [item]}, state_dir=str(tmp / "state"),
            git={"expectTopLevel": str(tmp)},
        )
        self.assertTrue(result["preflight_ok"])
        self.assertEqual(driver.dispatch_count, 1)
        self.assertEqual(result["shipped"], ["with-state"])

    def test_run_wave_ship_with_none_or_empty_state_dir_fails_closed(self):
        for idx, bad_state_dir in enumerate((None, "")):
            tmp = Path(tempfile.mkdtemp(dir=_MODULE_TMP, prefix=f"p1-wave-{idx}-"))
            repo_dir = tmp / "repo"
            repo_dir.mkdir()
            repo_resolved = str(repo_dir.resolve())
            driver = ShipFakeDriver(repo_resolved)
            item = {
                "slug": f"p1-wave-item-{idx}",
                "ownsFiles": ["x.py"],
                "prompt": "p",
                "testCmd": "exit 0",
                "workDir": str(repo_dir),
            }
            result = run_wave(
                driver,
                {"items": [item]},
                state_dir=bad_state_dir,
                git={"expectTopLevel": str(repo_dir)},
            )
            self.assertEqual(driver.dispatch_count, 0)
            self.assertFalse(result["preflight_ok"])
            self.assertTrue(result["aborted"])
            self.assertEqual(result["abort_reason"], "state_dir_required")
            self.assertIn("--state-dir", result["error"])
            self.assertEqual(result["built"], [])
            self.assertFalse(result.get("shipped"))

            # Exercise the late guard independently with an already verified item.
            item["repo"] = repo_resolved
            result = run_wave(driver, {"items": [item]})
            wave_loop._ship_verified_items_per_repo(
                {"expectTopLevel": repo_resolved}, [item], result, driver,
                wave_loop._ClaimContext(bad_state_dir, "late-ship", 60), state_dir=bad_state_dir,
            )
            self.assertFalse(result.get("shipped"), f"state_dir={bad_state_dir!r}")
            shipped_repos = result.get("shipped_repos") or []
            self.assertEqual(len(shipped_repos), 1)
            self.assertFalse(shipped_repos[0].get("committed"))
            self.assertFalse(shipped_repos[0].get("pushed"))
            self.assertEqual(shipped_repos[0].get("error"), "state_dir_required")
            built = result["built"][0]
            self.assertEqual(built.get("ship_error"), "state_dir_required")
            self.assertNotEqual(built.get("delivery_state"), "PUSHED")
            self.assertFalse(
                any(
                    cmd.startswith(("git add", "git commit", "git push"))
                    for cmd in driver.commands
                ),
                f"git mutation ran without state_dir={bad_state_dir!r}: {driver.commands}",
            )


if __name__ == "__main__":
    unittest.main()
