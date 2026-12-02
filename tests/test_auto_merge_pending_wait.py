#!/usr/bin/env python3
"""--loop must wait out a pending (in_progress) check instead of burning its rounds.

Claim: tools/auto_merge.py reports a PR whose check is still in_progress as SKIP, and in --loop
mode the wait between rounds only happens after a fix. A pending-only round therefore never
sleeps, the three rounds run back to back against the same in-progress check, and the PR is
abandoned even though the check later concludes success.

All GitHub access is stubbed: no test reaches a real remote or a live PR.
"""
import io
import json
import os
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'tools'))
import auto_merge  # noqa: E402

_PR = 42


def _ok(stdout=''):
    return SimpleNamespace(returncode=0, stdout=stdout, stderr='')


class FakeCI:
    """Stub gh: the check is 'in_progress' until time.sleep runs, then concludes success."""

    def __init__(self):
        self.concluded = False
        self.merged = False
        self.calls = []

    def conclude(self, _seconds):
        self.concluded = True

    def __call__(self, args, **_kwargs):
        self.calls.append(list(args))
        if args[:2] == ['pr', 'list']:
            return _ok(json.dumps([] if self.merged else
                                  [{'number': _PR, 'title': 't', 'headRefName': 'feat/x'}]))
        if args[:2] == ['pr', 'view'] and 'mergeable' in args:
            return _ok('MERGEABLE')
        if args[:2] == ['pr', 'checks']:
            bucket, state = ('pass', 'SUCCESS') if self.concluded else ('pending', 'IN_PROGRESS')
            return _ok(json.dumps([{'name': 'state-drift-gate', 'bucket': bucket, 'state': state}]))
        if args[:3] == ['pr', 'merge', str(_PR)]:
            self.merged = True
            return _ok('')
        if args[:2] == ['pr', 'view'] and 'state,mergedAt' in args:
            state = 'MERGED' if self.merged else 'OPEN'
            return _ok(json.dumps({'state': state, 'mergedAt': 'x' if self.merged else None}))
        if args[:2] == ['pr', 'view'] and 'state' in args:
            return _ok('MERGED' if self.merged else 'OPEN')
        raise AssertionError('unexpected gh call: %r' % (args,))


class TestLoopWaitsOutPendingCheck(unittest.TestCase):

    def _run_loop(self, fake):
        """Run main() in --loop mode; the fake's sleep is the only clock, so a wait concludes the check."""
        argv = ['auto_merge.py', '--loop', '--wait', '1', str(_PR)]
        out, err = io.StringIO(), io.StringIO()
        sleep = mock.Mock(side_effect=fake.conclude)
        with mock.patch.object(sys, 'argv', argv), \
                mock.patch.object(auto_merge, 'halt_reason', return_value=None), \
                mock.patch.object(auto_merge, 'gh', side_effect=fake), \
                mock.patch.object(auto_merge.time, 'sleep', sleep), \
                redirect_stdout(out), redirect_stderr(err):
            code = auto_merge.main()
        return code, out.getvalue() + err.getvalue(), sleep

    def test_pending_check_that_concludes_success_is_merged_in_loop(self):
        """The check is in_progress in round 1 and succeeds after a wait: the PR must be merged, rc 0."""
        fake = FakeCI()
        code, out, _sleep = self._run_loop(fake)
        self.assertTrue(fake.merged, out)
        self.assertEqual(code, 0, out)

    def test_pending_only_round_sleeps_before_the_next_round(self):
        """A pending-only round must wait --wait seconds before re-checking, not spin three rounds."""
        fake = FakeCI()
        _code, out, sleep = self._run_loop(fake)
        self.assertTrue(sleep.called, 'pending-only --loop round never waited for CI: ' + out)


if __name__ == '__main__':
    unittest.main()
