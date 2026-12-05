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
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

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
  try {
    rmSync(dir, { recursive: true, force: true, maxRetries: 3, retryDelay: 50 });
  } catch {
    // Windows handle release lag never fails cleanup.
  }
}

function makePayload({
  conversationId = 'sess-aaaa-1111',
  cwd = 'C:/work/project-a',
  toolName = 'run_command',
  args = { CommandLine: 'git status', BypassSandbox: true },
  stepIdx = 2,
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
  };
}

function spawnHook(payloadText, env = {}) {
  return new Promise((resolve, reject) => {
    const proc = spawn(process.execPath, [HOOK_SCRIPT], {
      env: { ...process.env, ...env },
      stdio: ['pipe', 'pipe', 'pipe'],
      windowsHide: true,
    });
    const out = [];
    const err = [];
    const timer = setTimeout(() => {
      try { proc.kill(); } catch { /* ignore */ }
      reject(new Error('hook subprocess exceeded 10s test guard'));
    }, 10000);
    proc.stdout.on('data', (c) => out.push(c));
    proc.stderr.on('data', (c) => err.push(c));
    proc.on('error', (e) => { clearTimeout(timer); reject(e); });
    proc.on('close', (code) => {
      clearTimeout(timer);
      const stdout = Buffer.concat(out).toString('utf8');
      const stderr = Buffer.concat(err).toString('utf8');
      let json = null;
      try { json = JSON.parse(stdout.trim()); } catch { /* caller inspects stdout */ }
      resolve({ code, stdout, stderr, json });
    });
    proc.stdin.end(payloadText);
  });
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

    const reqB = normalizeHookPayload(makePayload({ conversationId: 'sess-b', cwd: '/repo/b', args: { CommandLine: 'npm test' } }), {
      id: 'req-0002',
      nowMs: 2000,
      timeoutMs: 60000,
      pid: 222,
    });
    const reqA = normalizeHookPayload(makePayload({ conversationId: 'sess-a', cwd: '/repo/a', args: { CommandLine: 'git push' } }), {
      id: 'req-0001',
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
    assert.deepEqual(pending.map((r) => r.id), ['req-0001', 'req-0002']);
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
      cwd: 'C:/Users/Mattt/proj-alpha',
      tool: 'run_command',
      request: 'run_command [BypassSandbox]: git push origin feat/x',
    },
    {
      id: 'req-2222',
      session: '89208166-8ddf-4566-be88-b1439b911933',
      cwd: 'C:/Users/Mattt/proj-beta',
      tool: 'write_file',
      request: 'write_file: C:/Users/Mattt/proj-beta/out.txt',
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
    assert.ok(classicJoined.includes('write_file: C:/Users/Mattt/proj-beta/out.txt'), classic);

    // Claude-agy chrome with pending approvals.
    const agyChrome = renderFrame(
      { chrome: 'claude-agy', transcript: [], inputBuffer: '', cursor: 0, status: {}, pendingApprovals },
      { columns: 100, rows: 24, color: false, unicode: true },
    );
    const aLines = agyChrome.split('\n');
    assert.ok(aLines.length <= 24, `claude-agy frame exceeded rows: ${aLines.length}`);
    for (const l of aLines) assert.ok(displayWidth(l) <= 100, `claude-agy line exceeded columns: ${l}`);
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
  const tui = await startTui({ dir });
  try {
    const hookPromise = spawnHook(JSON.stringify(makePayload({
      conversationId: 'sess-approve-01',
      cwd: 'C:/work/approve-dir',
      args: { CommandLine: 'echo APPROVE_ME', BypassSandbox: true },
    })), env);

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
    await tui.quit();
    safeRm(dir);
  }
});

// ---------------------------------------------------------------------------
// 4. Deny path & audit log
// ---------------------------------------------------------------------------

test('deny_path_blocks_hook_with_deny_reason_and_appends_audit_log', async () => {
  const dir = freshDir();
  const env = { AESOP_AGY_APPROVAL_DIR: dir, AESOP_AGY_APPROVAL_TIMEOUT_MS: '5000', AESOP_AGY_APPROVAL_POLL_MS: '25' };
  const tui = await startTui({ dir });
  try {
    const hookPromise = spawnHook(JSON.stringify(makePayload({
      conversationId: 'sess-deny-02',
      cwd: 'C:/work/deny-dir',
      args: { CommandLine: 'rm -rf dangerous', BypassSandbox: true },
    })), env);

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
    await tui.quit();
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
      args: { CommandLine: 'echo NEVER_ANSWERED' },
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
  const tui = await startTui({ dir, columns: 120, rows: 30 });
  try {
    const hook1 = spawnHook(JSON.stringify(makePayload({
      conversationId: 'sess-one-1111',
      cwd: 'C:/work/dir-one',
      args: { CommandLine: 'echo SESSION_ONE_CMD' },
    })), env);
    await sleep(60);
    const hook2 = spawnHook(JSON.stringify(makePayload({
      conversationId: 'sess-two-2222',
      cwd: 'C:/work/dir-two',
      toolName: 'write_file',
      args: { Path: 'C:/work/dir-two/target.txt' },
    })), env);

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

    // Verify resolveApprovalRequest rejects invalid decision fail-closed.
    const bad = resolveApprovalRequest({ idOrIndex: '1', decision: 'maybe', env });
    assert.equal(bad.ok, false);
  } finally {
    await tui.quit();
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
