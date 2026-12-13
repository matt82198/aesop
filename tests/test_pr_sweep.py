#!/usr/bin/env python3
"""Unit tests for tools/pr_sweep.py -- the session-independent PR sweep actor.

Hermetic: no network, no real `gh`. `pr_sweep.gh` is a module global patched
with a FakeGh dispatcher per test (same injection pattern as
tests/test_merge_queue.py patches merge_queue.gh). The signal-hub queue is a
real temp file per test so dedupe-by-reading-the-file is exercised for real,
not mocked away.

Coverage mirrors the tool's contract (see tools/pr_sweep.py docstring):
  * arming missing auto-merge
  * BEHIND cap of 2, oldest-first, 20-min throttle
  * stuck-red (>=30 min) emits one pr.red event; a second run does not duplicate
  * DIRTY emits one pr.dirty event
  * draft PRs are skipped entirely
  * --dry-run performs no gh mutation and no queue write
  * gh auth missing -> exit 2
  * review-verdict gate (TestReviewVerdictGate): arm only a head with an
    APPROVED verdict in the ACR ledger, pin --match-head-commit, disarm an
    armed unreviewed head, never arm a `hold`-labelled PR, a failed per-PR
    state read holds that PR only
"""
import importlib.util
import io
import json
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

TOOL_PATH = Path(__file__).resolve().parents[1] / "tools" / "pr_sweep.py"

# pr_sweep fails closed when CONDUCTOR_ROOT is unresolved (this test tree is not the canonical
# "aesop" checkout). Every test run pins its OWN mktemp conductor root, never the live fleet.
_TEST_CONDUCTOR_ROOT = tempfile.mkdtemp(prefix="aesop-prsweep-conductor-")
os.environ["CONDUCTOR_ROOT"] = _TEST_CONDUCTOR_ROOT


