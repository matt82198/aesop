// Hook subprocess fail-closed, deadline accounting, and symlink entrypoint tests.
// Run: node --import ./tests/helpers/isolated-env.mjs --test --test-force-exit tests/chat-agy-approval-hook.test.mjs

import { test } from 'node:test';
import { strict as assert } from 'node:assert';
import { mkdirSync, symlinkSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { pathToFileURL } from 'node:url';

import { listPendingApprovals } from '../chat/agy_approvals.mjs';
import { isHookMainModule, runApprovalHook } from '../chat/agy_approval_hook.mjs';
import {
  HOOK_SCRIPT,
  freshDir,
  makePayload,
  readAuditEntries,
  safeRm,
  spawnHook,
  waitUntil,
} from './helpers/agy-approvals-helper.mjs';

test('timeout_and_malformed_input_default_to_deny_with_exit_0_and_audit_log', async () => {
  const dir = freshDir();
  try {
    const env = { AESOP_AGY_APPROVAL_DIR: dir, AESOP_AGY_APPROVAL_TIMEOUT_MS: '150', AESOP_AGY_APPROVAL_POLL_MS: '25' };
    const timedOut = await spawnHook(JSON.stringify(makePayload({
      conversationId: 'sess-timeout-03',
      cwd: 'C:/work/timeout-dir',
      args: { CommandLine: 'echo NEVER_ANSWERED', BypassSandbox: true },
    })), env);
    assert.equal(timedOut.code, 0);
    assert.equal(timedOut.json?.decision, 'deny');
    assert.match(timedOut.json?.reason ?? '', /timed out/i);
    assert.deepEqual(listPendingApprovals({ env }), []);

    const malformed = await spawnHook('{broken json', env);
    assert.equal(malformed.code, 0);
    assert.equal(malformed.json?.decision, 'deny');

    const dir2 = freshDir();
    try {
      const env2 = { AESOP_AGY_APPROVAL_DIR: dir2, AESOP_AGY_APPROVAL_TIMEOUT_MS: '2000', AESOP_AGY_APPROVAL_POLL_MS: '20' };
      const hookRun = runApprovalHook({
        stdinText: JSON.stringify(makePayload({ conversationId: 'sess-badans', cwd: '/bad' })),
        env: env2,
      });
      assert.equal(await waitUntil(() => listPendingApprovals({ env: env2 }).length === 1), true);
      const [req] = listPendingApprovals({ env: env2 });
      mkdirSync(join(dir2, 'answers'), { recursive: true });
      writeFileSync(join(dir2, 'answers', `${req.id}.json`), JSON.stringify({ id: req.id, decision: 'bogus' }), 'utf8');
      const res = await hookRun;
      assert.equal(res.decision, 'deny');
    } finally {
      safeRm(dir2);
    }

    const audit = readAuditEntries(dir);
    assert.ok(audit.length >= 2);
    assert.equal(audit[0].session, 'sess-timeout-03');
    assert.equal(audit[0].answer, 'deny');
    assert.equal(audit[0].source, 'timeout');
    assert.equal(audit[1].answer, 'deny');
    assert.equal(audit[1].source, 'error');
  } finally {
    safeRm(dir);
  }
});

test('deadline_expiry_rejects_late_allow_answer_file', async () => {
  const dir = freshDir();
  try {
    const env = { AESOP_AGY_APPROVAL_DIR: dir, AESOP_AGY_APPROVAL_TIMEOUT_MS: '60', AESOP_AGY_APPROVAL_POLL_MS: '15' };
    let tick = 1000;
    const hookPromise = runApprovalHook({
      stdinText: JSON.stringify(makePayload({ conversationId: 'sess-late', cwd: '/work/late' })),
      env,
      now: () => tick,
      pid: 777,
      parentCommandLine: 'agy',
      settings: {},
    });
    assert.equal(await waitUntil(() => listPendingApprovals({ env, nowMs: 1000 }).length === 1), true);
    const [req] = listPendingApprovals({ env, nowMs: 1000 });
    mkdirSync(join(dir, 'answers'), { recursive: true });
    writeFileSync(join(dir, 'answers', `${req.id}.json`), JSON.stringify({ id: req.id, decision: 'allow', reason: 'too late' }), 'utf8');
    tick = req.expiresAtMs + 50;
    const res = await hookPromise;
    assert.equal(res.decision, 'deny');
    assert.match(res.reason, /timed out/i);
  } finally {
    safeRm(dir);
  }
});

test('p1_hook_deducts_ancestor_detection_time_from_approval_deadline', async () => {
  const dir = freshDir();
  try {
    const env = { AESOP_AGY_APPROVAL_DIR: dir, AESOP_AGY_APPROVAL_TIMEOUT_MS: '100', AESOP_AGY_APPROVAL_POLL_MS: '15' };
    let clock = 5000;
    let enqueuedDuringExhaustedDetect = false;
    const resExhausted = await runApprovalHook({
      stdinText: JSON.stringify(makePayload({ conversationId: 'sess-budget-0', cwd: '/work/budget' })),
      env,
      now: () => clock,
      settings: {},
      detectParentCommandLine: () => {
        clock += 120;
        enqueuedDuringExhaustedDetect = listPendingApprovals({ env, nowMs: 5000 }).length > 0;
        return 'agy';
      },
    });
    assert.equal(enqueuedDuringExhaustedDetect, false);
    assert.equal(resExhausted.decision, 'deny');
    assert.match(resExhausted.reason, /timed out/i);
    assert.deepEqual(listPendingApprovals({ env, nowMs: 5000 }), [], 'expired budget must deny before queueing');

    let partialClock = 10000;
    const hookRun = runApprovalHook({
      stdinText: JSON.stringify(makePayload({ conversationId: 'sess-budget-part', cwd: '/work/budget' })),
      env,
      now: () => partialClock,
      settings: {},
      detectParentCommandLine: () => {
        partialClock += 60;
        return 'agy';
      },
    });
    assert.equal(await waitUntil(() => listPendingApprovals({ env, nowMs: 10000 }).length === 1), true);
    const [pendingReq] = listPendingApprovals({ env, nowMs: 10000 });
    assert.equal(pendingReq.expiresAtMs, 10100, 'deadline must stay anchored to hook entry time (10000 + 100), not post-detect time');
    partialClock = 10105;
    const partialRes = await hookRun;
    assert.equal(partialRes.decision, 'deny');
    assert.match(partialRes.reason, /timed out/i);
  } finally {
    safeRm(dir);
  }
});

test('symlink_or_junction_cli_entry_runs_fail_closed_hook', async () => {
  const dir = freshDir();
  try {
    assert.equal(typeof isHookMainModule, 'function');
    const linkDir = join(dir, 'chat-link');
    symlinkSync(join(HOOK_SCRIPT, '..'), linkDir, process.platform === 'win32' ? 'junction' : 'dir');
    const linkedScript = join(linkDir, 'agy_approval_hook.mjs');
    assert.equal(isHookMainModule(pathToFileURL(HOOK_SCRIPT).href, linkedScript), true);
    const res = await spawnHook('{not json', {}, linkedScript);
    assert.equal(res.code, 0);
    assert.equal(res.json?.decision, 'deny');
  } finally {
    safeRm(dir);
  }
});
