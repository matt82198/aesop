// PURPOSE: this artifact exists to let Matt approve agy permission requests from every agy session inside the aesop chat TUI; status: real
//
// Behavioral tests for cross-session agy permission approvals in the aesop chat TUI:
//   - shared queue reader (pending ordering, filtering corrupt/tmp/expired/answered/traversal files, live watch)
//   - pure list rendering (classic + claude-agy chrome, columns/rows bounds, color=false, unicode=false, clockless)
//   - approve and deny paths (in-process + real hook subprocess + live TUI + append-only audit log)
//   - fail-closed timeout-denies and error-denies paths (hook exits 0 with decision="deny")
//   - two concurrent agy sessions asking at once, answered independently from one live TUI without restart
//
// Run: node --import ./tests/helpers/isolated-env.mjs --test --test-force-exit tests/chat-agy-approvals.test.mjs

import { test } from 'node:test';
import { strict as assert } from 'node:assert';
import { spawn } from 'node:child_process';
import { EventEmitter } from 'node:events';
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, symlinkSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, isAbsolute, join, resolve } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

import * as agyApprovals from '../chat/agy_approvals.mjs';
import * as agyHook from '../chat/agy_approval_hook.mjs';

import {
  approvalDir,
  approvalLogPath,
  enqueueApprovalRequest,
  formatRequestSummary,
  isValidApprovalId,
  listPendingApprovals,
  normalizeHookPayload,
  recommendedHooksConfig,
  renderApprovalLines,
  resolveApprovalRequest,
  watchPendingApprovals,
} from '../chat/agy_approvals.mjs';
import { runApprovalHook } from '../chat/agy_approval_hook.mjs';
import { displayWidth, renderFrame } from '../chat/render.mjs';
import { runChat } from '../chat/cli.mjs';