def load_module():
    spec = importlib.util.spec_from_file_location("pr_sweep_under_test", TOOL_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def iso(minutes_ago, now=None):
    now = now or datetime.now(timezone.utc)
    return (now - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


def make_pr(number, *, draft=False, auto_merge=True, merge_state="CLEAN",
            updated_min_ago=60, created_min_ago=120, head="a" * 40, now=None,
            base="main", head_ref=None, labels=None):
    return {
        "number": number,
        "title": "pr #%d" % number,
        "state": "OPEN",
        "isDraft": draft,
        "autoMergeRequest": {"enabledAt": iso(5, now)} if auto_merge else None,
        "mergeStateStatus": merge_state,
        "updatedAt": iso(updated_min_ago, now),
        "createdAt": iso(created_min_ago, now),
        "headRefOid": head,
        "headRefName": head_ref or "feature-%d" % number,
        "baseRefName": base,
        "url": "https://github.com/acme/repo/pull/%d" % number,
        "labels": [{"name": name} for name in (labels or [])],
    }


def ledger_row(number, head, verdict, *, repo="acme/repo", seq=1):
    """One ACR `review_run` row, shaped like the aesop-review outcome ledger
    (<repo>/.aesop-review/ledger.jsonl): verdict and head live under `payload`."""
    return {"seq": seq, "kind": "review_run", "actor": "aesop-review",
            "payload": {"trusted": True, "verdict": verdict, "stage": "pr_review", "pr_number": number,
                        "repo_slug": repo, "head_sha": head},
            "prev_sha256": "0" * 64, "sha256": "0" * 64}


def write_ledger(path, rows):
    Path(path).write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")


class FakeGh:
    """Dispatches on (args[0], args[1]) exactly like the real gh CLI's
    subcommand shape, recording every call for assertions."""

    def __init__(self, prs, checks_by_pr=None, repo="acme/repo", auth_ok=True,
                 view_by_pr=None, fail_on=None, default_branch="main"):
        self.prs = prs
        # Repo default branch answered by `gh repo view`; None = unreadable.
        self.default_branch = default_branch
        self.checks_by_pr = checks_by_pr or {}
        self.repo = repo
        self.auth_ok = auth_ok
        # Per-PR `gh pr view --json statusCheckRollup,commits,comments` answers.
        # Default: a green-checked PR, so pre-existing tests never hit the
        # zero-check path (their PRs carry no commit timestamps).
        self.view_by_pr = view_by_pr or {}
        # Subcommand prefixes (e.g. ("workflow", "run")) that fail with an error.
        self.fail_on = fail_on or {}
        self.calls = []

    def __call__(self, *args):
        self.calls.append(args)
        if args[:2] in self.fail_on:
            return {"error": self.fail_on[args[:2]], "rc": 1}
        if args[:2] == ("auth", "status"):
            if self.auth_ok:
                return ""
            return {"error": "not logged in", "rc": 1}
        if args[:2] == ("repo", "view"):
            if self.default_branch is None:
                return {"nameWithOwner": self.repo}
            return {"nameWithOwner": self.repo,
                    "defaultBranchRef": {"name": self.default_branch}}
        if args[:2] == ("pr", "list"):
            return self.prs
        if args[:2] == ("pr", "view"):
            pr_num = int(args[2])
            override = self.view_by_pr.get(pr_num)
            if override is not None and "error" in override:
                return override
            # Default `gh pr view` answer: the listed PR's own state (head, auto-merge,
            # labels) plus a green rollup; a per-test override replaces only the keys it sets.
            listed = next((p for p in self.prs if p.get("number") == pr_num), {})
            view = {
                "state": listed.get("state", "OPEN"),
                "isDraft": listed.get("isDraft", False),
                "baseRefName": listed.get("baseRefName", "main"),
                "headRefOid": listed.get("headRefOid", ""),
                "autoMergeRequest": listed.get("autoMergeRequest"),
                "labels": listed.get("labels", []),
                "statusCheckRollup": [{"name": "ci (0)", "conclusion": "SUCCESS"}],
                "commits": [], "comments": [],
            }
            if override is not None:
                view.update(override)
            return view
        if args[:2] == ("pr", "checks"):
            pr_num = int(args[2])
            return self.checks_by_pr.get(pr_num, [])
        if args[:2] in (("pr", "merge"), ("pr", "comment"), ("pr", "edit"),
                        ("workflow", "run"), ("label", "create")):
            return ""
        if args[0] == "api":
            return ""
        return {"error": "FakeGh: unhandled call %r" % (args,), "rc": 1}

    def calls_matching(self, *prefix):
        return [c for c in self.calls if c[:len(prefix)] == prefix]


class PrSweepTestCase(unittest.TestCase):
    def setUp(self):
        self.module = load_module()
        self._tmp = tempfile.TemporaryDirectory()
        self.queue_path = Path(self._tmp.name) / "signal-hub-queue.jsonl"
        # Every test pins its own review ledger (never the checkout's real one).
        self.ledger_path = Path(self._tmp.name) / "review-ledger.jsonl"
        self.now = datetime.now(timezone.utc)

    def tearDown(self):
        self._tmp.cleanup()

    def run_sweep(self, fake, *, dry_run=False, extra_argv=None, behind_cap=2, verdicts=None):
        """Run one sweep. `verdicts` is the ACR ledger rows to write; None approves
        every listed PR's current head, so pre-existing tests keep exercising their own
        rules. The review gate has its own explicit tests in TestReviewVerdictGate."""
        if verdicts is None:
            verdicts = [ledger_row(p["number"], p["headRefOid"], "APPROVED", repo=fake.repo)
                        for p in fake.prs]
        write_ledger(self.ledger_path, verdicts)
        return self.run_with_ledger(fake, self.ledger_path, dry_run=dry_run,
                                    extra_argv=extra_argv, behind_cap=behind_cap)

    def run_with_ledger(self, fake, ledger_path, *, dry_run=False, extra_argv=None, behind_cap=2):
        """The ledger path travels in AESOP_REVIEW_LEDGER (not argv), so the pre-gate tool
        runs unchanged and each gate rule fails on its own assertion."""
        argv = ["--repo", fake.repo, "--queue-path", str(self.queue_path),
                "--behind-cap", str(behind_cap)]
        if dry_run:
            argv.append("--dry-run")
        if extra_argv:
            argv += extra_argv
        with patch.dict(os.environ, {"AESOP_REVIEW_LEDGER": str(ledger_path)}), \
                patch.object(self.module, "gh", fake):
            rc = self.module.main(argv)
        return rc


class TestArmMissingAutoMerge(PrSweepTestCase):
    def test_arms_pr_with_no_auto_merge_request(self):
        pr = make_pr(101, auto_merge=False, now=self.now)
        fake = FakeGh([pr])
        rc = self.run_sweep(fake)
        self.assertEqual(rc, 0)
        merges = fake.calls_matching("pr", "merge")
        self.assertEqual(len(merges), 1)
        self.assertIn("101", merges[0])
        self.assertIn("--auto", merges[0])
        self.assertIn("--squash", merges[0])
        self.assertNotIn("--admin", merges[0])

    def test_does_not_rearm_already_armed_pr(self):
        pr = make_pr(102, auto_merge=True, now=self.now)
        fake = FakeGh([pr])
        self.run_sweep(fake)
        self.assertEqual(fake.calls_matching("pr", "merge"), [])


class TestBehindCap(PrSweepTestCase):
    def test_caps_at_two_oldest_first(self):
        # Three BEHIND PRs, all armed (no arm noise), all stale enough to be
        # eligible (updated 60 min ago, well past the 20-min throttle).
        # created_min_ago makes #201 the oldest, #203 the newest.
        prs = [
            make_pr(201, merge_state="BEHIND", created_min_ago=300, updated_min_ago=60, now=self.now),
            make_pr(202, merge_state="BEHIND", created_min_ago=200, updated_min_ago=60, now=self.now),
            make_pr(203, merge_state="BEHIND", created_min_ago=100, updated_min_ago=60, now=self.now),
        ]
        fake = FakeGh(prs)
        log_path = Path(self._tmp.name) / "pr-sweep.log"
        import io
        from contextlib import redirect_stdout
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = self.run_sweep(fake, behind_cap=2,
                                extra_argv=["--json", "--log-path", str(log_path)])
        self.assertEqual(rc, 0)
        # New contract: a BEHIND PR is REFUSED, never updated server-side. A
        # GitHub-authored merge head has no box that ran the gates, so no
        # receipt can exist for it; the lane merges origin/main locally.
        self.assertEqual(fake.calls_matching("api"), [], fake.calls)
        self.assertEqual([c for c in fake.calls if any("update-branch" in str(a) for a in c)], [])
        self.assertEqual([c for c in fake.calls if "PUT" in c], [])
        out = buf.getvalue()
        summary = json.loads(out[out.index("{"):])
        self.assertEqual(summary["results"]["behind_refused"], 2, summary)
        behind_lines = [l for l in summary["plan"] if l.startswith("BEHIND #")]
        self.assertEqual([l.split()[1] for l in behind_lines], ["#201", "#202"], behind_lines)
        # The newest (#203) is beyond the cap: neither refused nor touched.
        self.assertNotIn("#203", out)
        reads = {("auth", "status"), ("repo", "view"), ("pr", "list"), ("pr", "view"), ("pr", "checks")}
        writes = [c for c in fake.calls if c[:2] not in reads]
        self.assertEqual(writes, [], writes)
        rows = [json.loads(l) for l in log_path.read_text(encoding="utf-8").splitlines() if l.strip()]
        self.assertEqual([(r["pr"], r["action"]) for r in rows], [(201, "behind"), (202, "behind")], rows)
        for r in rows:
            self.assertTrue(r["outcome"].startswith("refused:"), r)

    def test_throttles_recently_updated_behind_pr(self):
        pr = make_pr(204, merge_state="BEHIND", updated_min_ago=5, now=self.now)
        fake = FakeGh([pr])
        self.run_sweep(fake)
        self.assertEqual(fake.calls_matching("api"), [])


class TestRedSignal(PrSweepTestCase):
    def _failing_checks(self, started_min_ago):
        return [{"name": "main-full", "bucket": "fail",
                 "startedAt": iso(started_min_ago, self.now), "completedAt": iso(started_min_ago - 1, self.now)}]

    def test_stuck_red_emits_one_event_then_dedupes_on_rerun(self):
        pr = make_pr(301, merge_state="CLEAN", head="deadbeef" * 5, now=self.now)
        fake1 = FakeGh([pr], checks_by_pr={301: self._failing_checks(45)})
        self.run_sweep(fake1)

        self.assertTrue(self.queue_path.exists())
        lines = self.queue_path.read_text(encoding="utf-8").strip().splitlines()
        self.assertEqual(len(lines), 1)
        event = json.loads(lines[0])
        self.assertEqual(event["type"], "pr.red")
        self.assertEqual(event["pr"], 301)
        self.assertEqual(event["head"], pr["headRefOid"])
        self.assertEqual(event["checks"], ["main-full"])
        self.assertEqual(event["repo"], "acme/repo")

        # Second, independent run (fresh module + fake, same queue file on
        # disk) must not duplicate the event for the same (pr, head).
        module2 = load_module()
        fake2 = FakeGh([pr], checks_by_pr={301: self._failing_checks(50)})
        with patch.object(module2, "gh", fake2), \
                patch.dict(os.environ, {"AESOP_REVIEW_LEDGER": str(self.ledger_path)}):
            module2.main(["--repo", "acme/repo", "--queue-path", str(self.queue_path)])
        lines_after = self.queue_path.read_text(encoding="utf-8").strip().splitlines()
        self.assertEqual(len(lines_after), 1, "second run must not duplicate the pr.red event")

    def test_red_under_30_minutes_does_not_signal_yet(self):
        pr = make_pr(302, merge_state="CLEAN", now=self.now)
        fake = FakeGh([pr], checks_by_pr={302: self._failing_checks(10)})
        self.run_sweep(fake)
        self.assertFalse(self.queue_path.exists())

    def test_new_head_after_fix_push_signals_again(self):
        """A new push (new head sha) that is ALSO stuck red gets its own
        event -- dedupe is per (pr, head), not per pr alone."""
        old_head = "a" * 40
        new_head = "b" * 40
        pr_old = make_pr(303, merge_state="CLEAN", head=old_head, now=self.now)
        fake1 = FakeGh([pr_old], checks_by_pr={303: self._failing_checks(45)})
        self.run_sweep(fake1)

        pr_new = make_pr(303, merge_state="CLEAN", head=new_head, now=self.now)
        fake2 = FakeGh([pr_new], checks_by_pr={303: self._failing_checks(45)})
        self.run_sweep(fake2)

        lines = self.queue_path.read_text(encoding="utf-8").strip().splitlines()
        self.assertEqual(len(lines), 2)
        heads = {json.loads(l)["head"] for l in lines}
        self.assertEqual(heads, {old_head, new_head})


class TestDirtySignal(PrSweepTestCase):
    def test_dirty_emits_event(self):
        pr = make_pr(401, merge_state="DIRTY", now=self.now)
        fake = FakeGh([pr])
        self.run_sweep(fake)
        self.assertTrue(self.queue_path.exists())
        lines = self.queue_path.read_text(encoding="utf-8").strip().splitlines()
        self.assertEqual(len(lines), 1)
        event = json.loads(lines[0])
        self.assertEqual(event["type"], "pr.dirty")
        self.assertEqual(event["pr"], 401)

    def test_dirty_dedupes_on_rerun(self):
        pr = make_pr(402, merge_state="DIRTY", now=self.now)
        fake = FakeGh([pr])
        self.run_sweep(fake)
        self.run_sweep(FakeGh([pr]))
        lines = self.queue_path.read_text(encoding="utf-8").strip().splitlines()
        self.assertEqual(len(lines), 1)


class TestStackedPrNotArmed(PrSweepTestCase):
    """A stacked PR (base is another PR's branch, not the repo default) must
    never be armed: GitHub would merge it into the parent branch, which has
    no protection and runs no CI, and report MERGED for content that never
    reached the trunk."""

    def stacked_pair(self):
        parent = make_pr(233, auto_merge=True, now=self.now,
                         head_ref="feat/rewards-content-facets")
        child = make_pr(332, auto_merge=False, base="feat/rewards-content-facets",
                        now=self.now)
        return parent, child

    def test_stacked_pr_is_not_armed(self):
        parent, child = self.stacked_pair()
        fake = FakeGh([parent, child])
        rc = self.run_sweep(fake)
        self.assertEqual(rc, 0)
        self.assertEqual(fake.calls_matching("pr", "merge"), [])

    def test_stacked_pr_report_names_parent_and_retarget_step(self):
        parent, child = self.stacked_pair()
        fake = FakeGh([parent, child])
        with patch.object(self.module, "gh", fake):
            actions = self.module.build_plan([parent, child], "acme/repo",
                                             self.now, self.queue_path)
        stacked = [a for a in actions if a["kind"] == "stacked"]
        self.assertEqual(len(stacked), 1)
        self.assertEqual(stacked[0]["pr"], 332)
        self.assertIn("stacked on #233; retarget to main after #233 merges",
                      stacked[0]["reason"])
        self.assertEqual([a for a in actions if a["kind"] == "arm"], [])

    def test_stacked_pr_on_unknown_parent_is_still_refused(self):
        child = make_pr(340, auto_merge=False, base="feat/gone", now=self.now)
        fake = FakeGh([child])
        rc = self.run_sweep(fake)
        self.assertEqual(rc, 0)
        self.assertEqual(fake.calls_matching("pr", "merge"), [])

    def test_default_branch_pr_still_armed(self):
        pr = make_pr(341, auto_merge=False, base="main", now=self.now)
        fake = FakeGh([pr])
        rc = self.run_sweep(fake)
        self.assertEqual(rc, 0)
        self.assertEqual(len(fake.calls_matching("pr", "merge")), 1)

    def test_unreadable_default_branch_fails_closed_before_any_write(self):
        pr = make_pr(342, auto_merge=False, base="main", now=self.now)
        fake = FakeGh([pr], default_branch=None)
        rc = self.run_sweep(fake)
        self.assertEqual(rc, 3)
        self.assertEqual(fake.calls_matching("pr", "merge"), [])


class TestDraftSkipped(PrSweepTestCase):
    def test_draft_pr_gets_no_action_at_all(self):
        pr = make_pr(501, draft=True, auto_merge=False, merge_state="BEHIND", updated_min_ago=60, now=self.now)
        fake = FakeGh([pr], checks_by_pr={501: [{"name": "main-full", "bucket": "fail",
                                                  "startedAt": iso(60, self.now)}]})
        self.run_sweep(fake)
        self.assertEqual(fake.calls_matching("pr", "merge"), [])
        self.assertEqual(fake.calls_matching("api"), [])
        self.assertFalse(self.queue_path.exists())
        # And required-checks is never even queried for a draft (no gh call
        # referencing PR 501 beyond the initial pr list).
        self.assertEqual(fake.calls_matching("pr", "checks", "501"), [])


class TestDryRun(PrSweepTestCase):
    def test_dry_run_mutates_nothing(self):
        prs = [
            make_pr(601, auto_merge=False, now=self.now),
            make_pr(602, merge_state="BEHIND", updated_min_ago=60, now=self.now),
            make_pr(603, merge_state="DIRTY", now=self.now),
        ]
        fake = FakeGh(prs, checks_by_pr={601: [], 602: [], 603: []})
        rc = self.run_sweep(fake, dry_run=True)
        self.assertEqual(rc, 0)
        self.assertEqual(fake.calls_matching("pr", "merge"), [])
        self.assertEqual(fake.calls_matching("api"), [])
        self.assertFalse(self.queue_path.exists())


class TestGhAuthMissing(PrSweepTestCase):
    def test_exit_2_when_auth_missing(self):
        fake = FakeGh([], auth_ok=False)
        rc = self.run_sweep(fake)
        self.assertEqual(rc, 2)
        self.assertEqual(fake.calls_matching("pr", "list"), [])


RETRY_MARK = "<!-- pr-sweep:zero-check-retry sha=%s -->"
DISARM_MARK = "<!-- pr-sweep:zero-check-disarm sha=%s -->"
REBASE_MARK = "<!-- pr-sweep:needs-rebase sha=%s -->"
HEAD = "a" * 40


def zero_view(head_age_min, comments=None, rollup=None):
    """A `gh pr view` answer for an armed PR whose head has no check runs."""
    return {
        "statusCheckRollup": rollup or [],
        "commits": [{"oid": HEAD, "committedDate": iso(head_age_min)}],
        "comments": comments or [],
    }


class TestZeroCheckRetrigger(PrSweepTestCase):
    def test_zero_run_armed_pr_gets_ci_dispatched_and_commented(self):
        pr = make_pr(701, now=self.now)
        fake = FakeGh([pr], view_by_pr={701: zero_view(45)})
        rc = self.run_sweep(fake)
        self.assertEqual(rc, 0)
        dispatches = fake.calls_matching("workflow", "run")
        self.assertEqual(len(dispatches), 1)
        self.assertIn("ci.yml", dispatches[0])
        self.assertIn("feature-701", dispatches[0])
        comments = fake.calls_matching("pr", "comment")
        self.assertEqual(len(comments), 1)
        self.assertIn(RETRY_MARK % HEAD, " ".join(comments[0]))
        self.assertEqual(fake.calls_matching("pr", "merge", "701", "--disable-auto"), [])

    def test_pr_with_check_runs_is_untouched(self):
        pr = make_pr(702, now=self.now)
        view = zero_view(45, rollup=[{"name": "ci (0)", "conclusion": "SUCCESS"}])
        fake = FakeGh([pr], view_by_pr={702: view})
        self.assertEqual(self.run_sweep(fake), 0)
        self.assertEqual(fake.calls_matching("workflow", "run"), [])
        self.assertEqual(fake.calls_matching("pr", "comment"), [])

    def test_head_younger_than_threshold_is_untouched(self):
        pr = make_pr(703, now=self.now)
        fake = FakeGh([pr], view_by_pr={703: zero_view(5)})
        self.assertEqual(self.run_sweep(fake), 0)
        self.assertEqual(fake.calls_matching("workflow", "run"), [])

    def test_retrigger_is_idempotent_within_24h(self):
        pr = make_pr(704, now=self.now)
        comments = [{"body": RETRY_MARK % HEAD, "createdAt": iso(10)}]
        fake = FakeGh([pr], view_by_pr={704: zero_view(60, comments)})
        self.assertEqual(self.run_sweep(fake), 0)
        self.assertEqual(fake.calls_matching("workflow", "run"), [])
        self.assertEqual(fake.calls_matching("pr", "comment"), [])
        self.assertEqual(fake.calls_matching("pr", "merge", "704", "--disable-auto"), [])

    def test_disarms_and_labels_after_24h_still_zero(self):
        pr = make_pr(705, now=self.now)
        comments = [{"body": RETRY_MARK % HEAD, "createdAt": iso(25 * 60)}]
        fake = FakeGh([pr], view_by_pr={705: zero_view(26 * 60, comments)})
        self.assertEqual(self.run_sweep(fake), 0)
        self.assertEqual(len(fake.calls_matching("pr", "merge", "705", "--disable-auto")), 1)
        self.assertEqual(fake.calls_matching("workflow", "run"), [])
        edits = fake.calls_matching("pr", "edit", "705")
        self.assertEqual(len(edits), 1)
        self.assertIn("needs-ci-trigger", " ".join(edits[0]))
        self.assertEqual(len(fake.calls_matching("label", "create")), 1)
        disarm_comments = [c for c in fake.calls_matching("pr", "comment")
                           if DISARM_MARK % HEAD in " ".join(c)]
        self.assertEqual(len(disarm_comments), 1)

    def test_disarm_is_idempotent(self):
        pr = make_pr(706, now=self.now)
        comments = [{"body": RETRY_MARK % HEAD, "createdAt": iso(25 * 60)},
                    {"body": DISARM_MARK % HEAD, "createdAt": iso(60)}]
        fake = FakeGh([pr], view_by_pr={706: zero_view(26 * 60, comments)})
        self.assertEqual(self.run_sweep(fake), 0)
        self.assertEqual(fake.calls_matching("pr", "merge", "706", "--disable-auto"), [])
        self.assertEqual(fake.calls_matching("pr", "comment"), [])

    def test_dry_run_mutates_nothing(self):
        pr = make_pr(707, now=self.now)
        fake = FakeGh([pr], view_by_pr={707: zero_view(45)})
        self.assertEqual(self.run_sweep(fake, dry_run=True), 0)
        self.assertEqual(fake.calls_matching("workflow", "run"), [])
        self.assertEqual(fake.calls_matching("pr", "comment"), [])
        self.assertEqual(fake.calls_matching("pr", "merge"), [])

    def test_dirty_zero_run_pr_is_labelled_needs_rebase_not_dispatched(self):
        pr = make_pr(801, merge_state="DIRTY", now=self.now)
        fake = FakeGh([pr], view_by_pr={801: zero_view(45)})
        self.assertEqual(self.run_sweep(fake), 0)
        self.assertEqual(fake.calls_matching("workflow", "run"), [])
        edits = fake.calls_matching("pr", "edit", "801")
        self.assertEqual(len(edits), 1)
        self.assertIn("needs-rebase", " ".join(edits[0]))
        rebase_comments = [c for c in fake.calls_matching("pr", "comment")
                           if REBASE_MARK % HEAD in " ".join(c)]
        self.assertEqual(len(rebase_comments), 1)
        self.assertIn("conflict", " ".join(rebase_comments[0]).lower())
        self.assertEqual(fake.calls_matching("pr", "merge", "801", "--disable-auto"), [])

    def test_conflicting_mergeable_is_treated_as_dirty(self):
        pr = make_pr(802, merge_state="UNKNOWN", now=self.now)
        pr["mergeable"] = "CONFLICTING"
        fake = FakeGh([pr], view_by_pr={802: zero_view(45)})
        self.assertEqual(self.run_sweep(fake), 0)
        self.assertEqual(fake.calls_matching("workflow", "run"), [])
        self.assertEqual(len(fake.calls_matching("pr", "edit", "802")), 1)

    def test_dirty_rebase_is_idempotent_and_never_disarmed(self):
        pr = make_pr(803, merge_state="DIRTY", now=self.now)
        comments = [{"body": REBASE_MARK % HEAD, "createdAt": iso(25 * 60)}]
        fake = FakeGh([pr], view_by_pr={803: zero_view(26 * 60, comments)})
        self.assertEqual(self.run_sweep(fake), 0)
        self.assertEqual(fake.calls_matching("pr", "edit"), [])
        self.assertEqual(fake.calls_matching("pr", "comment"), [])
        self.assertEqual(fake.calls_matching("pr", "merge", "803", "--disable-auto"), [])

    def test_dry_run_does_not_flush_receipts(self):
        pr = make_pr(712, now=self.now)
        fake = FakeGh([pr], view_by_pr={712: zero_view(45)})
        with patch.object(self.module, "_flush_receipts_if_possible") as flush:
            self.assertEqual(self.run_sweep(fake, dry_run=True), 0)
        flush.assert_not_called()

    def test_read_failure_fails_closed_before_any_write(self):
        actionable = make_pr(708, now=self.now)
        unreadable = make_pr(709, now=self.now)
        fake = FakeGh([actionable, unreadable], view_by_pr={
            708: zero_view(45),
            709: {"error": "HTTP 502", "rc": 1},
        })
        rc = self.run_sweep(fake)
        self.assertNotEqual(rc, 0)
        writes = [c for c in fake.calls if c[:2] in
                  (("workflow", "run"), ("pr", "comment"), ("pr", "merge"), ("pr", "edit"))]
        self.assertEqual(writes, [])

    def test_dispatch_failure_stops_before_comment(self):
        pr = make_pr(710, now=self.now)
        fake = FakeGh([pr], view_by_pr={710: zero_view(45)},
                      fail_on={("workflow", "run"): "workflow dispatch refused"})
        rc = self.run_sweep(fake)
        self.assertNotEqual(rc, 0)
        self.assertEqual(fake.calls_matching("pr", "comment"), [])

    def test_action_is_logged_with_pr_and_reason(self):
        pr = make_pr(711, now=self.now)
        fake = FakeGh([pr], view_by_pr={711: zero_view(45)})
        log_path = Path(self._tmp.name) / "pr-sweep.log"
        self.assertEqual(self.run_sweep(fake, extra_argv=["--log-path", str(log_path)]), 0)
        entries = [json.loads(line) for line in
                   log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        zero = [e for e in entries if e.get("action") == "zero-retrigger"]
        self.assertEqual(len(zero), 1)
        self.assertEqual(zero[0]["pr"], 711)
        self.assertTrue(zero[0]["reason"])


class RefusingDispatchForBranchGh(FakeGh):
    """FakeGh where `gh workflow run` is refused for one branch only."""

    def __init__(self, prs, refused_branch, **kwargs):
        super().__init__(prs, **kwargs)
        self.refused_branch = refused_branch

    def __call__(self, *args):
        if args[:2] == ("workflow", "run") and self.refused_branch in args:
            self.calls.append(args)
            return {"error": "workflow dispatch refused", "rc": 1}
        return super().__call__(*args)


class TestPerPrIsolation(PrSweepTestCase):
    def test_refused_dispatch_for_one_pr_does_not_starve_later_zero_check_pr(self):
        first = make_pr(801, now=self.now)
        second = make_pr(802, now=self.now)
        fake = RefusingDispatchForBranchGh(
            [first, second], "feature-801",
            view_by_pr={801: zero_view(45), 802: zero_view(45)})
        log_path = Path(self._tmp.name) / "pr-sweep.log"
        rc = self.run_sweep(fake, extra_argv=["--log-path", str(log_path)])
        dispatches = fake.calls_matching("workflow", "run")
        self.assertEqual(len(dispatches), 2, "both zero-check PRs must be attempted")
        self.assertIn("feature-802", dispatches[1])
        comments = fake.calls_matching("pr", "comment")
        self.assertEqual(len(comments), 1)
        self.assertEqual(comments[0][2], "802")
        self.assertNotEqual(rc, 0, "a failed PR action must fail the sweep at the end")
        entries = [json.loads(line) for line in
                   log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        by_pr = {e["pr"]: e for e in entries if e.get("action") == "zero-retrigger"}
        self.assertIn("failed", by_pr[801]["outcome"])
        self.assertIn("refused", by_pr[801]["outcome"])
        self.assertIn("dispatched", by_pr[802]["outcome"])


class LimitHonouringFakeGh(FakeGh):
    """Models real `gh pr list --limit N`: returns at most N PRs, so a
    listing that ignores the cap is visible to the test."""

    def __call__(self, *args):
        if args[:2] == ("pr", "list"):
            self.calls.append(args)
            limit = int(args[args.index("--limit") + 1])
            return self.prs[:limit]
        return super().__call__(*args)


class TestPrListPagination(PrSweepTestCase):
    def test_arms_pr_beyond_the_first_100_open_prs(self):
        prs = [make_pr(n, auto_merge=False, now=self.now) for n in range(1, 151)]
        fake = LimitHonouringFakeGh(prs)
        rc = self.run_sweep(fake)
        armed = {int(c[2]) for c in fake.calls_matching("pr", "merge")}
        self.assertEqual(rc, 0)
        self.assertEqual(len(armed), 150, "PRs past the 100 cap were never swept")
        self.assertIn(150, armed)

    def test_refuses_a_listing_that_hits_the_limit_and_acts_on_nothing(self):
        limit = self.module.PR_LIST_LIMIT
        prs = [make_pr(n, auto_merge=False, now=self.now) for n in range(1, limit + 2)]
        fake = LimitHonouringFakeGh(prs)
        rc = self.run_sweep(fake)
        self.assertEqual(rc, 2, "a truncated PR listing must fail closed, not sweep a partial set")
        self.assertEqual(fake.calls_matching("pr", "merge"), [])


class TestRequiredChecksReadFailsClosed(PrSweepTestCase):
    def test_required_checks_read_error_stops_before_any_write(self):
        pr = make_pr(301, auto_merge=False, now=self.now)
        fake = FakeGh([pr], fail_on={("pr", "checks"): "HTTP 502: bad gateway"})
        rc = self.run_sweep(fake)
        self.assertEqual(rc, 3, "an unreadable required-check state must not be read as 'no checks'")
        self.assertEqual(fake.calls_matching("pr", "merge"), [])
        self.assertEqual(fake.calls_matching("pr", "comment"), [])

    def test_repo_with_no_required_checks_is_not_an_error(self):
        pr = make_pr(302, auto_merge=True, now=self.now)
        fake = FakeGh([pr], fail_on={
            ("pr", "checks"): "no required checks reported on the 'feature-302' branch"})
        rc = self.run_sweep(fake)
        self.assertEqual(rc, 0)


HEAD_A = "a" * 40
HEAD_B = "b" * 40


class TestReviewVerdictGate(PrSweepTestCase):
    """Arm only on a head with a recorded APPROVED ACR verdict (rule 1), pin every
    arm to that head (rule 2), disarm an armed PR whose current head has none
    (rule 3), never arm a `hold`-labelled PR (rule 4), and hold a PR whose state
    read fails (rule 5). A draft is still skipped with no gate line at all."""

    def sweep_and_capture(self, fake, ledger_path):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = self.run_with_ledger(fake, ledger_path)
        return rc, out.getvalue(), err.getvalue()

    def gate_run(self, fake, verdicts):
        write_ledger(self.ledger_path, verdicts)
        return self.sweep_and_capture(fake, self.ledger_path)

    # Rule 1: no record, a record for another head, a rejected record, or an
    # unreadable record never arms; the HOLD line names the current head.
    def test_unreviewed_head_is_not_armed_and_logs_hold(self):
        pr = make_pr(901, auto_merge=False, head=HEAD_A, now=self.now)
        fake = FakeGh([pr])
        rc, out, _ = self.gate_run(fake, [])
        self.assertEqual(rc, 0)
        self.assertEqual(fake.calls_matching("pr", "merge"), [], fake.calls)
        self.assertIn("HOLD #901 (no review verdict for head %s)" % HEAD_A[:12], out)

    def test_verdict_for_a_different_head_does_not_arm(self):
        pr = make_pr(902, auto_merge=False, head=HEAD_A, now=self.now)
        fake = FakeGh([pr])
        rc, out, _ = self.gate_run(fake, [ledger_row(902, HEAD_B, "APPROVED")])
        self.assertEqual(fake.calls_matching("pr", "merge"), [], fake.calls)
        self.assertIn("HOLD #902 (no review verdict for head %s)" % HEAD_A[:12], out)

    def test_latest_verdict_for_the_head_decides(self):
        pr = make_pr(903, auto_merge=False, head=HEAD_A, now=self.now)
        fake = FakeGh([pr])
        rows = [ledger_row(903, HEAD_A, "APPROVED", seq=1),
                ledger_row(903, HEAD_A, "CHANGES_REQUESTED", seq=2)]
        rc, out, _ = self.gate_run(fake, rows)
        self.assertEqual(fake.calls_matching("pr", "merge"), [], fake.calls)
        self.assertIn("HOLD #903", out)

    def test_verdict_from_another_repo_does_not_arm(self):
        pr = make_pr(904, auto_merge=False, head=HEAD_A, now=self.now)
        fake = FakeGh([pr])
        rc, out, _ = self.gate_run(fake, [ledger_row(904, HEAD_A, "APPROVED", repo="other/repo")])
        self.assertEqual(fake.calls_matching("pr", "merge"), [], fake.calls)

    def test_corrupt_ledger_fails_closed_and_arms_nothing(self):
        pr = make_pr(905, auto_merge=False, head=HEAD_A, now=self.now)
        fake = FakeGh([pr])
        self.ledger_path.write_text("{not json\n", encoding="utf-8")
        rc, out, err = self.sweep_and_capture(fake, self.ledger_path)
        self.assertEqual(fake.calls_matching("pr", "merge"), [], fake.calls)
        self.assertIn("HOLD #905 (no review verdict for head %s)" % HEAD_A[:12], out)
        self.assertIn("review ledger", err)

    def test_missing_ledger_file_fails_closed_and_arms_nothing(self):
        pr = make_pr(906, auto_merge=False, head=HEAD_A, now=self.now)
        fake = FakeGh([pr])
        rc, out, _ = self.sweep_and_capture(fake, Path(self._tmp.name) / "absent.jsonl")
        self.assertEqual(fake.calls_matching("pr", "merge"), [], fake.calls)
        self.assertIn("HOLD #906 (no review verdict for head %s)" % HEAD_A[:12], out)

    # Rule 2: every arm carries --match-head-commit with the current head; the
    # reviewed-head happy path is still armed.
    def test_reviewed_head_is_still_armed_and_pinned_to_its_head(self):
        pr = make_pr(910, auto_merge=False, head=HEAD_A, now=self.now)
        fake = FakeGh([pr])
        rc, out, _ = self.gate_run(fake, [ledger_row(910, HEAD_A, "APPROVED")])
        self.assertEqual(rc, 0)
        merges = fake.calls_matching("pr", "merge")
        self.assertEqual(len(merges), 1, fake.calls)
        self.assertIn("--auto", merges[0])
        self.assertIn("--squash", merges[0])
        self.assertIn("--match-head-commit", merges[0])
        self.assertEqual(merges[0][merges[0].index("--match-head-commit") + 1], HEAD_A)
        self.assertNotIn("HOLD #910", out)

    # Rule 3: an armed PR whose current head has no approving verdict is disarmed.
    def test_armed_unreviewed_head_is_disarmed_and_logged(self):
        pr = make_pr(920, auto_merge=True, head=HEAD_A, now=self.now)
        fake = FakeGh([pr])
        rc, out, _ = self.gate_run(fake, [])
        self.assertEqual(rc, 0)
        disarms = fake.calls_matching("pr", "merge", "920", "--disable-auto")
        self.assertEqual(len(disarms), 1, fake.calls)
        self.assertEqual(fake.calls_matching("pr", "merge", "920", "--auto"), [])
        self.assertIn("DISARM #920 (armed on a head with no review verdict)", out)

    def test_armed_reviewed_head_is_not_disarmed(self):
        pr = make_pr(921, auto_merge=True, head=HEAD_A, now=self.now)
        fake = FakeGh([pr])
        rc, out, _ = self.gate_run(fake, [ledger_row(921, HEAD_A, "APPROVED")])
        self.assertEqual(fake.calls_matching("pr", "merge"), [], fake.calls)
        self.assertNotIn("DISARM #921", out)

    def test_disarm_write_failure_fails_the_sweep(self):
        pr = make_pr(922, auto_merge=True, head=HEAD_A, now=self.now)
        fake = FakeGh([pr], fail_on={("pr", "merge"): "HTTP 500: merge endpoint"})
        rc, out, err = self.gate_run(fake, [])
        self.assertEqual(rc, 1)
        self.assertIn("disarm", err)

    # Rule 4: a `hold`-labelled PR is never armed, even on an approved head.
    def test_hold_labelled_pr_is_never_armed(self):
        pr = make_pr(930, auto_merge=False, head=HEAD_A, labels=["hold"], now=self.now)
        fake = FakeGh([pr])
        rc, out, _ = self.gate_run(fake, [ledger_row(930, HEAD_A, "APPROVED")])
        self.assertEqual(fake.calls_matching("pr", "merge"), [], fake.calls)
        self.assertIn("HOLD #930 (label hold: never armed)", out)

    # Rule 5: a failed per-PR state read means no arm for that PR, logged; the
    # other PRs in the same sweep are still processed.
    def test_failed_state_read_holds_only_that_pr_and_is_logged(self):
        unreadable = make_pr(940, auto_merge=False, head=HEAD_A, now=self.now)
        healthy = make_pr(941, auto_merge=False, head=HEAD_A, now=self.now)
        fake = FakeGh([unreadable, healthy], view_by_pr={940: {"error": "HTTP 502: bad gateway", "rc": 1}})
        verdicts = [ledger_row(940, HEAD_A, "APPROVED"), ledger_row(941, HEAD_A, "APPROVED")]
        rc, out, _ = self.gate_run(fake, verdicts)
        armed = {int(c[2]) for c in fake.calls_matching("pr", "merge")}
        self.assertEqual(armed, {941}, fake.calls)
        self.assertIn("HOLD #940 (gh read failed", out)

    # Drafts are still skipped entirely: no arm, no gate line.
    def test_draft_without_verdict_gets_no_gate_line(self):
        pr = make_pr(950, draft=True, auto_merge=False, head=HEAD_A, now=self.now)
        fake = FakeGh([pr])
        rc, out, _ = self.gate_run(fake, [])
        self.assertEqual(rc, 0)
        self.assertEqual(fake.calls_matching("pr", "merge"), [], fake.calls)
        self.assertNotIn("HOLD #950", out)
        self.assertIn("SKIP 1 draft PR(s)", out)


class RacingFakeGh(FakeGh):
    """Runs `mutate(self)` just before the SECOND `gh pr view` for `pr_number`.
    The first view is the planning read; the second is the re-read that must
    happen immediately before the arm, so each test changes the world between
    plan and arm and asserts the arm is refused."""

    def __init__(self, prs, pr_number, mutate, **kwargs):
        super().__init__(prs, **kwargs)
        self.pr_number = pr_number
        self.mutate = mutate
        self.views = 0

    def __call__(self, *args):
        if args[:2] == ("pr", "view") and int(args[2]) == self.pr_number:
            self.views += 1
            if self.views == 2:
                self.mutate(self)
        return super().__call__(*args)


class TestStackedGuardOnEveryArmPath(PrSweepTestCase):
    """Fix (a): a stacked PR is never armed by the sweep, including a PR the
    list showed as armed whose auto-merge was disabled before the fresh read."""

    def test_list_armed_stacked_pr_disarmed_before_fresh_read_is_not_rearmed(self):
        pr = make_pr(970, auto_merge=True, head=HEAD_A, base="feat/parent", now=self.now)
        fake = FakeGh([pr], view_by_pr={970: {"autoMergeRequest": None}})
        out, err = io.StringIO(), io.StringIO()
        write_ledger(self.ledger_path, [ledger_row(970, HEAD_A, "APPROVED")])
        with redirect_stdout(out), redirect_stderr(err):
            rc = self.run_with_ledger(fake, self.ledger_path)
        self.assertEqual(rc, 0)
        self.assertEqual(fake.calls_matching("pr", "merge"), [], fake.calls)
        self.assertIn("STACKED #970", out.getvalue())


class TestArmRecheckBeforeEachArm(PrSweepTestCase):
    """Fix (b): immediately before each arm the PR state (head, draft, labels,
    base) and the ledger verdict for that head are re-read; any change or read
    failure is a logged HOLD, and the arm is pinned to the re-read head."""

    def racing_run(self, number, mutate, verdicts=None):
        pr = make_pr(number, auto_merge=False, head=HEAD_A, now=self.now)
        fake = RacingFakeGh([pr], number, mutate)
        if verdicts is None:
            verdicts = [ledger_row(number, HEAD_A, "APPROVED")]
        write_ledger(self.ledger_path, verdicts)
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = self.run_with_ledger(fake, self.ledger_path)
        return fake, rc, out.getvalue(), err.getvalue()

    def test_hold_label_added_between_plan_and_arm_holds(self):
        def add_hold(f):
            f.view_by_pr[960] = {"labels": [{"name": "hold"}]}
        fake, rc, out, _ = self.racing_run(960, add_hold)
        self.assertEqual(fake.calls_matching("pr", "merge"), [], fake.calls)
        self.assertIn("HOLD #960 (re-check before arm: ", out)

    def test_head_moved_between_plan_and_arm_holds(self):
        def move_head(f):
            f.view_by_pr[961] = {"headRefOid": HEAD_B}
        fake, rc, out, _ = self.racing_run(961, move_head,
                                           verdicts=[ledger_row(961, HEAD_A, "APPROVED"),
                                                     ledger_row(961, HEAD_B, "APPROVED")])
        self.assertEqual(fake.calls_matching("pr", "merge"), [], fake.calls)
        self.assertIn("HOLD #961 (re-check before arm: ", out)

    def test_pr_turned_draft_between_plan_and_arm_holds(self):
        def make_draft(f):
            f.view_by_pr[962] = {"isDraft": True}
        fake, rc, out, _ = self.racing_run(962, make_draft)
        self.assertEqual(fake.calls_matching("pr", "merge"), [], fake.calls)
        self.assertIn("HOLD #962 (re-check before arm: ", out)

    def test_base_retargeted_to_a_stack_between_plan_and_arm_holds(self):
        def retarget(f):
            f.view_by_pr[963] = {"baseRefName": "feat/parent"}
        fake, rc, out, _ = self.racing_run(963, retarget)
        self.assertEqual(fake.calls_matching("pr", "merge"), [], fake.calls)
        self.assertIn("HOLD #963 (re-check before arm: ", out)

    def test_verdict_revoked_between_plan_and_arm_holds(self):
        def reject(f):
            write_ledger(self.ledger_path, [ledger_row(964, HEAD_A, "APPROVED", seq=1),
                                            ledger_row(964, HEAD_A, "CHANGES_REQUESTED", seq=2)])
        fake, rc, out, _ = self.racing_run(964, reject)
        self.assertEqual(fake.calls_matching("pr", "merge"), [], fake.calls)
        self.assertIn("HOLD #964 (re-check before arm: ", out)

    def test_recheck_read_failure_holds_that_pr(self):
        def fail_read(f):
            f.view_by_pr[965] = {"error": "HTTP 502: bad gateway", "rc": 1}
        fake, rc, out, _ = self.racing_run(965, fail_read)
        self.assertEqual(fake.calls_matching("pr", "merge"), [], fake.calls)
        self.assertIn("HOLD #965 (re-check before arm: ", out)
        self.assertIn("gh read failed", out)

    def test_blank_checks_after_passing_plan_hold_the_pr(self):
        def blank_checks(fake):
            fake.checks_by_pr[967] = ""

        pr = make_pr(967, auto_merge=False, now=self.now)
        fake = RacingFakeGh([pr], 967, blank_checks,
                            checks_by_pr={967: [{"name": "ci", "bucket": "pass"}]})
        out = io.StringIO()
        with redirect_stdout(out):
            rc = self.run_sweep(fake)
        self.assertEqual(rc, 0)
        self.assertEqual(len(fake.calls_matching("pr", "checks", "967")), 2)
        self.assertEqual(fake.calls_matching("pr", "merge"), [])
        self.assertIn("HOLD #967 (re-check before arm: gh read failed", out.getvalue())

    def test_unchanged_state_arms_pinned_to_the_reread_head(self):
        fake, rc, out, _ = self.racing_run(966, lambda f: None)
        self.assertEqual(rc, 0)
        merges = fake.calls_matching("pr", "merge")
        self.assertEqual(len(merges), 1, fake.calls)
        self.assertEqual(merges[0][merges[0].index("--match-head-commit") + 1], HEAD_A)


class TestMissingLedgerDisarmsAndNamesPath(PrSweepTestCase):
    """Fix (c): a missing or unreadable ledger arms nothing, still disarms armed
    PRs whose heads have no verdict, and logs exactly one line that names the
    ledger path it looked for and the AESOP_REVIEW_LEDGER variable."""

    def test_missing_ledger_disarms_armed_pr_arms_nothing_and_names_path(self):
        armed = make_pr(971, auto_merge=True, head=HEAD_A, now=self.now)
        unarmed = make_pr(972, auto_merge=False, head=HEAD_B, now=self.now)
        fake = FakeGh([armed, unarmed])
        absent = Path(self._tmp.name) / "no-such-ledger.jsonl"
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = self.run_with_ledger(fake, absent)
        self.assertEqual(rc, 0)
        self.assertEqual(len(fake.calls_matching("pr", "merge", "971", "--disable-auto")), 1,
                         fake.calls)
        self.assertEqual([c for c in fake.calls_matching("pr", "merge") if "--auto" in c], [],
                         fake.calls)
        ledger_lines = [ln for ln in err.getvalue().splitlines() if "AESOP_REVIEW_LEDGER" in ln]
        self.assertEqual(len(ledger_lines), 1, err.getvalue())
        self.assertIn(str(absent), ledger_lines[0])
        self.assertIn("review ledger", ledger_lines[0])


class TestUnreadableLedgerIsFailClosed(PrSweepTestCase):
    """Fix (1): a ledger that cannot be decoded as UTF-8, or whose lines are not
    JSON objects, takes the same path as a missing ledger. Nothing is armed, armed
    PRs whose heads have no verdict are still disarmed, and exactly one line names
    the ledger path and AESOP_REVIEW_LEDGER. Choice: a damaged ledger is unreadable
    as a whole, so good lines in a damaged ledger do NOT count (fail closed)."""

    def sweep_with_ledger_bytes(self, data):
        armed = make_pr(981, auto_merge=True, head=HEAD_A, now=self.now)
        unarmed = make_pr(982, auto_merge=False, head=HEAD_B, now=self.now)
        fake = FakeGh([armed, unarmed])
        self.ledger_path.write_bytes(data)
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = self.run_with_ledger(fake, self.ledger_path)
        return fake, rc, out.getvalue(), err.getvalue()

    def assert_fails_closed(self, fake, rc, out, err):
        self.assertEqual(rc, 0)
        self.assertEqual([c for c in fake.calls_matching("pr", "merge") if "--auto" in c], [],
                         fake.calls)
        self.assertEqual(len(fake.calls_matching("pr", "merge", "981", "--disable-auto")), 1,
                         fake.calls)
        self.assertIn("HOLD #982 (no review verdict for head %s)" % HEAD_B[:12], out)
        ledger_lines = [ln for ln in err.splitlines() if "AESOP_REVIEW_LEDGER" in ln]
        self.assertEqual(len(ledger_lines), 1, err)
        self.assertIn(str(self.ledger_path), ledger_lines[0])

    def test_invalid_utf8_ledger_takes_the_missing_ledger_path(self):
        # Before the fix: read_text raised UnicodeDecodeError, which the OSError
        # handler missed, so planning aborted before any disarm.
        fake, rc, out, err = self.sweep_with_ledger_bytes(b"\xff\xfe\x00garbage\n")
        self.assert_fails_closed(fake, rc, out, err)

    def test_damaged_ledger_with_a_good_line_is_unreadable_as_a_whole(self):
        good = json.dumps(ledger_row(982, HEAD_B, "APPROVED", repo="acme/repo")).encode()
        bad_lines = {
            "not JSON": b"{not json",
            "invalid UTF-8": b"\xff\xfe",
            "JSON array, not an object": b"[1, 2]",
            "JSON number, not an object": b"42",
            "JSON string, not an object": b'"text"',
            "nesting deeper than the parser allows": b"[" * 100000,
        }
        for label, bad in bad_lines.items():
            with self.subTest(bad_line=label):
                fake, rc, out, err = self.sweep_with_ledger_bytes(good + b"\n" + bad + b"\n")
                self.assert_fails_closed(fake, rc, out, err)


class TestStackedPrFreshReadBeforeEveryDecision(PrSweepTestCase):
    """Fix (2): every non-draft open PR gets the fresh state read before the sweep
    decides anything about it, stacked or not, armed in the list or not. A stacked
    PR is never armed; one found armed at the fresh read with no approving verdict
    for its head is disarmed."""

    def run_quiet(self, fake):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = self.run_with_ledger(fake, self.ledger_path)
        return rc, out.getvalue(), err.getvalue()

    def test_unarmed_in_list_stacked_pr_armed_before_its_turn_is_disarmed(self):
        # The exact case in the finding: the list shows the PR unarmed, it is stacked,
        # its head is unreviewed, and auto-merge is armed by the time the loop reaches it.
        pr = make_pr(980, auto_merge=False, head=HEAD_A, base="feat/parent", now=self.now)
        fake = FakeGh([pr], view_by_pr={980: {"autoMergeRequest": {"enabledAt": iso(1)}}})
        write_ledger(self.ledger_path, [])
        rc, out, _ = self.run_quiet(fake)
        self.assertEqual(rc, 0)
        self.assertEqual(len(fake.calls_matching("pr", "merge", "980", "--disable-auto")), 1,
                         fake.calls)
        self.assertEqual(fake.calls_matching("pr", "merge", "980", "--auto"), [], fake.calls)
        self.assertIn("DISARM #980", out)

    def test_unarmed_in_list_stacked_approved_pr_is_never_armed(self):
        pr = make_pr(983, auto_merge=False, head=HEAD_A, base="feat/parent", now=self.now)
        fake = FakeGh([pr])
        write_ledger(self.ledger_path, [ledger_row(983, HEAD_A, "APPROVED")])
        rc, out, _ = self.run_quiet(fake)
        self.assertEqual(fake.calls_matching("pr", "merge"), [], fake.calls)
        self.assertIn("STACKED #983", out)


class TestWorktreeReviewLedgerFallback(unittest.TestCase):
    """When invoked from a linked worktree without its own .aesop-review/ledger.jsonl,
    default_review_ledger_path() falls back to the primary checkout's ledger."""

    def _init_repo_with_worktree(self, tmp_root, name="main-repo", wt_name="wt-repo"):
        main_repo = Path(tmp_root) / name
        wt_repo = Path(tmp_root) / wt_name
        main_repo.mkdir()
        env = dict(os.environ)
        for var in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE"):
            env.pop(var, None)
        env.update({
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        })
        subprocess.run(["git", "-C", str(main_repo), "init", "-b", "main"],
                       check=True, capture_output=True, encoding="utf-8", errors="replace",
                       stdin=subprocess.DEVNULL, env=env)
        (main_repo / "README.md").write_text("hi\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(main_repo), "add", "README.md"],
                       check=True, capture_output=True, encoding="utf-8", errors="replace",
                       stdin=subprocess.DEVNULL, env=env)
        subprocess.run(["git", "-C", str(main_repo), "-c", "commit.gpgSign=false", "commit", "-m", "init"],
                       check=True, capture_output=True, encoding="utf-8", errors="replace",
                       stdin=subprocess.DEVNULL, env=env)
        subprocess.run(["git", "-C", str(main_repo), "worktree", "add", "-b", "feat/wt", str(wt_repo)],
                       check=True, capture_output=True, encoding="utf-8", errors="replace",
                       stdin=subprocess.DEVNULL, env=env)
        return main_repo.resolve(), wt_repo.resolve()

    def test_linked_worktree_falls_back_to_primary_checkout_ledger(self):
        mod = load_module()
        with tempfile.TemporaryDirectory() as tmp:
            main_repo, wt_repo = self._init_repo_with_worktree(tmp)
            primary_ledger = main_repo / ".aesop-review" / "ledger.jsonl"
            primary_ledger.parent.mkdir(parents=True, exist_ok=True)
            write_ledger(primary_ledger, [ledger_row(1562, HEAD_A, "APPROVED", repo="acme/repo")])
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("AESOP_REVIEW_LEDGER", None)
                resolved = mod.default_review_ledger_path(checkout_root=wt_repo)
            self.assertEqual(resolved.resolve(), primary_ledger.resolve())
            rows, err = mod.load_review_rows(resolved)
            self.assertIsNone(err)
            self.assertTrue(mod.head_has_approving_verdict(rows, "acme/repo", 1562, HEAD_A))

    def test_worktree_local_ledger_wins_over_primary_checkout(self):
        mod = load_module()
        with tempfile.TemporaryDirectory() as tmp:
            main_repo, wt_repo = self._init_repo_with_worktree(tmp)
            main_ledger = main_repo / ".aesop-review" / "ledger.jsonl"
            main_ledger.parent.mkdir(parents=True, exist_ok=True)
            write_ledger(main_ledger, [])
            wt_ledger = wt_repo / ".aesop-review" / "ledger.jsonl"
            wt_ledger.parent.mkdir(parents=True, exist_ok=True)
            write_ledger(wt_ledger, [ledger_row(1562, HEAD_A, "APPROVED", repo="acme/repo")])
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("AESOP_REVIEW_LEDGER", None)
                resolved = mod.default_review_ledger_path(checkout_root=wt_repo)
            self.assertEqual(resolved.resolve(), wt_ledger.resolve())

    def test_env_var_wins_even_when_missing_on_disk(self):
        mod = load_module()
        with tempfile.TemporaryDirectory() as tmp:
            main_repo, wt_repo = self._init_repo_with_worktree(tmp)
            main_ledger = main_repo / ".aesop-review" / "ledger.jsonl"
            main_ledger.parent.mkdir(parents=True, exist_ok=True)
            write_ledger(main_ledger,
                         [ledger_row(1562, HEAD_A, "APPROVED", repo="acme/repo")])
            absent_env = Path(tmp) / "explicit-missing.jsonl"
            with patch.dict(os.environ, {"AESOP_REVIEW_LEDGER": str(absent_env)}):
                resolved = mod.default_review_ledger_path(checkout_root=wt_repo)
            self.assertEqual(resolved, absent_env)
            rows, err = mod.load_review_rows(resolved)
            self.assertEqual(rows, [])
            self.assertIsNotNone(err)

    def test_missing_in_both_worktree_and_primary_stays_fail_closed(self):
        mod = load_module()
        with tempfile.TemporaryDirectory() as tmp:
            _main_repo, wt_repo = self._init_repo_with_worktree(tmp)
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("AESOP_REVIEW_LEDGER", None)
                resolved = mod.default_review_ledger_path(checkout_root=wt_repo)
            self.assertFalse(resolved.exists())
            rows, err = mod.load_review_rows(resolved)
            self.assertEqual(rows, [])
            self.assertIsNotNone(err)

    def test_non_git_dir_stays_fail_closed_without_raising(self):
        mod = load_module()
        with tempfile.TemporaryDirectory() as tmp:
            plain = Path(tmp) / "plain-dir"
            plain.mkdir()
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("AESOP_REVIEW_LEDGER", None)
                resolved = mod.default_review_ledger_path(checkout_root=plain)
            self.assertEqual(resolved, plain.resolve() / ".aesop-review" / "ledger.jsonl")
            self.assertFalse(resolved.exists())

    def test_inherited_git_env_vars_cannot_hijack_worktree_ledger(self):
        mod = load_module()
        with tempfile.TemporaryDirectory() as tmp:
            main_repo, wt_repo = self._init_repo_with_worktree(tmp, name="main-repo", wt_name="wt-repo")
            other_repo, _ = self._init_repo_with_worktree(tmp, name="other-repo", wt_name="other-wt")
            primary_ledger = main_repo / ".aesop-review" / "ledger.jsonl"
            primary_ledger.parent.mkdir(parents=True, exist_ok=True)
            write_ledger(primary_ledger, [ledger_row(1565, HEAD_A, "APPROVED", repo="acme/repo")])
            other_ledger = other_repo / ".aesop-review" / "ledger.jsonl"
            other_ledger.parent.mkdir(parents=True, exist_ok=True)
            write_ledger(other_ledger, [ledger_row(9999, HEAD_B, "APPROVED", repo="other/repo")])
            hijack = {
                "GIT_DIR": str(other_repo / ".git"),
                "GIT_WORK_TREE": str(other_repo),
                "GIT_COMMON_DIR": str(other_repo / ".git"),
                "GIT_INDEX_FILE": str(other_repo / ".git" / "index"),
            }
            with patch.dict(os.environ, hijack, clear=False):
                os.environ.pop("AESOP_REVIEW_LEDGER", None)
                resolved = mod.default_review_ledger_path(checkout_root=wt_repo)
            self.assertEqual(resolved.resolve(), primary_ledger.resolve())


class TestDualReviewLedgerFallback(PrSweepTestCase):
    """Dual-ledger resolution: primary/worktree checkout ledger(s) plus
    ~/.aesop-review/ledger.jsonl fallback. Missing ledgers do not block reading
    another ledger, but any unreadable ledger, git-lookup failure, or ledger
    disagreement (any latest non-approving row for exact (repo, pr, head)) fails
    closed. Explicit AESOP_REVIEW_LEDGER stays isolated."""

    def _clean_git_env(self):
        env = dict(os.environ)
        for var in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE"):
            env.pop(var, None)
        env.update({
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        })
        return env

    def _init_git_repo(self, name="checkout", wt_name=None):
        main_repo = Path(self._tmp.name) / name
        main_repo.mkdir(parents=True, exist_ok=True)
        env = self._clean_git_env()
        subprocess.run(["git", "-C", str(main_repo), "init", "-b", "main"],
                       check=True, capture_output=True, encoding="utf-8", errors="replace",
                       stdin=subprocess.DEVNULL, env=env)
        (main_repo / "README.md").write_text("hi\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(main_repo), "add", "README.md"],
                       check=True, capture_output=True, encoding="utf-8", errors="replace",
                       stdin=subprocess.DEVNULL, env=env)
        subprocess.run(["git", "-C", str(main_repo), "-c", "commit.gpgSign=false", "commit", "-m", "init"],
                       check=True, capture_output=True, encoding="utf-8", errors="replace",
                       stdin=subprocess.DEVNULL, env=env)
        if wt_name:
            wt_repo = Path(self._tmp.name) / wt_name
            subprocess.run(["git", "-C", str(main_repo), "worktree", "add", "-b", "feat/wt", str(wt_repo)],
                           check=True, capture_output=True, encoding="utf-8", errors="replace",
                           stdin=subprocess.DEVNULL, env=env)
            return main_repo.resolve(), wt_repo.resolve()
        return main_repo.resolve()

    def _resolve_paths(self, checkout_root, home_dir):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AESOP_REVIEW_LEDGER", None)
            return self.module.default_review_ledger_paths(checkout_root=checkout_root, home_dir=home_dir)

    def _run_with_ledger(self, fake, ledger_or_resolver):
        queue_path = Path(self._tmp.name) / "signal-hub-queue.jsonl"
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err), \
                patch.object(self.module, "gh", fake):
            actions = self.module.build_plan(fake.prs, fake.repo, self.now, queue_path,
                                             review_ledger=ledger_or_resolver)
            arm_recheck = self.module.make_arm_recheck(fake.repo, fake.default_branch, ledger_or_resolver)
            lines, results = self.module.execute_plan(actions, fake.repo, False, queue_path,
                                                      arm_recheck=arm_recheck)
        return actions, lines, results, out.getvalue(), err.getvalue()

    def test_home_ledger_fallback_when_primary_lacks_row(self):
        wt_repo = self._init_git_repo("checkout")
        fake_home = Path(self._tmp.name) / "home"
        primary_ledger = wt_repo / ".aesop-review" / "ledger.jsonl"
        home_ledger = fake_home / ".aesop-review" / "ledger.jsonl"
        primary_ledger.parent.mkdir(parents=True, exist_ok=True)
        home_ledger.parent.mkdir(parents=True, exist_ok=True)
        write_ledger(primary_ledger, [ledger_row(999, HEAD_B, "APPROVED", repo="acme/repo")])
        write_ledger(home_ledger, [ledger_row(1569, HEAD_A, "APPROVED", repo="acme/repo")])
        pr = make_pr(1569, auto_merge=False, head=HEAD_A, now=self.now)
        other_pr = make_pr(999, auto_merge=False, head=HEAD_A, now=self.now)
        fake = FakeGh([pr, other_pr])
        paths = self._resolve_paths(wt_repo, fake_home)
        self.assertEqual([p.resolve() for p in paths],
                         [primary_ledger.resolve(), home_ledger.resolve()])
        _, lines, results, _, err = self._run_with_ledger(fake, paths)
        self.assertEqual(err, "")
        self.assertEqual(results["armed"], 1)
        merges = fake.calls_matching("pr", "merge")
        self.assertEqual(len(merges), 1, fake.calls)
        self.assertIn("1569", merges[0])
        self.assertNotIn("999", merges[0])
        self.assertEqual(merges[0][merges[0].index("--match-head-commit") + 1], HEAD_A)
        self.assertTrue(any("HOLD #999" in ln for ln in lines), lines)

    def test_home_ledger_fallback_when_primary_absent(self):
        main_repo, wt_repo = self._init_git_repo("main-absent", wt_name="wt-absent")
        fake_home = Path(self._tmp.name) / "home"
        home_ledger = fake_home / ".aesop-review" / "ledger.jsonl"
        home_ledger.parent.mkdir(parents=True, exist_ok=True)
        write_ledger(home_ledger, [ledger_row(1569, HEAD_A, "APPROVED", repo="acme/repo")])
        pr = make_pr(1569, auto_merge=False, head=HEAD_A, now=self.now)
        fake = FakeGh([pr])
        argv = ["--repo", fake.repo, "--queue-path", str(self.queue_path)]
        out, err = io.StringIO(), io.StringIO()
        orig_paths = self.module.default_review_ledger_paths
        resolver = lambda **_kw: orig_paths(checkout_root=wt_repo, home_dir=fake_home)
        with patch.dict(os.environ, {}, clear=False), \
                patch.object(self.module, "default_review_ledger_paths", side_effect=resolver), \
                patch.object(self.module, "gh", fake), \
                redirect_stdout(out), redirect_stderr(err):
            os.environ.pop("AESOP_REVIEW_LEDGER", None)
            rc = self.module.main(argv)
        self.assertEqual(rc, 0)
        self.assertEqual([ln for ln in err.getvalue().splitlines() if "AESOP_REVIEW_LEDGER" in ln], [])
        merges = fake.calls_matching("pr", "merge")
        self.assertEqual(len(merges), 1, fake.calls)
        self.assertIn("--auto", merges[0])
        self.assertFalse((main_repo / ".aesop-review" / "ledger.jsonl").exists())

    def test_ledger_disagreement_fails_closed_in_both_directions(self):
        main_repo, wt_repo = self._init_git_repo("main-disagree", wt_name="wt-disagree")
        fake_home = Path(self._tmp.name) / "home"
        wt_ledger = wt_repo / ".aesop-review" / "ledger.jsonl"
        primary_ledger = main_repo / ".aesop-review" / "ledger.jsonl"
        home_ledger = fake_home / ".aesop-review" / "ledger.jsonl"
        for lp in (wt_ledger, primary_ledger, home_ledger):
            lp.parent.mkdir(parents=True, exist_ok=True)
        paths = self._resolve_paths(wt_repo, fake_home)
        self.assertEqual([p.resolve() for p in paths],
                         [wt_ledger.resolve(), primary_ledger.resolve(), home_ledger.resolve()])

        disagreement_cases = [
            ("primary CHANGES_REQUESTED, home APPROVED",
             [], [ledger_row(1569, HEAD_A, "CHANGES_REQUESTED"), ledger_row(1570, HEAD_A, "CHANGES_REQUESTED")],
             [ledger_row(1569, HEAD_A, "APPROVED"), ledger_row(1570, HEAD_A, "APPROVED")]),
            ("primary APPROVED, home CHANGES_REQUESTED",
             [], [ledger_row(1569, HEAD_A, "APPROVED"), ledger_row(1570, HEAD_A, "APPROVED")],
             [ledger_row(1569, HEAD_A, "CHANGES_REQUESTED"), ledger_row(1570, HEAD_A, "CHANGES_REQUESTED")]),
            ("worktree APPROVED, primary CHANGES_REQUESTED, home absent",
             [ledger_row(1569, HEAD_A, "APPROVED"), ledger_row(1570, HEAD_A, "APPROVED")],
             [ledger_row(1569, HEAD_A, "CHANGES_REQUESTED"), ledger_row(1570, HEAD_A, "CHANGES_REQUESTED")],
             None),
        ]
        for label, wt_rows, pri_rows, home_rows in disagreement_cases:
            with self.subTest(case=label):
                write_ledger(wt_ledger, wt_rows)
                write_ledger(primary_ledger, pri_rows)
                if home_rows is None and home_ledger.exists():
                    home_ledger.unlink()
                elif home_rows is not None:
                    write_ledger(home_ledger, home_rows)
                fake = FakeGh([
                    make_pr(1569, auto_merge=False, head=HEAD_A, now=self.now),
                    make_pr(1570, auto_merge=True, head=HEAD_A, now=self.now),
                ])
                _, lines, results, _, _ = self._run_with_ledger(fake, paths)
                self.assertEqual(results["armed"], 0, lines)
                self.assertEqual(results["disarmed"], 1, lines)
                self.assertEqual([c for c in fake.calls_matching("pr", "merge") if "--auto" in c], [])
                self.assertTrue(any("HOLD #1569" in ln for ln in lines), lines)

    def test_git_lookup_failure_fails_closed(self):
        wt_repo = self._init_git_repo("checkout-gitfail")
        plain_dir = Path(self._tmp.name) / "not-a-git-repo"
        plain_dir.mkdir()
        fake_home = Path(self._tmp.name) / "home"
        home_ledger = fake_home / ".aesop-review" / "ledger.jsonl"
        home_ledger.parent.mkdir(parents=True, exist_ok=True)
        write_ledger(home_ledger, [ledger_row(1569, HEAD_A, "APPROVED", repo="acme/repo")])

        def check_fail_closed(resolver_fn):
            fake = FakeGh([
                make_pr(1569, auto_merge=False, head=HEAD_A, now=self.now),
                make_pr(1570, auto_merge=True, head=HEAD_B, now=self.now),
            ])
            _, lines, results, _, err = self._run_with_ledger(fake, resolver_fn)
            self.assertEqual(results["armed"], 0)
            self.assertEqual(results["disarmed"], 1)
            self.assertEqual([c for c in fake.calls_matching("pr", "merge") if "--auto" in c], [])
            self.assertTrue(any("HOLD #1569" in ln for ln in lines), lines)
            self.assertIn("AESOP_REVIEW_LEDGER", err)

        with self.subTest(failure="non-git directory"):
            check_fail_closed(lambda: self._resolve_paths(plain_dir, fake_home))

        with self.subTest(failure="git OSError"):
            with patch.object(self.module.subprocess, "run", side_effect=OSError("git gone")):
                check_fail_closed(lambda: self._resolve_paths(wt_repo, fake_home))

        with self.subTest(failure="git TimeoutExpired"):
            with patch.object(self.module.subprocess, "run",
                              side_effect=subprocess.TimeoutExpired(["git"], 10)):
                check_fail_closed(lambda: self._resolve_paths(wt_repo, fake_home))

    def test_recheck_before_arm_reresolves_ledger_paths(self):
        wt_repo = self._init_git_repo("checkout-reresolve")
        fake_home = Path(self._tmp.name) / "home"
        home_ledger = fake_home / ".aesop-review" / "ledger.jsonl"
        revoking_ledger = Path(self._tmp.name) / "late-primary" / ".aesop-review" / "ledger.jsonl"
        home_ledger.parent.mkdir(parents=True, exist_ok=True)
        revoking_ledger.parent.mkdir(parents=True, exist_ok=True)
        write_ledger(home_ledger, [ledger_row(1569, HEAD_A, "APPROVED", repo="acme/repo")])
        write_ledger(revoking_ledger, [ledger_row(1569, HEAD_A, "CHANGES_REQUESTED", repo="acme/repo")])

        pr = make_pr(1569, auto_merge=False, head=HEAD_A, now=self.now)
        fake = FakeGh([pr])
        orig_paths = self.module.default_review_ledger_paths
        state = {"calls": 0}

        def dynamic_resolver(**_kw):
            state["calls"] += 1
            base = orig_paths(checkout_root=wt_repo, home_dir=fake_home)
            if state["calls"] >= 2:
                return [revoking_ledger] + base
            return base

        argv = ["--repo", fake.repo, "--queue-path", str(self.queue_path)]
        out, err = io.StringIO(), io.StringIO()
        with patch.dict(os.environ, {}, clear=False), \
                patch.object(self.module, "default_review_ledger_paths", side_effect=dynamic_resolver), \
                patch.object(self.module, "gh", fake), \
                redirect_stdout(out), redirect_stderr(err):
            os.environ.pop("AESOP_REVIEW_LEDGER", None)
            rc = self.module.main(argv)
        self.assertEqual(rc, 0)
        self.assertGreaterEqual(state["calls"], 2)
        self.assertEqual([c for c in fake.calls_matching("pr", "merge") if "--auto" in c], [], out.getvalue())
        self.assertIn("HOLD #1569 (re-check before arm:", out.getvalue())

    def test_corrupt_or_unreadable_existing_ledger_fails_closed(self):
        wt_repo = self._init_git_repo("checkout-unreadable")
        fake_home = Path(self._tmp.name) / "home"
        primary_ledger = wt_repo / ".aesop-review" / "ledger.jsonl"
        home_ledger = fake_home / ".aesop-review" / "ledger.jsonl"
        primary_ledger.parent.mkdir(parents=True, exist_ok=True)
        home_ledger.parent.mkdir(parents=True, exist_ok=True)
        paths = self._resolve_paths(wt_repo, fake_home)

        cases = [
            ("corrupt primary with valid home APPROVED", "{not json\n",
             json.dumps(ledger_row(1569, HEAD_A, "APPROVED", repo="acme/repo")) + "\n"),
            ("valid primary APPROVED with corrupt home",
             json.dumps(ledger_row(1569, HEAD_A, "APPROVED", repo="acme/repo")) + "\n", "{not json\n"),
        ]
        for label, primary_txt, home_txt in cases:
            with self.subTest(case=label):
                primary_ledger.write_text(primary_txt, encoding="utf-8")
                home_ledger.write_text(home_txt, encoding="utf-8")
                fake = FakeGh([
                    make_pr(1569, auto_merge=False, head=HEAD_A, now=self.now),
                    make_pr(1570, auto_merge=True, head=HEAD_B, now=self.now),
                ])
                _, lines, results, _, err = self._run_with_ledger(fake, paths)
                self.assertEqual(results["armed"], 0)
                self.assertEqual(results["disarmed"], 1)
                self.assertEqual([c for c in fake.calls_matching("pr", "merge") if "--auto" in c], [])
                self.assertTrue(any("HOLD #1569" in ln for ln in lines), lines)
                self.assertIn("AESOP_REVIEW_LEDGER", err)

        with self.subTest(case="IsADirectoryError / directory at primary ledger path with valid home APPROVED"):
            write_ledger(home_ledger, [ledger_row(1569, HEAD_A, "APPROVED", repo="acme/repo")])
            if primary_ledger.exists():
                primary_ledger.unlink()
            primary_ledger.mkdir()
            try:
                fake = FakeGh([
                    make_pr(1569, auto_merge=False, head=HEAD_A, now=self.now),
                    make_pr(1570, auto_merge=True, head=HEAD_B, now=self.now),
                ])
                _, lines, results, _, err = self._run_with_ledger(fake, paths)
                self.assertEqual(results["armed"], 0)
                self.assertEqual(results["disarmed"], 1)
                self.assertTrue(any("HOLD #1569" in ln for ln in lines), lines)
                self.assertIn("AESOP_REVIEW_LEDGER", err)
            finally:
                primary_ledger.rmdir()

        with self.subTest(case="PermissionError reading existing regular primary ledger with valid home APPROVED"):
            write_ledger(primary_ledger, [ledger_row(1569, HEAD_A, "APPROVED", repo="acme/repo")])
            write_ledger(home_ledger, [ledger_row(1569, HEAD_A, "APPROVED", repo="acme/repo")])
            orig_read_text = Path.read_text

            def read_text_eacces(self_p, *args, **kwargs):
                if self_p == primary_ledger:
                    raise PermissionError("EACCES: cannot read primary ledger")
                return orig_read_text(self_p, *args, **kwargs)

            fake = FakeGh([
                make_pr(1569, auto_merge=False, head=HEAD_A, now=self.now),
                make_pr(1570, auto_merge=True, head=HEAD_B, now=self.now),
            ])
            with patch.object(Path, "read_text", read_text_eacces):
                _, lines, results, _, err = self._run_with_ledger(fake, paths)
            self.assertEqual(results["armed"], 0)
            self.assertEqual(results["disarmed"], 1)
            self.assertTrue(any("HOLD #1569" in ln for ln in lines), lines)
            self.assertIn("AESOP_REVIEW_LEDGER", err)

        with self.subTest(case="OSError in default_review_ledger_path exists() fails closed without aborting"):
            with patch.dict(os.environ, {}, clear=False), \
                    patch("pathlib.Path.exists", side_effect=PermissionError("stat denied")):
                os.environ.pop("AESOP_REVIEW_LEDGER", None)
                path = self.module.default_review_ledger_path(checkout_root=wt_repo)
            self.assertEqual(path, wt_repo / ".aesop-review" / "ledger.jsonl")
            orig_read_text = Path.read_text

            def read_text_denied(self_p, *args, **kwargs):
                if self_p == path:
                    raise PermissionError("read denied")
                return orig_read_text(self_p, *args, **kwargs)

            fake = FakeGh([
                make_pr(1569, auto_merge=False, head=HEAD_A, now=self.now),
                make_pr(1570, auto_merge=True, head=HEAD_B, now=self.now),
            ])
            with patch.object(Path, "read_text", read_text_denied):
                _, lines, results, _, err = self._run_with_ledger(fake, path)
            self.assertEqual(results["armed"], 0)
            self.assertEqual(results["disarmed"], 1)
            self.assertTrue(any("HOLD #1569" in ln for ln in lines), lines)
            self.assertIn("AESOP_REVIEW_LEDGER", err)

    def test_explicit_env_ledger_stays_isolated(self):
        wt_repo = self._init_git_repo("checkout-env")
        fake_home = Path(self._tmp.name) / "home"
        primary_ledger = wt_repo / ".aesop-review" / "ledger.jsonl"
        home_ledger = fake_home / ".aesop-review" / "ledger.jsonl"
        primary_ledger.parent.mkdir(parents=True, exist_ok=True)
        home_ledger.parent.mkdir(parents=True, exist_ok=True)
        write_ledger(primary_ledger, [ledger_row(1569, HEAD_A, "APPROVED", repo="acme/repo")])
        write_ledger(home_ledger, [ledger_row(1569, HEAD_A, "APPROVED", repo="acme/repo")])
        explicit_empty = Path(self._tmp.name) / "explicit-empty.jsonl"
        write_ledger(explicit_empty, [])
        with patch.dict(os.environ, {"AESOP_REVIEW_LEDGER": str(explicit_empty)}):
            paths = self.module.default_review_ledger_paths(checkout_root=wt_repo, home_dir=fake_home)
        self.assertEqual(paths, [explicit_empty])
        fake = FakeGh([make_pr(1569, auto_merge=False, head=HEAD_A, now=self.now)])
        _, _, results, _, _ = self._run_with_ledger(fake, paths)
        self.assertEqual(results["armed"], 0)

    def test_missing_both_ledgers_fails_closed(self):
        wt_repo = self._init_git_repo("checkout-missingboth")
        fake_home = Path(self._tmp.name) / "home"
        fake_home.mkdir()
        paths = self._resolve_paths(wt_repo, fake_home)
        self.assertEqual(len(paths), 2)
        fake = FakeGh([
            make_pr(1569, auto_merge=False, head=HEAD_A, now=self.now),
            make_pr(1570, auto_merge=True, head=HEAD_B, now=self.now),
        ])
        _, _, results, _, err = self._run_with_ledger(fake, paths)
        self.assertEqual(results["armed"], 0)
        self.assertEqual(results["disarmed"], 1)
        self.assertIn("AESOP_REVIEW_LEDGER", err)

    def test_dangling_home_symlink_to_absent_primary_fails_closed(self):
        main_repo, wt_repo = self._init_git_repo("main-dangling", wt_name="wt-dangling")
        fake_home = Path(self._tmp.name) / "home"
        wt_ledger = wt_repo / ".aesop-review" / "ledger.jsonl"
        primary_ledger = main_repo / ".aesop-review" / "ledger.jsonl"
        home_ledger = fake_home / ".aesop-review" / "ledger.jsonl"
        wt_ledger.parent.mkdir(parents=True, exist_ok=True)
        home_ledger.parent.mkdir(parents=True, exist_ok=True)
        write_ledger(wt_ledger, [ledger_row(1569, HEAD_A, "APPROVED", repo="acme/repo")])
        # Keep primary_ledger absent; make home_ledger a dangling symlink targeting primary_ledger.
        used_real_symlink = False
        try:
            os.symlink(str(primary_ledger), str(home_ledger))
            used_real_symlink = True
        except OSError:
            pass

        orig_resolve = Path.resolve
        orig_lstat = os.lstat

        def sim_resolve(self_p, strict=False):
            if self_p == home_ledger:
                return orig_resolve(primary_ledger, strict=strict)
            return orig_resolve(self_p, strict=strict)

        def sim_lstat(target, *args, **kwargs):
            if Path(target) == home_ledger:
                return orig_lstat(wt_repo)
            return orig_lstat(target, *args, **kwargs)

        def run_case():
            paths = self._resolve_paths(wt_repo, fake_home)
            self.assertIn(home_ledger, paths)
            fake = FakeGh([
                make_pr(1569, auto_merge=False, head=HEAD_A, now=self.now),
                make_pr(1570, auto_merge=True, head=HEAD_B, now=self.now),
            ])
            _, lines, results, _, err = self._run_with_ledger(fake, paths)
            self.assertEqual(results["armed"], 0, lines)
            self.assertEqual(results["disarmed"], 1, lines)
            self.assertTrue(any("HOLD #1569" in ln for ln in lines), lines)
            self.assertIn("AESOP_REVIEW_LEDGER", err)

        if used_real_symlink:
            run_case()
        else:
            with patch.object(Path, "resolve", sim_resolve), \
                    patch("os.lstat", sim_lstat):
                run_case()

    def test_file_not_found_race_confirmed_with_lstat_fails_closed(self):
        wt_repo = self._init_git_repo("checkout-fnfrace")
        fake_home = Path(self._tmp.name) / "home"
        primary_ledger = wt_repo / ".aesop-review" / "ledger.jsonl"
        home_ledger = fake_home / ".aesop-review" / "ledger.jsonl"
        home_ledger.parent.mkdir(parents=True, exist_ok=True)
        write_ledger(home_ledger, [ledger_row(1569, HEAD_A, "APPROVED", repo="acme/repo")])
        paths = self._resolve_paths(wt_repo, fake_home)
        orig_read_text = Path.read_text
        orig_lstat = os.lstat

        def read_text_race(self_p, *args, **kwargs):
            if self_p == primary_ledger:
                raise FileNotFoundError(2, "No such file or directory", str(primary_ledger))
            return orig_read_text(self_p, *args, **kwargs)

        race_cases = [
            ("lstat succeeds after read_text FileNotFoundError (symlink/file race)",
             lambda p: orig_lstat(wt_repo) if Path(p) == primary_ledger else orig_lstat(p)),
            ("lstat raises PermissionError after read_text FileNotFoundError",
             lambda p: (_ for _ in ()).throw(PermissionError("lstat denied"))
             if Path(p) == primary_ledger else orig_lstat(p)),
        ]
        for label, lstat_fn in race_cases:
            with self.subTest(case=label):
                fake = FakeGh([
                    make_pr(1569, auto_merge=False, head=HEAD_A, now=self.now),
                    make_pr(1570, auto_merge=True, head=HEAD_B, now=self.now),
                ])
                with patch.object(Path, "is_symlink", return_value=False), \
                        patch.object(Path, "read_text", read_text_race), \
                        patch("os.lstat", lstat_fn):
                    _, lines, results, _, err = self._run_with_ledger(fake, paths)
                self.assertEqual(results["armed"], 0, lines)
                self.assertEqual(results["disarmed"], 1, lines)
                self.assertTrue(any("HOLD #1569" in ln for ln in lines), lines)
                self.assertIn("AESOP_REVIEW_LEDGER", err)

    def test_warn_formatter_does_not_reinvoke_resolver(self):
        wt_repo = self._init_git_repo("checkout-once")
        fake_home = Path(self._tmp.name) / "home"
        fake_home.mkdir()
        orig_paths = self.module.default_review_ledger_paths
        calls = {"n": 0}

        def counting_resolver():
            calls["n"] += 1
            return orig_paths(checkout_root=wt_repo, home_dir=fake_home)

        fake = FakeGh([make_pr(1569, auto_merge=False, head=HEAD_A, now=self.now)])
        _, _, results, _, err = self._run_with_ledger(fake, counting_resolver)
        self.assertEqual(calls["n"], 1)
        self.assertEqual(results["armed"], 0)
        self.assertIn("AESOP_REVIEW_LEDGER", err)
        self.assertIn(str((wt_repo / ".aesop-review" / "ledger.jsonl").name), err)


class TestNoChecksIsolationAndRepoDedup(PrSweepTestCase):
    def test_no_checks_holds_only_affected_pr_retains_conflict_and_keeps_others_moving(self):
        pr1 = make_pr(1572, auto_merge=True, merge_state="DIRTY", head="1" * 40, now=self.now)
        pr2 = make_pr(1599, auto_merge=False, merge_state="DIRTY", head="2" * 40, now=self.now)
        pr3 = make_pr(1605, auto_merge=False, merge_state="CLEAN", head="3" * 40, now=self.now)
        fake = FakeGh([pr1, pr2, pr3], checks_by_pr={
            1572: [{"name": "ci", "bucket": "pass"}],
            1599: {"error": "no checks reported on the 'fix/receipt-actor-identity' branch", "rc": 1},
            1605: [{"name": "ci", "bucket": "pass"}],
        })
        out = io.StringIO()
        with redirect_stdout(out):
            rc = self.run_sweep(fake)
        self.assertEqual(rc, 0, out.getvalue())
        self.assertIn("HOLD #1599", out.getvalue())
        self.assertIn("no checks reported", out.getvalue().lower())
        armed = [c[2] for c in fake.calls_matching("pr", "merge") if "--auto" in c]
        self.assertEqual(armed, ["1605"])
        events = [json.loads(l) for l in self.queue_path.read_text(encoding="utf-8").splitlines() if l.strip()]
        self.assertEqual({(e["pr"], e["type"]) for e in events}, {(1572, "pr.dirty"), (1599, "pr.dirty")})

    def test_no_checks_distinct_from_exempt_systemic_error_aborts_and_recheck_blocks(self):
        pr_ok = make_pr(10, auto_merge=False, head="a" * 40, now=self.now)
        fake_ex = FakeGh([pr_ok], fail_on={("pr", "checks"): "no required checks reported on the 'f' branch"})
        self.assertEqual(self.run_sweep(fake_ex), 0)
        self.assertEqual(len(fake_ex.calls_matching("pr", "merge")), 1)
        pr_bad = make_pr(12, auto_merge=False, head="b" * 40, now=self.now)
        fake_err = FakeGh([pr_ok, pr_bad], checks_by_pr={
            10: [{"name": "ci", "bucket": "pass"}],
            12: {"error": "HTTP 502: bad gateway", "rc": 1},
        })
        with redirect_stderr(io.StringIO()):
            self.assertEqual(self.run_sweep(fake_err), 3)
        self.assertEqual(fake_err.calls_matching("pr", "merge"), [])
        write_ledger(self.ledger_path, [ledger_row(10, "a" * 40, "APPROVED", repo="acme/repo")])
        fake_nc = FakeGh([pr_ok], checks_by_pr={10: {"error": "no checks reported on the 'f' branch", "rc": 1}})
        with patch.object(self.module, "gh", fake_nc):
            ok, _head, reason = self.module.recheck_before_arm(
                10, "a" * 40, repo="acme/repo", trunk="main", ledger_path=self.ledger_path)
        self.assertFalse(ok)
        self.assertIn("no checks", reason.lower())

    def test_signal_dedup_keys_by_repo_pr_head_and_event_type(self):
        head = "c" * 40
        red_check = [{"name": "ci", "bucket": "fail", "startedAt": iso(60, self.now)}]
        for repo in ("acme/repo-a", "acme/repo-b", "ACME/REPO-A"):
            pr = make_pr(42, auto_merge=True, merge_state="DIRTY", head=head, now=self.now)
            fake = FakeGh([pr], repo=repo, checks_by_pr={42: red_check})
            self.assertEqual(self.run_sweep(fake), 0)
        events = [json.loads(l) for l in self.queue_path.read_text(encoding="utf-8").splitlines() if l.strip()]
        self.assertEqual(len(events), 4, events)
        self.assertEqual({(e["repo"].lower(), e["pr"], e["head"], e["type"]) for e in events}, {
            ("acme/repo-a", 42, head, "pr.dirty"), ("acme/repo-a", 42, head, "pr.red"),
            ("acme/repo-b", 42, head, "pr.dirty"), ("acme/repo-b", 42, head, "pr.red"),
        })

    def test_held_behind_prs_excluded_before_behind_cap(self):
        prs = [
            make_pr(201, auto_merge=False, merge_state="BEHIND", created_min_ago=400, updated_min_ago=60, now=self.now),
            make_pr(202, auto_merge=False, merge_state="BEHIND", labels=["hold"], created_min_ago=300, updated_min_ago=60, now=self.now),
            make_pr(203, merge_state="BEHIND", created_min_ago=200, updated_min_ago=60, now=self.now),
            make_pr(204, merge_state="BEHIND", created_min_ago=100, updated_min_ago=60, now=self.now),
        ]
        fake = FakeGh(prs, checks_by_pr={
            201: {"error": "no checks reported on the 'f' branch", "rc": 1},
            202: [{"name": "ci", "bucket": "pass"}],
            203: [{"name": "ci", "bucket": "pass"}],
            204: [{"name": "ci", "bucket": "pass"}],
        })
        out = io.StringIO()
        with redirect_stdout(out):
            rc = self.run_sweep(fake, behind_cap=2, extra_argv=["--json"])
        self.assertEqual(rc, 0, out.getvalue())
        summary = json.loads(out.getvalue()[out.getvalue().index("{"):])
        behind_lines = [l for l in summary["plan"] if l.startswith("BEHIND #")]
        self.assertEqual([l.split()[1] for l in behind_lines], ["#203", "#204"], summary["plan"])
        self.assertEqual(summary["results"]["behind_refused"], 2, summary)
        self.assertTrue(any(l.startswith("HOLD #201") and "no checks reported" in l for l in summary["plan"]))
        self.assertTrue(any(l.startswith("HOLD #202") for l in summary["plan"]))

    def test_no_checks_on_stacked_and_disarm_prs_leaves_behind_slot_for_checked_pr(self):
        prs = [
            make_pr(201, merge_state="BEHIND", created_min_ago=300, now=self.now,
                    auto_merge=False, base="feature-203"),
            make_pr(202, merge_state="BEHIND", created_min_ago=200, now=self.now),
            make_pr(203, merge_state="BEHIND", created_min_ago=100, now=self.now),
        ]
        no_checks = {"error": "no checks reported", "rc": 1}
        fake = FakeGh(prs, checks_by_pr={201: no_checks, 202: no_checks,
                                         203: [{"name": "ci", "bucket": "pass"}]})
        write_ledger(self.ledger_path, [ledger_row(203, prs[2]["headRefOid"], "APPROVED")])
        with patch.object(self.module, "gh", fake):
            actions = self.module.build_plan(prs, fake.repo, self.now, self.queue_path,
                                             behind_cap=1, review_ledger=self.ledger_path)
        self.assertCountEqual([(a["pr"], a["kind"]) for a in actions],
                              [(201, "stacked"), (202, "disarm"), (203, "behind")])

    def test_malformed_queue_repo_warns_with_line_number_and_does_not_abort(self):
        head = "d" * 40
        self.queue_path.write_text(
            json.dumps({"type": "pr.dirty", "repo": 12345, "pr": 42, "head": head}) + "\n"
            + json.dumps({"type": "pr.red", "repo": ["bad"], "pr": 42, "head": head}) + "\n",
            encoding="utf-8",
        )
        pr = make_pr(42, auto_merge=True, merge_state="DIRTY", head=head, now=self.now)
        fake = FakeGh([pr], repo="acme/repo-a",
                      checks_by_pr={42: [{"name": "ci", "bucket": "fail", "startedAt": iso(60, self.now)}]})
        err = io.StringIO()
        with redirect_stderr(err):
            rc = self.run_sweep(fake)
        self.assertEqual(rc, 0, err.getvalue())
        self.assertIn("line 1", err.getvalue())
        self.assertIn("line 2", err.getvalue())
        events = [json.loads(l) for l in self.queue_path.read_text(encoding="utf-8").splitlines() if l.strip()]
        a_events = [(e["repo"], e["pr"], e["type"]) for e in events if e.get("repo") == "acme/repo-a"]
        self.assertEqual(set(a_events), {("acme/repo-a", 42, "pr.dirty"), ("acme/repo-a", 42, "pr.red")})


class TestReposManifestLoaderAndGuards(PrSweepTestCase):
    def test_manifest_rejects_explicit_null_hold_lists(self):
        path = Path(self._tmp.name) / "repos.json"
        for field in ("held_matt_prs", "held_prs", "prs"):
            with self.subTest(field=field):
                path.write_text(json.dumps([{"repo": "acme/a", field: None}]), encoding="utf-8")
                with self.assertRaisesRegex(self.module.ManifestError, field):
                    self.module.load_repos_manifest(path)

    def test_list_open_prs_requires_merge_state_and_nullable_auto_merge_request(self):
        row = make_pr(11, auto_merge=False)
        with patch.object(self.module, "gh", return_value=[row]):
            self.assertEqual(self.module.list_open_prs("acme/a"), [row])
        for field, invalid_values in (("mergeStateStatus", [None, "", 1]), ("autoMergeRequest", [False, []])):
            missing = row.copy()
            del missing[field]
            for bad in [missing] + [dict(row, **{field: v}) for v in invalid_values]:
                with self.subTest(row=bad), patch.object(self.module, "gh", return_value=[row, bad]):
                    with self.assertRaisesRegex(self.module.GhError, field):
                        self.module.list_open_prs("acme/a")

    def test_manifest_rejects_null_held_matt_flag(self):
        path = Path(self._tmp.name) / "repos.json"
        path.write_text(json.dumps([{"repo": "acme/a", "held_matt": None}]), encoding="utf-8")
        with self.assertRaisesRegex(self.module.ManifestError, "held_matt must be a boolean"):
            self.module.load_repos_manifest(path)

    def test_list_open_prs_rejects_malformed_labels(self):
        for labels in ({"name": "held-matt"}, 1, None, ["held-matt"], [{}], [{"name": 1}]):
            row = {"number": 11, "labels": labels}
            with self.subTest(labels=labels), patch.object(self.module, "gh", return_value=[row]):
                with self.assertRaises(self.module.GhError):
                    self.module.list_open_prs("acme/a")

    def test_empty_repo_lists_rejected_but_all_excluded_manifest_is_valid(self):
        path = Path(self._tmp.name) / "repos.json"
        path.write_text(json.dumps([{"repo": "acme/old", "archived": True}]), encoding="utf-8")
        self.assertEqual(self.module.load_repos_manifest(path),
                         ([], [{"repo": "acme/old", "reason": "archived"}], []))
        for doc in ([], {"repos": []}):
            with self.subTest(doc=doc):
                path.write_text(json.dumps(doc), encoding="utf-8")
                with self.assertRaises(self.module.ManifestError):
                    self.module.load_repos_manifest(path)

    def test_unknown_pr_lifecycle_status_rejects_manifest(self):
        path = Path(self._tmp.name) / "repos.json"
        for field in ("status", "lifecycle_state", "state"):
            with self.subTest(field=field):
                repos = [{"repo": "acme/a", "prs": [{"pr": 10, field: "HELD_MAT"}]}]
                path.write_text(json.dumps(repos), encoding="utf-8")
                with self.assertRaises(self.module.ManifestError):
                    self.module.load_repos_manifest(path)

    def test_held_matt_disarms_unapproved_fresh_head_for_either_label_source(self):
        listed = make_pr(11, auto_merge=False, labels=["held-matt"], head=HEAD_A)
        fresh = make_pr(12, auto_merge=True, head=HEAD_B)
        fake = FakeGh([listed, fresh], view_by_pr={
            11: {"headRefOid": HEAD_B, "autoMergeRequest": fresh["autoMergeRequest"], "labels": []},
            12: {"labels": [{"name": "held-matt"}]},
        })
        out = io.StringIO()
        with redirect_stdout(out):
            rc = self.run_sweep(fake, verdicts=[ledger_row(11, HEAD_A, "APPROVED")])
        self.assertEqual(rc, 0)
        self.assertCountEqual([call[2:4] for call in fake.calls_matching("pr", "merge")],
                              [("11", "--disable-auto"), ("12", "--disable-auto")])
        for num in (11, 12):
            self.assertIn("HOLD #%d (HELD_MATT" % num, out.getvalue())

    def test_held_matt_disarms_approved_fresh_head_for_either_label_source(self):
        listed_hold = make_pr(13, auto_merge=False, labels=["held-matt"])
        fresh_hold = make_pr(14, auto_merge=True)
        fake = FakeGh([listed_hold, fresh_hold], view_by_pr={
            13: {"labels": [], "autoMergeRequest": fresh_hold["autoMergeRequest"]},
            14: {"labels": [{"name": "held-matt"}]},
        })
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(self.run_sweep(fake), 0)
        self.assertCountEqual([call[2:4] for call in fake.calls_matching("pr", "merge")],
                              [("13", "--disable-auto"), ("14", "--disable-auto")])
        for num in (13, 14):
            self.assertIn("HOLD #%d (HELD_MATT" % num, out.getvalue())
            self.assertIn("DISARM #%d (HELD_MATT" % num, out.getvalue())

    def test_load_repos_manifest_valid_schema_and_fail_closed_rejections(self):
        good = Path(self._tmp.name) / "repos.json"
        good.write_text(json.dumps({"default_owner": "acme", "repos": [
            {"name": "active-a", "held_matt_prs": [10],
             "prs": [{"pr": 11, "number": 11, "lifecycle_state": "HELD_MATT"}]},
            {"repo": "acme/active-b"},
            {"repo": "acme/old-arch", "archived": True},
            {"repo": "acme/old-rem", "status": "REMOVED"},
            {"repo": "acme/repo-held", "status": "HELD_MATT"},
        ]}), encoding="utf-8")
        active, excluded, held_repos = self.module.load_repos_manifest(good)
        self.assertEqual(active, [
            {"repo": "acme/active-a", "held_matt_prs": frozenset({10, 11})},
            {"repo": "acme/active-b", "held_matt_prs": frozenset()},
        ])
        self.assertEqual({e["repo"] for e in excluded}, {"acme/old-arch", "acme/old-rem"})
        self.assertEqual(held_repos, ["acme/repo-held"])
        for blank in ("", "   "):
            with self.assertRaises(self.module.ManifestError):
                self.module.load_repos_manifest(blank)
        bad_payloads = [
            None, "{bad", '{"repos":[],"repos":[]}', '{"repos":[{"repo":"acme/a","x":NaN}]}',
            '[{"name":"no-owner"}]', json.dumps([{"repo": "acme/a"}, {"repo": "ACME/A"}]),
            json.dumps([{"repo": "acme/a", "archived": "yes"}]),
            json.dumps([{"repo": "acme/a", "status": "BOGUS"}]),
            json.dumps([{"repo": "acme/a", "archived": True, "status": "ACTIVE"}]),
            json.dumps([{"repo": "acme/a", "held_matt_prs": [True]}]),
            json.dumps([{"repo": "acme/a", "name": "acme/b"}]),
            json.dumps([{"repo": "acme/a", "name": "b"}]),
            json.dumps([{"repo": "acme/a", "owner": "beta"}]),
            json.dumps([{"repo": "acme/a", "status": "ACTIVE", "lifecycle_state": "HELD_MATT"}]),
            json.dumps([{"repo": "acme/a", "archived": False, "isArchived": True}]),
            json.dumps([{"repo": "acme/a", "prs": [{"pr": 10, "number": 11, "held_matt": True}]}]),
        ]
        for idx, raw in enumerate(bad_payloads):
            p = Path(self._tmp.name) / ("bad_%d.json" % idx)
            if raw is not None:
                p.write_text(raw, encoding="utf-8")
            with self.assertRaises(self.module.ManifestError, msg=f"case {idx} must fail closed"):
                self.module.load_repos_manifest(p)

    def test_default_branch_reject_archived_and_list_open_prs_shape_guards(self):
        with patch.object(self.module, "gh", return_value={"defaultBranchRef": {"name": "main"}, "isArchived": False}):
            self.assertEqual(self.module.default_branch("acme/a", reject_archived=True), "main")
        for bad_view in (
            {"defaultBranchRef": {"name": "main"}, "isArchived": True},
            {"defaultBranchRef": {"name": "main"}, "isArchived": None},
            {"defaultBranchRef": {"name": "main"}, "isArchived": "false"},
            {"defaultBranchRef": {"name": "main"}},
            "not-a-dict",
        ):
            with patch.object(self.module, "gh", return_value=bad_view):
                with self.assertRaises(self.module.GhError, msg=repr(bad_view)):
                    self.module.default_branch("acme/a", reject_archived=True)
        for bad_list in ({}, "[]", [{"title": "missing-number"}], [{"number": True}]):
            with patch.object(self.module, "gh", return_value=bad_list):
                with self.assertRaises(self.module.GhError, msg=repr(bad_list)):
                    self.module.list_open_prs("acme/a")

    def test_held_matt_label_holds_pr_without_arming_or_signaling(self):
        pr_held = make_pr(11, auto_merge=False, merge_state="DIRTY", head="2" * 40,
                          labels=["held-matt"], now=self.now)
        pr_ok = make_pr(12, auto_merge=False, head="3" * 40, now=self.now)
        fake = FakeGh([pr_held, pr_ok])
        out = io.StringIO()
        with redirect_stdout(out):
            rc = self.run_sweep(fake)
        self.assertEqual(rc, 0, out.getvalue())
        self.assertIn("HOLD #11 (HELD_MATT", out.getvalue())
        self.assertEqual([c[2] for c in fake.calls_matching("pr", "merge")], ["12"])
        self.assertFalse(self.queue_path.exists())
        write_ledger(self.ledger_path, [ledger_row(11, "2" * 40, "APPROVED", repo="acme/repo")])
        with patch.object(self.module, "gh", fake):
            ok, _head, reason = self.module.recheck_before_arm(
                11, "2" * 40, repo="acme/repo", trunk="main", ledger_path=self.ledger_path)
        self.assertFalse(ok)
        self.assertIn("HELD_MATT", reason)


class MultiRepoFakeGh:
    def __init__(self, repos, *, auth_ok=True, on_second_view=None):
        self.repos, self.auth_ok, self.on_second_view = repos, auth_ok, on_second_view
        self.calls, self._view_counts = [], {}

    def _repo_from(self, args):
        if "--repo" in args: return args[args.index("--repo") + 1]
        if args[:2] == ("repo", "view") and len(args) >= 3 and not str(args[2]).startswith("-"): return args[2]
        return next(iter(self.repos))

    def __call__(self, *args):
        self.calls.append(args)
        if args[:2] == ("auth", "status"): return "" if self.auth_ok else {"error": "not logged in", "rc": 1}
        repo = self._repo_from(args); cfg = self.repos[repo]
        if args[:2] in cfg.get("fail_on", {}): return {"error": cfg["fail_on"][args[:2]], "rc": 1}
        if args[:2] == ("repo", "view"):
            res = {"nameWithOwner": repo, "defaultBranchRef": {"name": cfg.get("branch", "main")},
                   "isArchived": cfg.get("isArchived", False)}
            if cfg.get("omit_archived"): res.pop("isArchived", None)
            return res
        if args[:2] == ("pr", "list"):
            return cfg["raw_prs"] if "raw_prs" in cfg else cfg.get("prs", [])
        if args[:2] == ("pr", "view"):
            num = int(args[2]); key = (repo, num)
            self._view_counts[key] = self._view_counts.get(key, 0) + 1
            if self._view_counts[key] == 2 and self.on_second_view: self.on_second_view(repo, num)
            if num in cfg.get("view_by_pr", {}): return cfg["view_by_pr"][num]
            listed = next((p for p in cfg.get("prs", []) if p["number"] == num), {})
            return {"state": listed.get("state", "OPEN"), "isDraft": listed.get("isDraft", False),
                    "baseRefName": listed.get("baseRefName", "main"), "headRefOid": listed.get("headRefOid", ""),
                    "autoMergeRequest": listed.get("autoMergeRequest"), "labels": listed.get("labels", []),
                    "statusCheckRollup": [{"name": "ci", "conclusion": "SUCCESS"}], "commits": [], "comments": []}
        if args[:2] == ("pr", "checks"): return cfg.get("checks_by_pr", {}).get(int(args[2]), [])
        return ""

    def calls_matching(self, *prefix): return [c for c in self.calls if c[:len(prefix)] == prefix]


class TestReposManifestMultiRepo(PrSweepTestCase):
    def _run_manifest(self, fake, manifest_path, verdicts, extra_argv=None, flush_mock=None):
        write_ledger(self.ledger_path, verdicts)
        argv = ["--repos-manifest", str(manifest_path), "--queue-path", str(self.queue_path)] + list(extra_argv or [])
        out, err = io.StringIO(), io.StringIO()
        flusher = flush_mock if flush_mock is not None else (lambda: None)
        with patch.dict(os.environ, {"AESOP_REVIEW_LEDGER": str(self.ledger_path)}), \
                patch.object(self.module, "gh", fake), \
                patch.object(self.module, "_flush_receipts_if_possible", flusher), \
                redirect_stdout(out), redirect_stderr(err):
            rc = self.module.main(argv)
        return rc, out.getvalue(), err.getvalue()

    def test_late_hold_blocks_disarm_retrigger_and_signal(self):
        path = Path(self._tmp.name) / "repos.json"
        path.write_text('[{"repo":"acme/a"},{"repo":"acme/b"}]', encoding="utf-8")
        a = make_pr(1, head=HEAD_A, merge_state="DIRTY", now=self.now)
        b = make_pr(2, head=HEAD_B, now=self.now)
        view = dict(b, statusCheckRollup=[], commits=[{"oid": HEAD_B, "committedDate": iso(120, self.now)}])
        fake = MultiRepoFakeGh({"acme/a": {"prs": [a, b], "view_by_pr": {2: view}}, "acme/b": {}})

        def late_hold(*args):
            if args[:2] == ("pr", "list") and fake._repo_from(args) == "acme/b":
                path.write_text('[{"repo":"acme/a","held_matt_prs":[1,2]},{"repo":"acme/b"}]', encoding="utf-8")
            return fake(*args)

        rc, out, err = self._run_manifest(late_hold, path, [ledger_row(2, HEAD_B, "APPROVED", repo="acme/a")])
        self.assertEqual((rc, fake.calls_matching("pr", "merge"), fake.calls_matching("workflow", "run"),
                          self.queue_path.exists()), (0, [], [], False), err)
        self.assertIn("HOLD #2", out)

    def test_manifest_hold_after_dispatch_blocks_followup_comment(self):
        path = Path(self._tmp.name) / "repos.json"
        path.write_text('[{"repo":"acme/a"}]', encoding="utf-8")
        calls = []

        def dispatch(*args):
            calls.append(args[:2])
            path.write_text('[{"repo":"acme/a","held_matt_prs":[1]}]', encoding="utf-8")

        action = {"pr": 1, "head": HEAD_A, "branch": "topic", "kind": "zero-retrigger", "reason": "idle"}
        with patch.object(self.module, "gh", dispatch):
            _, results = self.module.execute_plan([action], "acme/a", False, self.queue_path, manifest_path=path)
        self.assertEqual((calls, results["held"]), ([("workflow", "run")], 1))

    def test_fleet_behind_limit_and_rebase_total(self):
        path = Path(self._tmp.name) / "repos.json"
        path.write_text('[{"repo":"acme/a"},{"repo":"acme/b"}]', encoding="utf-8")
        a = make_pr(1, head=HEAD_A, merge_state="BEHIND", now=self.now)
        b = make_pr(2, head=HEAD_B, merge_state="BEHIND", created_min_ago=240, now=self.now)
        c = make_pr(3, head=HEAD_A, merge_state="DIRTY", now=self.now)
        view = dict(c, statusCheckRollup=[], commits=[{"oid": HEAD_A, "committedDate": iso(120, self.now)}])
        fake = MultiRepoFakeGh({"acme/a": {"prs": [a, c], "view_by_pr": {3: view}}, "acme/b": {"prs": [b]}})
        rows = [ledger_row(p["number"], p["headRefOid"], "APPROVED", repo=repo)
                for p, repo in [(a, "acme/a"), (b, "acme/b"), (c, "acme/a")]]
        rc, out, err = self._run_manifest(fake, path, rows, ["--behind-cap", "1", "--json"])
        self.assertEqual(rc, 0, err)
        summary = json.loads(out[out.index("{"):])
        self.assertEqual(summary["results"]["behind_refused"], 1)
        self.assertEqual(summary["per_repo"]["acme/b"]["results"]["behind_refused"], 1)
        self.assertEqual(summary["results"]["rebase_flagged"], 1)

    def test_manifest_hold_added_while_checks_run(self):
        manifest = Path(self._tmp.name) / "repos.json"
        manifest.write_text('[{"repo":"acme/a"}]', encoding="utf-8")
        pr = make_pr(1, auto_merge=False, head=HEAD_A, now=self.now)
        fake = MultiRepoFakeGh({"acme/a": {"prs": [pr]}})

        def during_checks(*args):
            result = fake(*args)
            if args[:2] == ("pr", "checks") and len(fake.calls_matching("pr", "view")) == 2:
                manifest.write_text('[{"repo":"acme/a","held_matt_prs":[1]}]', encoding="utf-8")
            return result

        verdicts = [ledger_row(1, HEAD_A, "APPROVED", repo="acme/a")]
        rc, out, err = self._run_manifest(during_checks, manifest, verdicts)
        self.assertEqual((rc, fake.calls_matching("pr", "merge")), (0, []), err)
        self.assertIn("HELD_MATT", out)

    def test_manifest_default_branch_changes_during_recheck(self):
        manifest = Path(self._tmp.name) / "repos.json"
        manifest.write_text('[{"repo":"acme/a"}]', encoding="utf-8")
        cfg = {"prs": [make_pr(1, auto_merge=False, head=HEAD_A, now=self.now)]}
        fake = MultiRepoFakeGh({"acme/a": cfg}, on_second_view=lambda *_: cfg.update(branch="new-main"))
        rc, out, err = self._run_manifest(fake, manifest, [ledger_row(1, HEAD_A, "APPROVED", repo="acme/a")])
        self.assertEqual((rc, fake.calls_matching("pr", "merge")), (0, []), err)
        self.assertIn("new-main", out)

    def test_later_repo_ledger_failure_aborts_before_first_write(self):
        manifest = Path(self._tmp.name) / "repos.json"
        manifest.write_text('[{"repo":"acme/a"},{"repo":"acme/b"}]', encoding="utf-8")
        fake = MultiRepoFakeGh({
            "acme/a": {"prs": [make_pr(1, auto_merge=False, head=HEAD_A, now=self.now)]},
            "acme/b": {"prs": [make_pr(2, auto_merge=True, head=HEAD_B, now=self.now)]},
        })

        def lose_ledger(*args):
            if args[:2] == ("pr", "list") and fake._repo_from(args) == "acme/b":
                self.ledger_path.rename(self.ledger_path.with_suffix(".offline"))
            return fake(*args)

        flushes = []
        verdicts = [ledger_row(1, HEAD_A, "APPROVED", repo="acme/a"),
                    ledger_row(2, HEAD_B, "APPROVED", repo="acme/b")]
        rc, _, err = self._run_manifest(lose_ledger, manifest, verdicts, flush_mock=lambda: flushes.append(1))
        self.assertEqual((rc, fake.calls_matching("pr", "merge"), flushes, self.queue_path.exists()),
                         (3, [], [], False), err)
        self.assertIn("ledger", err)

    def test_multi_repo_manifest_honors_held_matt_and_excludes_archived_removed(self):
        manifest = Path(self._tmp.name) / "repos.json"
        manifest.write_text(json.dumps({"repos": [
            {"repo": "acme/active-a", "held_matt_prs": [10]}, {"repo": "acme/active-b"},
            {"repo": "acme/old-arch", "archived": True}, {"repo": "acme/old-rem", "status": "REMOVED"},
            {"repo": "acme/repo-held", "status": "HELD_MATT"},
        ]}), encoding="utf-8")
        pr10 = make_pr(10, auto_merge=True, head="1" * 40, now=self.now)
        pr11 = make_pr(11, auto_merge=False, head="2" * 40, labels=["held-matt"], now=self.now)
        pr12 = make_pr(12, auto_merge=False, head="3" * 40, now=self.now)
        pr20 = make_pr(20, auto_merge=True, merge_state="DIRTY", head="4" * 40, now=self.now)
        fake = MultiRepoFakeGh({"acme/active-a": {"prs": [pr10, pr11, pr12]}, "acme/active-b": {"prs": [pr20]}})
        verdicts = [ledger_row(11, "2" * 40, "APPROVED", repo="acme/active-a"),
                    ledger_row(12, "3" * 40, "APPROVED", repo="acme/active-a"),
                    ledger_row(20, "4" * 40, "APPROVED", repo="acme/active-b")]
        flushes = []
        rc, out, err = self._run_manifest(fake, manifest, verdicts, extra_argv=["--json"],
                                          flush_mock=lambda: flushes.append(1))
        self.assertEqual((rc, len(flushes)), (0, 1), err)
        self.assertEqual([(c[2], "--auto" in c) for c in fake.calls_matching("pr", "merge")], [("12", True)])
        self.assertFalse(any(k in str(c) for c in fake.calls for k in ("old-arch", "old-rem", "repo-held")))
        payload = json.loads(out[out.index("{"):])
        self.assertEqual(payload["repos_swept"], ["acme/active-a", "acme/active-b"])
        self.assertEqual({e["repo"] for e in payload["excluded_repos"]}, {"acme/old-arch", "acme/old-rem"})
        self.assertEqual(payload["held_repos"], ["acme/repo-held"])
        events = [json.loads(l) for l in self.queue_path.read_text(encoding="utf-8").splitlines() if l.strip()]
        self.assertEqual([(e["repo"], e["pr"], e["type"]) for e in events], [("acme/active-b", 20, "pr.dirty")])

    def test_repos_manifest_fail_closed_cli_preflight_and_live_recheck(self):
        good = Path(self._tmp.name) / "two.json"
        good.write_text(json.dumps([{"repo": "acme/a"}, {"repo": "acme/b"}]), encoding="utf-8")
        fake_empty = MultiRepoFakeGh({}, auth_ok=False)
        rc_mut, _, err_mut = self._run_manifest(fake_empty, good, [], ["--repo", "acme/a"])
        self.assertEqual(rc_mut, 2); self.assertIn("mutually exclusive", err_mut); self.assertEqual(fake_empty.calls, [])
        rc_blank, _, err_blank = self._run_manifest(fake_empty, "", [])
        self.assertEqual(rc_blank, 2); self.assertIn("invalid repos manifest", err_blank); self.assertEqual(fake_empty.calls, [])
        pr1 = make_pr(1, auto_merge=False, head="1" * 40, now=self.now)
        pr2 = make_pr(2, auto_merge=False, merge_state="DIRTY", head="2" * 40, now=self.now)
        verdicts = [ledger_row(1, "1" * 40, "APPROVED", repo="acme/a"), ledger_row(2, "2" * 40, "APPROVED", repo="acme/b")]
        for label, b_cfg, expect_rc in [
            ("archived-true", {"prs": [pr2], "isArchived": True}, 3),
            ("archived-missing", {"prs": [pr2], "omit_archived": True}, 3),
            ("archived-null", {"prs": [pr2], "isArchived": None}, 3),
            ("bad-pr-list", {"raw_prs": {}}, 2),
            ("pr-view-502", {"prs": [pr2], "view_by_pr": {2: {"error": "HTTP 502", "rc": 1}}}, 3),
            ("checks-502", {"prs": [pr2], "checks_by_pr": {2: {"error": "HTTP 502", "rc": 1}}}, 3),
        ]:
            flushes = []
            fake = MultiRepoFakeGh({"acme/a": {"prs": [pr1]}, "acme/b": b_cfg})
            rc, _, _ = self._run_manifest(fake, good, verdicts, flush_mock=lambda: flushes.append(1))
            self.assertEqual((rc, fake.calls_matching("pr", "merge"), flushes, self.queue_path.exists()),
                             (expect_rc, [], [], False), label)
        for label, mutate_fn in [
            ("hold-pr", lambda p: p.write_text(json.dumps([{"repo": "acme/a", "held_matt_prs": [1]}]), encoding="utf-8")),
            ("hold-repo", lambda p: p.write_text(json.dumps([{"repo": "acme/a", "status": "HELD_MATT"}]), encoding="utf-8")),
            ("corrupt", lambda p: p.write_text("{bad", encoding="utf-8")),
        ]:
            live_m = Path(self._tmp.name) / ("live_%s.json" % label)
            live_m.write_text(json.dumps([{"repo": "acme/a"}]), encoding="utf-8")
            fake_race = MultiRepoFakeGh({"acme/a": {"prs": [pr1]}}, on_second_view=lambda _r, _n, m=live_m, fn=mutate_fn: fn(m))
            rc, out, _ = self._run_manifest(fake_race, live_m, verdicts)
            self.assertEqual((rc, fake_race.calls_matching("pr", "merge")), (0, []), label)
            self.assertIn("HOLD #1 (re-check before arm:", out, label)


class TestVerdictTrustParity(unittest.TestCase):
    def test_finding5_only_explicit_boolean_trusted_versioned_rows_approve_or_keep_arm(self):
        mod = load_module()
        head = "a" * 40
        good = {"seq": 1, "kind": "review_run", "actor": "aesop-review",
                "payload": {"schema_version": 1, "trusted": True, "verdict": "APPROVED",
                            "stage": "pr_review", "repo_slug": "Acme/Repo", "pr_number": 42, "head_sha": head.upper()}}
        self.assertTrue(mod.head_has_approving_verdict([good], "acme/repo", 42, head))
        for bad in (
            {"trusted": False},
            {"trusted": None},
            {"trusted": "true"},
            {"trusted": 1},
            {"schema_version": 2, "trusted": True},
            {"trusted": True, "trust_level": "untrusted"},
            {"trusted": True, "provenance": {"trusted": False}},
        ):
            row = {"seq": 2, "kind": "review_run", "actor": "aesop-review",
                   "payload": {**good["payload"], **bad}}
            self.assertFalse(mod.head_has_approving_verdict([row], "acme/repo", 42, head), str(bad))
            self.assertFalse(mod.head_has_approving_verdict_in_ledgers([[good], [row]], "acme/repo", 42, head), str(bad))
        unflagged = {"seq": 2, "kind": "review_run", "actor": "aesop-review",
                     "payload": {k: v for k, v in good["payload"].items() if k != "trusted"}}
        self.assertFalse(mod.head_has_approving_verdict([unflagged], "acme/repo", 42, head))
        ext_unverified = {"seq": 2, "kind": "review_run", "actor": "reconcile-pr", "payload": dict(good["payload"])}
        self.assertFalse(mod.head_has_approving_verdict([ext_unverified], "acme/repo", 42, head))
        ext_verified = {"seq": 2, "kind": "review_run", "actor": "reconcile-pr",
                        "payload": {**good["payload"], "provenance": {"trusted": True}}}
        self.assertTrue(mod.head_has_approving_verdict([ext_verified], "acme/repo", 42, head))


if __name__ == "__main__":
    unittest.main()