const REPO_ROOT = join(dirname(fileURLToPath(import.meta.url)), '..');
const HOOK_SCRIPT = join(REPO_ROOT, 'chat', 'agy_approval_hook.mjs');
const ANSI_RE = /\x1b\[[0-9;?]*[A-Za-z]/g;
const stripAnsi = (s) => s.replace(ANSI_RE, '');
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

function freshDir(prefix = 'aesop-agy-appr-') {
  return mkdtempSync(join(tmpdir(), prefix));
}

function safeRm(dir) {
  rmSync(dir, { recursive: true, force: true, maxRetries: 6, retryDelay: 50 });
}

function makePayload({
  conversationId = 'sess-aaaa-1111',
  cwd = 'C:/work/project-a',
  toolName = 'run_command',
  args = { CommandLine: 'git status', BypassSandbox: true },
  stepIdx = 2,
  extra = {},
} = {}) {
  return {
    conversationId,
    rootConversationId: conversationId,
    cwd,
    workspacePaths: [cwd],
    hookEventName: 'PreToolUse',
    modelName: 'gemini-4-hydrogen-low',
    stepIdx,
    toolCall: { id: `call_${conversationId}_${stepIdx}`, name: toolName, args },
    ...extra,
  };
}

function spawnHook(payloadText, env = {}, scriptPath = HOOK_SCRIPT) {
  const proc = spawn(process.execPath, [scriptPath], {
    env: { ...process.env, ...env },
    stdio: ['pipe', 'pipe', 'pipe'],
    windowsHide: true,
  });
  const promise = new Promise((resolvePromise, rejectPromise) => {
    const out = [];
    const err = [];
    let timedOut = false;
    const timer = setTimeout(() => {
      timedOut = true;
      try { proc.kill(); } catch { /* ignore */ }
    }, 10000);
    proc.stdout.on('data', (c) => out.push(c));
    proc.stderr.on('data', (c) => err.push(c));
    proc.on('error', (e) => { clearTimeout(timer); rejectPromise(e); });
    proc.on('close', (code) => {
      clearTimeout(timer);
      if (timedOut) {
        rejectPromise(new Error('hook subprocess exceeded 10s test guard'));
        return;
      }
      const stdout = Buffer.concat(out).toString('utf8');
      const stderr = Buffer.concat(err).toString('utf8');
      let json = null;
      try { json = JSON.parse(stdout.trim()); } catch { /* caller inspects stdout */ }
      resolvePromise({ code, stdout, stderr, json });
    });
    proc.stdin.end(payloadText);
  });
  promise.proc = proc;
  promise.stop = async () => {
    try { proc.kill(); } catch { /* ignore */ }
    await promise.catch(() => {});
  };
  return promise;
}

async function cleanupHooks(handles) {
  for (const h of handles) {
    if (h && typeof h.stop === 'function') await h.stop();
  }
}

async function waitUntil(pred, timeoutMs = 4000) {
  const start = Date.now();
  while (!pred()) {
    if (Date.now() - start > timeoutMs) return false;
    await sleep(25);
  }
  return true;
}

async function startTui({ dir, columns = 110, rows = 28 } = {}) {
  const stdin = Object.assign(new EventEmitter(), { isTTY: true, setRawMode() {}, resume() {}, pause() {} });
  const writes = [];
  const stdout = Object.assign(new EventEmitter(), {
    isTTY: true,
    columns,
    rows,
    write(s) {
      writes.push(String(s));
      return true;
    },
  });
  const env = {
    NO_COLOR: '1',
    LANG: 'en_US.UTF-8',
    AESOP_AGY_APPROVAL_DIR: dir,
    AESOP_CHAT_HISTORY: join(dir, 'chat-history.json'),
    AESOP_ACTIVITY_FEED: join(dir, 'activity.jsonl'),
  };
  const done = runChat({
    argv: [],
    stdin,
    stdout,
    stderr: { write: () => true },
    env,
    source: async function* (line) { yield `echo:${line}`; },
  });
  const press = (str, key) => stdin.emit('keypress', str, key);
  const k = (name, extra = {}) => press(extra.sequence ?? '', { name, ctrl: false, meta: false, sequence: '', ...extra });
  await sleep(30);
  return {
    writes,
    latestFrame: () => stripAnsi(writes[writes.length - 1] ?? ''),
    allOutput: () => stripAnsi(writes.join('')),
    type: (s) => { for (const c of s) press(c, undefined); },
    enter: () => k('return', { sequence: '\r' }),
    submit: async (s) => {
      for (const c of s) press(c, undefined);
      k('return', { sequence: '\r' });
      await sleep(60);
    },
    quit: async () => {
      k('c', { ctrl: true, sequence: '\x03' });
      k('c', { ctrl: true, sequence: '\x03' });
      return Promise.race([done, sleep(3000).then(() => { throw new Error('TUI did not exit'); })]);
    },
  };
}

function readAuditEntries(dir) {
  const file = approvalLogPath({ AESOP_AGY_APPROVAL_DIR: dir });
  if (!existsSync(file)) return [];
  return readFileSync(file, 'utf8').trim().split('\n').filter(Boolean).map((l) => JSON.parse(l));
}

// ---------------------------------------------------------------------------
// 1. Queue reader & watcher
// ---------------------------------------------------------------------------

test('queue_reader_orders_oldest_first_and_filters_invalid_expired_and_answered', () => {
  const dir = freshDir();
  try {
    const env = { AESOP_AGY_APPROVAL_DIR: dir };
    assert.equal(approvalDir(env), dir);
    assert.equal(isValidApprovalId('req_123-abc'), true);
    assert.equal(isValidApprovalId('../escape'), false);
    assert.equal(isValidApprovalId('a/b'), false);

    const reqB = normalizeHookPayload(makePayload({ conversationId: 'sess-b', cwd: '/repo/b', args: { CommandLine: 'npm test', BypassSandbox: true } }), {
      id: 'req-aaaa-newer',
      nowMs: 2000,
      timeoutMs: 60000,
      pid: 222,
    });
    const reqA = normalizeHookPayload(makePayload({ conversationId: 'sess-a', cwd: '/repo/a', args: { CommandLine: 'git push', BypassSandbox: true } }), {
      id: 'req-zzzz-older',
      nowMs: 1000,
      timeoutMs: 60000,
      pid: 111,
    });
    const reqExpired = normalizeHookPayload(makePayload({ conversationId: 'sess-exp', cwd: '/repo/exp' }), {
      id: 'req-exp1',
      nowMs: 1000,
      timeoutMs: 500,
      pid: 333,
    });
    const reqAnswered = normalizeHookPayload(makePayload({ conversationId: 'sess-ans', cwd: '/repo/ans' }), {
      id: 'req-ans1',
      nowMs: 1500,
      timeoutMs: 60000,
      pid: 444,
    });

    enqueueApprovalRequest(reqB, { env });
    enqueueApprovalRequest(reqA, { env });
    enqueueApprovalRequest(reqExpired, { env });
    enqueueApprovalRequest(reqAnswered, { env });

    // Plant junk files that must be skipped without crashing.
    writeFileSync(join(dir, 'pending', 'partial.tmp'), '{"id":"partial"}', 'utf8');
    writeFileSync(join(dir, 'pending', 'broken.json'), '{not valid json', 'utf8');
    mkdirSync(join(dir, 'answers'), { recursive: true });
    writeFileSync(join(dir, 'answers', 'req-ans1.json'), JSON.stringify({ id: 'req-ans1', decision: 'allow' }), 'utf8');

    const pending = listPendingApprovals({ env, nowMs: 2500 });
    assert.deepEqual(pending.map((r) => r.id), ['req-zzzz-older', 'req-aaaa-newer']);
    assert.equal(pending[0].session, 'sess-a');
    assert.equal(pending[0].cwd, '/repo/a');
    assert.match(pending[0].request, /git push/);
    assert.equal(pending[1].session, 'sess-b');
    assert.match(pending[1].request, /npm test/);
  } finally {
    safeRm(dir);
  }
});

test('queue_watcher_notifies_when_new_request_arrives_without_restart', async () => {
  const dir = freshDir();
  const env = { AESOP_AGY_APPROVAL_DIR: dir };
  const snapshots = [];
  const watcher = watchPendingApprovals({
    env,
    intervalMs: 40,
    onChange: (list) => snapshots.push(list.map((r) => r.id)),
  });
  try {
    const req = normalizeHookPayload(makePayload({ conversationId: 'sess-live', cwd: '/live/dir', args: { CommandLine: 'ls -la' } }), {
      id: 'req-live1',
      nowMs: Date.now(),
      timeoutMs: 60000,
      pid: 555,
    });
    enqueueApprovalRequest(req, { env });
    const seen = await waitUntil(() => snapshots.some((ids) => ids.includes('req-live1')), 2000);
    assert.equal(seen, true, `watcher must emit newly enqueued request; got ${JSON.stringify(snapshots)}`);
  } finally {
    watcher.stop();
    safeRm(dir);
  }
});

// ---------------------------------------------------------------------------
// 2. List rendering (pure, bounded, color/unicode/clockless safe)
// ---------------------------------------------------------------------------

test('render_pending_approvals_lists_session_dir_and_command_within_bounds_and_clockless', () => {
  const pendingApprovals = [
    {
      id: 'req-1111',
      session: '7b2cc873-76a3-4a28-a92f-292ebcef09f9',
      cwd: 'C:/Users/example/proj-alpha',
      tool: 'run_command',
      request: 'run_command [BypassSandbox]: git push origin feat/x',
    },
    {
      id: 'req-2222',
      session: '89208166-8ddf-4566-be88-b1439b911933',
      cwd: 'C:/Users/example/proj-beta',
      tool: 'write_file',
      request: 'write_file: C:/Users/example/proj-beta/out.txt',
    },
  ];
  const realNow = Date.now;
  Date.now = () => { throw new Error('R3 clock read forbidden in renderFrame'); };
  try {
    // Empty pendingApprovals must not change default rendering.
    const emptyFrame = renderFrame({ transcript: [], inputBuffer: '', cursor: 0, status: {}, pendingApprovals: [] }, { columns: 80, rows: 24, color: false });
    const unsetFrame = renderFrame({ transcript: [], inputBuffer: '', cursor: 0, status: {} }, { columns: 80, rows: 24, color: false });
    assert.equal(emptyFrame, unsetFrame, 'empty pendingApprovals must match unset frame byte-for-byte');

    // Classic chrome with 2 pending approvals.
    const classic = renderFrame(
      { transcript: [], inputBuffer: '', cursor: 0, status: {}, pendingApprovals },
      { columns: 100, rows: 24, color: false, unicode: false },
    );
    assert.equal(classic.includes('\x1b'), false, 'color=false must emit no ESC byte');
    assert.ok(!/[^\x20-\x7e\n]/.test(classic), 'unicode=false must be pure ASCII');
    const cLines = classic.split('\n');
    assert.ok(cLines.length <= 24, `frame exceeded rows: ${cLines.length}`);
    for (const l of cLines) assert.ok(displayWidth(l) <= 100, `line exceeded columns: ${l}`);
    const classicJoined = classic.replace(/\s+/g, ' ');
    assert.ok(classic.includes('[1]'), classic);
    assert.ok(classic.includes('[2]'), classic);
    assert.ok(classic.includes('7b2cc873'), classic);
    assert.ok(classic.includes('proj-alpha'), classic);
    assert.ok(classicJoined.includes('git push origin feat/x'), classic);
    assert.ok(classic.includes('89208166'), classic);
    assert.ok(classic.includes('proj-beta'), classic);
    assert.ok(classicJoined.includes('write_file: C:/Users/example/proj-beta/out.txt'), classic);

    // Claude-agy chrome with pending approvals.
    const agyChrome = renderFrame(
      { chrome: 'claude-agy', transcript: [], inputBuffer: '', cursor: 0, status: {}, pendingApprovals },
      { columns: 100, rows: 24, color: false, unicode: true },
    );
    const aLines = agyChrome.split('\n');
    assert.ok(aLines.length <= 24, `claude-agy frame exceeded rows: ${aLines.length}`);
    for (const l of aLines) assert.ok(displayWidth(l) <= 100, `claude-agy line exceeded columns: ${l}`);
    assert.ok(agyChrome.includes('Pending agy approvals'), agyChrome);
    assert.ok(agyChrome.includes('[1]') && agyChrome.includes('[2]'), agyChrome);
    assert.ok(agyChrome.replace(/\s+/g, ' ').includes('git push origin feat/x'), agyChrome);
    assert.ok(agyChrome.includes('proj-beta'), agyChrome);

    // Tight terminal bounds must keep input line and stay <= rows.
    const tiny = renderFrame(
      { transcript: [], inputBuffer: 'hi', cursor: 2, status: {}, pendingApprovals },
      { columns: 30, rows: 6, color: false, unicode: false },
    ).split('\n');
    assert.ok(tiny.length <= 6);
    assert.ok(tiny[tiny.length - 1].startsWith('> '));
    for (const l of tiny) assert.ok(displayWidth(l) <= 30, `tiny line exceeded 30 cols: ${l}`);

    // Direct helper smoke check.
    assert.ok(renderApprovalLines(pendingApprovals, 80, false, false).length >= 3);
    assert.match(formatRequestSummary('run_command', { CommandLine: 'echo hi', BypassSandbox: true }), /run_command.*BypassSandbox.*echo hi/);
  } finally {
    Date.now = realNow;
  }
});

// ---------------------------------------------------------------------------
// 3. Approve path & audit log
// ---------------------------------------------------------------------------

test('approve_path_unblocks_hook_with_allow_and_appends_audit_log', async () => {
  const dir = freshDir();
  const env = { AESOP_AGY_APPROVAL_DIR: dir, AESOP_AGY_APPROVAL_TIMEOUT_MS: '5000', AESOP_AGY_APPROVAL_POLL_MS: '25' };
  let tui = null;
  const hooks = [];
  try {
    tui = await startTui({ dir });
    try {
      const hookPromise = spawnHook(JSON.stringify(makePayload({
        conversationId: 'sess-approve-01',
        cwd: 'C:/work/approve-dir',
        args: { CommandLine: 'echo APPROVE_ME', BypassSandbox: true },
      })), env);
      hooks.push(hookPromise);

      const appeared = await waitUntil(() => tui.latestFrame().includes('echo APPROVE_ME') && tui.latestFrame().includes('approve-dir'));
      assert.equal(appeared, true, `pending approval must appear live in TUI; frame:\n${tui.latestFrame()}`);
      assert.ok(tui.latestFrame().includes('sess-approve-01') || tui.latestFrame().includes('sess-app'), tui.latestFrame());

      await tui.submit('/approve 1');
      const hookRes = await hookPromise;
      assert.equal(hookRes.code, 0, `hook must exit 0; stderr=${hookRes.stderr}`);
      assert.equal(hookRes.json?.decision, 'allow', `hook must output decision=allow; stdout=${hookRes.stdout}`);

      const cleared = await waitUntil(() => !tui.latestFrame().includes('Pending agy approvals'));
      assert.equal(cleared, true, `approved row must disappear from pending panel; frame:\n${tui.latestFrame()}`);

      const audit = readAuditEntries(dir);
      assert.equal(audit.length, 1, `expected 1 audit entry, got ${JSON.stringify(audit)}`);
      assert.equal(audit[0].session, 'sess-approve-01');
      assert.equal(audit[0].cwd, 'C:/work/approve-dir');
      assert.match(audit[0].request, /echo APPROVE_ME/);
      assert.equal(audit[0].answer, 'allow');
      assert.ok(typeof audit[0].ts === 'string' && audit[0].ts.length >= 20, 'audit entry must carry ISO timestamp');
    } finally {
      await cleanupHooks(hooks);
      if (tui) await tui.quit();
    }
  } finally {
    safeRm(dir);
  }
});

// ---------------------------------------------------------------------------
// 4. Deny path & audit log
// ---------------------------------------------------------------------------

test('deny_path_blocks_hook_with_deny_reason_and_appends_audit_log', async () => {
  const dir = freshDir();
  const env = { AESOP_AGY_APPROVAL_DIR: dir, AESOP_AGY_APPROVAL_TIMEOUT_MS: '5000', AESOP_AGY_APPROVAL_POLL_MS: '25' };
  let tui = null;
  const hooks = [];
  try {
    tui = await startTui({ dir });
    try {
      const hookPromise = spawnHook(JSON.stringify(makePayload({
        conversationId: 'sess-deny-02',
        cwd: 'C:/work/deny-dir',
        args: { CommandLine: 'rm -rf dangerous', BypassSandbox: true },
      })), env);
      hooks.push(hookPromise);

      const appeared = await waitUntil(() => tui.latestFrame().includes('rm -rf dangerous'));
      assert.equal(appeared, true, `pending deny request must appear in TUI; frame:\n${tui.latestFrame()}`);

      await tui.submit('/deny 1 too risky');
      const hookRes = await hookPromise;
      assert.equal(hookRes.code, 0, `hook must exit 0 even on deny; stderr=${hookRes.stderr}`);
      assert.equal(hookRes.json?.decision, 'deny', `hook must output decision=deny; stdout=${hookRes.stdout}`);
      assert.match(hookRes.json?.reason ?? '', /too risky/);

      const audit = readAuditEntries(dir);
      assert.equal(audit.length, 1);
      assert.equal(audit[0].session, 'sess-deny-02');
      assert.match(audit[0].request, /rm -rf dangerous/);
      assert.equal(audit[0].answer, 'deny');
      assert.match(audit[0].reason, /too risky/);
    } finally {
      await cleanupHooks(hooks);
      if (tui) await tui.quit();
    }
  } finally {
    safeRm(dir);
  }
});

// ---------------------------------------------------------------------------
// 5. Timeout-denies & error-denies (fail-closed)
// ---------------------------------------------------------------------------

test('timeout_and_malformed_input_default_to_deny_with_exit_0_and_audit_log', async () => {
  const dir = freshDir();
  try {
    const env = { AESOP_AGY_APPROVAL_DIR: dir, AESOP_AGY_APPROVAL_TIMEOUT_MS: '150', AESOP_AGY_APPROVAL_POLL_MS: '25' };
    const timedOut = await spawnHook(JSON.stringify(makePayload({
      conversationId: 'sess-timeout-03',
      cwd: 'C:/work/timeout-dir',
      args: { CommandLine: 'echo NEVER_ANSWERED', BypassSandbox: true },
    })), env);
    assert.equal(timedOut.code, 0, `timeout must exit 0 (agy fails open on non-zero); stderr=${timedOut.stderr}`);
    assert.equal(timedOut.json?.decision, 'deny', `timeout must default to deny; stdout=${timedOut.stdout}`);
    assert.match(timedOut.json?.reason ?? '', /timed out/i);
    assert.deepEqual(listPendingApprovals({ env }), [], 'timed-out pending file must be cleaned up');

    // Malformed stdin JSON must also exit 0 with decision="deny" (never fail open).
    const malformed = await spawnHook('{broken json', env);
    assert.equal(malformed.code, 0);
    assert.equal(malformed.json?.decision, 'deny');

    // In-process malformed decision in answer file must default to deny.
    const dir2 = freshDir();
    try {
      const env2 = { AESOP_AGY_APPROVAL_DIR: dir2, AESOP_AGY_APPROVAL_TIMEOUT_MS: '2000', AESOP_AGY_APPROVAL_POLL_MS: '20' };
      const hookRun = runApprovalHook({
        stdinText: JSON.stringify(makePayload({ conversationId: 'sess-badans', cwd: '/bad' })),
        env: env2,
      });
      const ready = await waitUntil(() => listPendingApprovals({ env: env2 }).length === 1);
      assert.equal(ready, true);
      const [req] = listPendingApprovals({ env: env2 });
      mkdirSync(join(dir2, 'answers'), { recursive: true });
      writeFileSync(join(dir2, 'answers', `${req.id}.json`), JSON.stringify({ id: req.id, decision: 'bogus' }), 'utf8');
      const res = await hookRun;
      assert.equal(res.decision, 'deny', 'invalid answer decision must default to deny');
    } finally {
      safeRm(dir2);
    }

    const audit = readAuditEntries(dir);
    assert.ok(audit.length >= 2, `expected timeout + error entries in audit log; got ${JSON.stringify(audit)}`);
    assert.equal(audit[0].session, 'sess-timeout-03');
    assert.equal(audit[0].answer, 'deny');
    assert.equal(audit[0].source, 'timeout');
    assert.equal(audit[1].answer, 'deny');
    assert.equal(audit[1].source, 'error');
  } finally {
    safeRm(dir);
  }
});

// ---------------------------------------------------------------------------
// 6. Two sessions asking at once
// ---------------------------------------------------------------------------

test('two_sessions_asking_at_once_both_appear_and_resolve_independently', async () => {
  const dir = freshDir();
  const env = { AESOP_AGY_APPROVAL_DIR: dir, AESOP_AGY_APPROVAL_TIMEOUT_MS: '8000', AESOP_AGY_APPROVAL_POLL_MS: '25' };
  let tui = null;
  const hooks = [];
  try {
    tui = await startTui({ dir, columns: 120, rows: 30 });
    try {
      const hook1 = spawnHook(JSON.stringify(makePayload({
        conversationId: 'sess-one-1111',
        cwd: 'C:/work/dir-one',
        args: { CommandLine: 'echo SESSION_ONE_CMD', BypassSandbox: true },
      })), env);
      hooks.push(hook1);
      const hook1Ready = await waitUntil(() => listPendingApprovals({ env }).some((r) => r.session === 'sess-one-1111'), 4000);
      assert.equal(hook1Ready, true, 'hook1 must appear in pending queue before spawning hook2');
      const hook2 = spawnHook(JSON.stringify(makePayload({
        conversationId: 'sess-two-2222',
        cwd: 'C:/work/dir-two',
        toolName: 'write_file',
        args: { Path: 'C:/work/outside/target.txt' },
      })), env);
      hooks.push(hook2);

      const bothVisible = await waitUntil(() => {
        const f = tui.latestFrame();
        return f.includes('SESSION_ONE_CMD') && f.includes('dir-one') && f.includes('target.txt') && f.includes('dir-two');
      }, 4000);
      assert.equal(bothVisible, true, `both sessions must appear in one list simultaneously; frame:\n${tui.latestFrame()}`);

      // Ambiguous bare /approve with 2 pending must refuse instead of guessing.
      await tui.submit('/approve');
      assert.match(tui.allOutput(), /multiple pending/i, 'bare /approve with 2 pending must refuse');
      assert.equal(listPendingApprovals({ env }).length, 2, 'ambiguous /approve must leave both requests pending');

      // Approve row 1 (session 1) -> hook1 completes with allow, hook2 stays pending.
      let hook2Done = false;
      hook2.then(() => { hook2Done = true; });
      await tui.submit('/approve 1');
      const res1 = await hook1;
      assert.equal(res1.code, 0);
      assert.equal(res1.json?.decision, 'allow');
      await sleep(60);
      assert.equal(hook2Done, false, 'approving session 1 must not resolve session 2');
      assert.equal(listPendingApprovals({ env }).length, 1);

      // Verify resolveApprovalRequest rejects invalid decision fail-closed while a request IS pending.
      const bad = resolveApprovalRequest({ idOrIndex: '1', decision: 'maybe', env });
      assert.equal(bad.ok, false);
      assert.equal(listPendingApprovals({ env }).length, 1, 'invalid decision must leave pending request untouched');

      // Deny remaining row (session 2) -> hook2 completes with deny.
      await tui.submit('/deny 1 hold off');
      const res2 = await hook2;
      assert.equal(res2.code, 0);
      assert.equal(res2.json?.decision, 'deny');
      assert.match(res2.json?.reason ?? '', /hold off/);

      const audit = readAuditEntries(dir);
      assert.equal(audit.length, 2);
      assert.equal(audit[0].session, 'sess-one-1111');
      assert.equal(audit[0].answer, 'allow');
      assert.equal(audit[1].session, 'sess-two-2222');
      assert.equal(audit[1].answer, 'deny');

      // Verify /approvals command reports empty state once cleared.
      await tui.submit('/approvals');
      assert.match(tui.allOutput(), /no pending agy requests/i);

      // Verify recommendedHooksConfig returns valid PreToolUse hooks.json shape.
      const cfg = recommendedHooksConfig({ hookScriptPath: HOOK_SCRIPT });
      const pre = cfg['aesop-tui-approvals']?.PreToolUse;
      assert.ok(Array.isArray(pre) && pre.length === 1 && pre[0].hooks?.[0]?.command.includes('agy_approval_hook.mjs'));
    } finally {
      await cleanupHooks(hooks);
      if (tui) await tui.quit();
    }
  } finally {
    safeRm(dir);
  }
});

// ---------------------------------------------------------------------------
// 7. Regression tests for review findings + interactive-only scope narrowing
// ---------------------------------------------------------------------------

test('deadline_expiry_rejects_late_allow_answer_file', async () => {
  const dir = freshDir();
  try {
    const env = { AESOP_AGY_APPROVAL_DIR: dir, AESOP_AGY_APPROVAL_TIMEOUT_MS: '60', AESOP_AGY_APPROVAL_POLL_MS: '15' };
    let tick = 1000;
    let firstPoll = true;
    // Advance virtual clock past deadline before poll reads the planted late allow answer.
    const now = () => {
      if (firstPoll) return tick;
      return tick;
    };
    const hookPromise = runApprovalHook({
      stdinText: JSON.stringify(makePayload({ conversationId: 'sess-late', cwd: '/work/late' })),
      env,
      now,
      pid: 777,
    });
    const ready = await waitUntil(() => listPendingApprovals({ env, nowMs: 1000 }).length === 1);
    assert.equal(ready, true);
    const [req] = listPendingApprovals({ env, nowMs: 1000 });
    mkdirSync(join(dir, 'answers'), { recursive: true });
    writeFileSync(join(dir, 'answers', `${req.id}.json`), JSON.stringify({ id: req.id, decision: 'allow', reason: 'too late' }), 'utf8');
    firstPoll = false;
    tick = req.expiresAtMs + 50;
    const res = await hookPromise;
    assert.equal(res.decision, 'deny', `late allow past deadline must deny; got ${JSON.stringify(res)}`);
    assert.match(res.reason, /timed out/i);
  } finally {
    safeRm(dir);
  }
});

test('symlink_or_junction_cli_entry_runs_fail_closed_hook', async () => {
  const dir = freshDir();
  try {
    assert.equal(typeof agyHook.isHookMainModule, 'function', 'isHookMainModule helper must be exported');
    const linkDir = join(dir, 'chat-link');
    symlinkSync(join(REPO_ROOT, 'chat'), linkDir, process.platform === 'win32' ? 'junction' : 'dir');
    const linkedScript = join(linkDir, 'agy_approval_hook.mjs');
    assert.equal(agyHook.isHookMainModule(pathToFileURL(HOOK_SCRIPT).href, linkedScript), true, 'linked script must match main module');
    const res = await spawnHook('{not json', {}, linkedScript);
    assert.equal(res.code, 0, `symlinked hook must exit 0; stderr=${res.stderr}`);
    assert.equal(res.json?.decision, 'deny', `symlinked hook must write deny JSON instead of failing open; stdout=${JSON.stringify(res.stdout)}`);
  } finally {
    safeRm(dir);
  }
});

test('relative_approval_dir_and_log_resolve_under_shared_user_base', () => {
  const dir = freshDir();
  try {
    const fakeHome = join(dir, 'fakehome');
    const relQueue = approvalDir({ HOME: fakeHome, AESOP_AGY_APPROVAL_DIR: 'rel-queue' });
    assert.equal(isAbsolute(relQueue), true, `relative AESOP_AGY_APPROVAL_DIR must resolve to absolute shared path; got ${relQueue}`);
    assert.equal(relQueue, resolve(fakeHome, '.aesop', 'state', 'rel-queue'));
    const relLog = approvalLogPath({ HOME: fakeHome, AESOP_AGY_APPROVAL_DIR: 'rel-queue', AESOP_AGY_APPROVAL_LOG: 'custom.jsonl' });
    assert.equal(isAbsolute(relLog), true);
    assert.equal(relLog, resolve(relQueue, 'custom.jsonl'));
  } finally {
    safeRm(dir);
  }
});

test('row_to_id_binding_rejects_stale_row_after_expiry', async () => {
  const dir = freshDir();
  const env = { AESOP_AGY_APPROVAL_DIR: dir, AESOP_AGY_APPROVAL_TIMEOUT_MS: '8000', AESOP_AGY_APPROVAL_POLL_MS: '25' };
  let tui = null;
  try {
    const baseMs = Date.now();
    const reqA = normalizeHookPayload(makePayload({ conversationId: 'sess-stale-a', cwd: '/repo/a', args: { CommandLine: 'echo A', BypassSandbox: true } }), {
      id: 'req-stale-a',
      nowMs: baseMs,
      timeoutMs: 60000,
      pid: 101,
    });
    const reqB = normalizeHookPayload(makePayload({ conversationId: 'sess-stale-b', cwd: '/repo/b', args: { CommandLine: 'echo B', BypassSandbox: true } }), {
      id: 'req-stale-b',
      nowMs: baseMs + 1000,
      timeoutMs: 60000,
      pid: 102,
    });
    enqueueApprovalRequest(reqA, { env });
    enqueueApprovalRequest(reqB, { env });

    // Unit level: removing reqA after display must fail row #1 instead of approving reqB.
    rmSync(join(dir, 'pending', `${reqA.id}.json`));
    const staleUnit = resolveApprovalRequest({ idOrIndex: '1', decision: 'allow', displayedIds: [reqA.id, reqB.id], env });
    assert.equal(staleUnit.ok, false, 'resolveApprovalRequest must reject stale displayed row #1');
    assert.match(staleUnit.error, /req-stale-a|no longer pending/i);
    assert.deepEqual(listPendingApprovals({ env }).map((r) => r.id), [reqB.id]);

    // Live TUI level: display [1]=reqA, [2]=reqB via /approvals, expire reqA, then /approve 1 must fail.
    enqueueApprovalRequest(reqA, { env });
    tui = await startTui({ dir, columns: 120, rows: 28 });
    try {
      await tui.submit('/approvals');
      assert.ok(tui.allOutput().includes('req-stale-a') && tui.allOutput().includes('req-stale-b'));
      rmSync(join(dir, 'pending', `${reqA.id}.json`));
      await tui.submit('/approve 1');
      assert.match(tui.allOutput(), /no longer pending|run \/approvals/i, 'stale /approve 1 must report stale row instead of approving B');
      assert.deepEqual(listPendingApprovals({ env }).map((r) => r.id), [reqB.id], 'reqB must stay pending after stale /approve 1');
      assert.equal(existsSync(join(dir, 'answers', `${reqB.id}.json`)), false);
    } finally {
      if (tui) await tui.quit();
    }
  } finally {
    safeRm(dir);
  }
});

test('p2_fixes_cmd_alias_missing_session_audit_log_path_and_posix_hook_quoting', () => {
  const dir = freshDir();
  try {
    const fakeLog = join(dir, 'custom-audit', 'events.jsonl');
    const env = { AESOP_AGY_APPROVAL_DIR: join(dir, 'queue'), AESOP_AGY_APPROVAL_LOG: fakeLog };

    const nowMs = Date.now();
    const rec = normalizeHookPayload(makePayload({ args: { cmd: 'echo via-cmd', BypassSandbox: true } }), { id: 'req-cmd-1', nowMs, timeoutMs: 60000 });
    assert.equal(rec.command, 'echo via-cmd', 'normalizeHookPayload must populate command from args.cmd');

    enqueueApprovalRequest(rec, { env });
    // Corrupt/partial pending entry omitting session field must not crash prefix search for another record.
    writeFileSync(join(env.AESOP_AGY_APPROVAL_DIR, 'pending', 'req-nosess.json'), JSON.stringify({
      version: 1,
      id: 'req-nosess',
      createdAtMs: nowMs - 500,
      expiresAtMs: nowMs + 60000,
      tool: 'run_command',
      request: 'run_command: echo missing session',
    }), 'utf8');

    const res = resolveApprovalRequest({ idOrIndex: 'sess-aaaa', decision: 'allow', env });
    assert.equal(res.ok, true, `prefix search must ignore missing session field; got ${JSON.stringify(res)}`);
    assert.equal(existsSync(fakeLog), true, 'resolveApprovalRequest without explicit dir must honor AESOP_AGY_APPROVAL_LOG');

    const posixCfg = recommendedHooksConfig({ hookScriptPath: '/tmp/dir\\with/$HOME/agy_approval_hook.mjs', platform: 'linux' });
    const posixCmd = posixCfg['aesop-tui-approvals'].PreToolUse[0].hooks[0].command;
    assert.equal(posixCmd, "node '/tmp/dir\\with/$HOME/agy_approval_hook.mjs'");

    const winCfg = recommendedHooksConfig({ hookScriptPath: 'C:\\tools\\hook.mjs', platform: 'win32' });
    const winCmd = winCfg['aesop-tui-approvals'].PreToolUse[0].hooks[0].command;
    assert.equal(winCmd, 'node "C:/tools/hook.mjs"');
  } finally {
    safeRm(dir);
  }
});

test('scope_narrowing_headless_agy_print_passes_through_untouched', async () => {
  assert.equal(typeof agyApprovals.isHeadlessAgyCommandLine, 'function', 'isHeadlessAgyCommandLine must be exported');
  for (const cmdline of [
    'agy.exe -p "do work"',
    'agy --print "do work"',
    'agy --prompt "do work"',
    'agy --model gemini --print "x"',
    'agy --dangerously-skip-permissions',
    'agy --mode auto',
    'agy acp',
  ]) {
    assert.equal(agyApprovals.isHeadlessAgyCommandLine(cmdline), true, `expected headless: ${cmdline}`);
  }
  assert.equal(agyApprovals.isHeadlessAgyCommandLine('agy --prompt-interactive "mention -p here"'), false, 'interactive session mentioning -p in prompt text must NOT be headless');
  assert.equal(agyApprovals.isHeadlessAgyCommandLine('agy --model gemini-4'), false);

  const dir = freshDir();
  try {
    const baseEnv = { AESOP_AGY_APPROVAL_DIR: dir, AESOP_AGY_APPROVAL_TIMEOUT_MS: '500', AESOP_AGY_APPROVAL_POLL_MS: '20' };
    const headlessPayloads = [
      { label: 'parent -p', env: baseEnv, extra: {}, parentCommandLine: 'agy.exe -p "run turn"' },
      { label: 'env AESOP_AGY_HEADLESS', env: { ...baseEnv, AESOP_AGY_HEADLESS: '1' }, extra: {}, parentCommandLine: 'agy' },
      { label: 'payload printMode', env: baseEnv, extra: { printMode: true }, parentCommandLine: 'agy' },
      { label: 'payload headless', env: baseEnv, extra: { headless: true }, parentCommandLine: 'agy' },
      { label: 'payload mode=auto', env: baseEnv, extra: { mode: 'auto' }, parentCommandLine: 'agy' },
    ];
    for (const c of headlessPayloads) {
      const res = await runApprovalHook({
        stdinText: JSON.stringify(makePayload({ conversationId: 'sess-hd', args: { CommandLine: 'git push', BypassSandbox: true }, extra: c.extra })),
        env: c.env,
        parentCommandLine: c.parentCommandLine,
        settings: {},
      });
      assert.deepEqual(res, {}, `headless case (${c.label}) must pass through {}; got ${JSON.stringify(res)}`);
    }
    assert.deepEqual(listPendingApprovals({ env: baseEnv }), [], 'headless pass-through must enqueue nothing');
    assert.deepEqual(readAuditEntries(dir), [], 'headless pass-through must not write audit entries');

    // Negative control: interactive agy --prompt-interactive with BypassSandbox must queue and time out with deny.
    const interactiveRes = await runApprovalHook({
      stdinText: JSON.stringify(makePayload({ conversationId: 'sess-int', args: { CommandLine: 'git push', BypassSandbox: true } })),
      env: { ...baseEnv, AESOP_AGY_APPROVAL_TIMEOUT_MS: '80' },
      parentCommandLine: 'agy --prompt-interactive "check -p handling"',
      settings: {},
    });
    assert.equal(interactiveRes.decision, 'deny', 'interactive prompt must still queue and time out');
  } finally {
    safeRm(dir);
  }
});

test('scope_narrowing_interactive_non_prompting_calls_pass_through_and_elevated_queue', async () => {
  assert.equal(typeof agyApprovals.classifyApprovalScope, 'function', 'classifyApprovalScope must be exported');
  const dir = freshDir();
  try {
    const env = { AESOP_AGY_APPROVAL_DIR: dir, AESOP_AGY_APPROVAL_TIMEOUT_MS: '80', AESOP_AGY_APPROVAL_POLL_MS: '20' };
    const settings = {
      allowNonWorkspaceAccess: false,
      permissions: { allow: ['command(git status)', 'command(npm test:*)'] },
      trustedWorkspaces: ['C:/trusted/ws'],
    };

    // Pass-through cases: sandboxed command, allowed exact command, allowed prefix without chaining, in-workspace edit, trustedWorkspace edit, read-only tool.
    const passthroughs = [
      makePayload({ args: { CommandLine: 'echo sandboxed' } }),
      makePayload({ args: { CommandLine: 'git status', BypassSandbox: true } }),
      makePayload({ args: { CommandLine: 'npm test -- --watch', BypassSandbox: true } }),
      makePayload({ toolName: 'write_file', cwd: 'C:/work/project-a', args: { Path: 'C:/work/project-a/sub/f.txt' } }),
      makePayload({ toolName: 'edit_file', cwd: 'C:/work/project-a', args: { TargetFile: 'C:/trusted/ws/file.js' } }),
      makePayload({ toolName: 'read_file', cwd: 'C:/work/project-a', args: { Path: 'C:/outside/secret.txt' } }),
    ];
    for (const p of passthroughs) {
      const res = await runApprovalHook({
        stdinText: JSON.stringify(p),
        env,
        parentCommandLine: 'agy',
        settings,
      });
      assert.deepEqual(res, {}, `non-prompting interactive call must pass through {}; payload=${JSON.stringify(p.toolCall)}`);
    }

    // Queueing cases: BypassSandbox command not allowlisted, chained allowlist bypass attempt, outside-workspace prefix-trap edit.
    const mustQueue = [
      makePayload({ args: { CommandLine: 'git push origin main', BypassSandbox: true } }),
      makePayload({ args: { CommandLine: 'npm test && rm -rf /tmp/x', BypassSandbox: true } }),
      makePayload({ toolName: 'write_file', cwd: 'C:/work/project-a', args: { Path: 'C:/work/project-a-other/escape.txt' } }),
    ];
    for (const p of mustQueue) {
      const res = await runApprovalHook({
        stdinText: JSON.stringify(p),
        env,
        parentCommandLine: 'agy',
        settings,
      });
      assert.equal(res.decision, 'deny', `elevated interactive call must queue (and time out to deny here); payload=${JSON.stringify(p.toolCall)}`);
    }
  } finally {
    safeRm(dir);
  }
});

test('chat_help_lists_approval_commands', async () => {
  const chunks = [];
  const code = await runChat({
    argv: ['--help'],
    stdout: { write: (s) => { chunks.push(String(s)); return true; } },
    stderr: { write: () => true },
  });
  assert.equal(code, 0);
  const text = chunks.join('');
  assert.ok(text.includes('/approvals'), text);
  assert.ok(text.includes('/approve'), text);
  assert.ok(text.includes('/deny'), text);
});
