// PURPOSE: this artifact exists to let Matt approve agy permission requests from every agy session inside the aesop chat TUI; status: real
// Run: node --import ./tests/helpers/isolated-env.mjs --test --test-force-exit tests/chat-agy-approvals.test.mjs

import { test } from 'node:test';
import { execSync } from 'node:child_process';
import { runApprovalHook } from '../chat/agy_approval_hook.mjs';
import { strict as assert } from 'node:assert';
import fs, { existsSync, mkdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { syncBuiltinESMExports } from 'node:module';
import { join } from 'node:path';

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
import { displayedApprovalRows, displayWidth, renderFrame } from '../chat/render.mjs';
import { runChat } from '../chat/cli.mjs';
import {
  HOOK_SCRIPT, isolatedHookEnv, signer, verifier,
  cleanupHooks,
  freshDir,
  makePayload,
  readAuditEntries,
  safeRm,
  sleep,
  spawnHook,
  startTui,
  waitUntil,
} from './helpers/agy-approvals-helper.mjs';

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

    writeFileSync(join(dir, 'pending', 'partial.tmp'), '{"id":"partial"}', 'utf8');
    writeFileSync(join(dir, 'pending', 'broken.json'), '{not valid json', 'utf8');
    mkdirSync(join(dir, 'answers'), { recursive: true });
    writeFileSync(join(dir, 'answers', 'req-ans1.json'), JSON.stringify({ id: 'req-ans1', decision: 'allow' }), 'utf8');

    const pending = listPendingApprovals({ env, nowMs: 2500 });
    assert.deepEqual(pending.map((r) => r.id), ['req-zzzz-older', 'req-aaaa-newer']);
    assert.equal(pending[0].session, 'sess-a');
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
  let watcher;
  try {
    watcher = watchPendingApprovals({
      env,
      intervalMs: 40,
      onChange: (list) => snapshots.push(list.map((r) => r.id)),
    });
    const req = normalizeHookPayload(makePayload({ conversationId: 'sess-live', cwd: '/live/dir', args: { CommandLine: 'ls -la', BypassSandbox: true } }), {
      id: 'req-live1',
      nowMs: Date.now(),
      timeoutMs: 60000,
      pid: 555,
    });
    enqueueApprovalRequest(req, { env });
    const seen = await waitUntil(() => snapshots.some((ids) => ids.includes('req-live1')), 2000);
    assert.equal(seen, true, `watcher must emit newly enqueued request; got ${JSON.stringify(snapshots)}`);
  } finally {
    try { watcher?.stop(); } finally { safeRm(dir); }
  }
});

test('render_pending_approvals_and_claude_agy_forwarding_are_bounded_and_clockless', () => {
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
    const emptyFrame = renderFrame({ transcript: [], inputBuffer: '', cursor: 0, status: {}, pendingApprovals: [] }, { columns: 80, rows: 24, color: false });
    const unsetFrame = renderFrame({ transcript: [], inputBuffer: '', cursor: 0, status: {} }, { columns: 80, rows: 24, color: false });
    assert.equal(emptyFrame, unsetFrame, 'empty pendingApprovals must match unset frame byte-for-byte');

    const classic = renderFrame(
      { transcript: [], inputBuffer: '', cursor: 0, status: {}, pendingApprovals },
      { columns: 100, rows: 24, color: false, unicode: false },
    );
    assert.equal(classic.includes('\x1b'), false);
    assert.ok(!/[^\x20-\x7e\n]/.test(classic));
    assert.ok(classic.split('\n').length <= 24);
    for (const l of classic.split('\n')) assert.ok(displayWidth(l) <= 100);
    assert.ok(classic.includes('[1]') && classic.includes('[2]'));
    assert.ok(classic.includes('7b2cc873') && classic.includes('proj-alpha'));
    assert.ok(classic.replace(/\s+/g, ' ').includes('write_file: C:/Users/example/proj-beta/out.txt'));

    const agyChrome = renderFrame(
      { chrome: 'claude-agy', transcript: [], inputBuffer: '', cursor: 0, status: {}, pendingApprovals },
      { columns: 100, rows: 24, color: false, unicode: true },
    );
    assert.ok(agyChrome.split('\n').length <= 24);
    for (const l of agyChrome.split('\n')) assert.ok(displayWidth(l) <= 100);
    assert.ok(agyChrome.includes('Pending agy approvals'));
    assert.ok(agyChrome.includes('[1]') && agyChrome.includes('[2]'));
    assert.ok(agyChrome.replace(/\s+/g, ' ').includes('git push origin feat/x'));
    assert.ok(agyChrome.includes('proj-beta'));

    const tiny = renderFrame(
      { transcript: [], inputBuffer: 'hi', cursor: 2, status: {}, pendingApprovals },
      { columns: 30, rows: 6, color: false, unicode: false },
    ).split('\n');
    assert.ok(tiny.length <= 6 && tiny[tiny.length - 1].startsWith('> '));
    for (const l of tiny) assert.ok(displayWidth(l) <= 30);

    assert.ok(renderApprovalLines(pendingApprovals, 80, false, false).length >= 3);
    assert.match(formatRequestSummary('run_command', { CommandLine: 'echo hi', BypassSandbox: true }), /run_command.*BypassSandbox.*echo hi/);
  } finally {
    Date.now = realNow;
  }
});

test('selectable approval frames distinguish quoted spaces at a hard wrap', () => {
  const opts = { columns: 80, rows: 24 };
  const frames = ['', ' ', '  ', '\\u0020'].map((suffix) => {
    const CommandLine = "echo '" + 'x'.repeat(73) + suffix + "test'";
    const request = formatRequestSummary('run_command', { CommandLine, BypassSandbox: true });
    const state = { pendingApprovals: [{ session: 'test', cwd: '/work', request }] };
    assert.equal(displayedApprovalRows(state, opts).get(1)?.request, request);
    const frame = renderFrame(state, opts);
    assert.match(frame, /test'/);
    assert.ok(frame.split('\n').every((line) => displayWidth(line) <= opts.columns));
    return frame;
  });
  assert.equal(new Set(frames).size, frames.length);
});

test('generated matcher lists every command alias and path tool', () => {
  const cfg = recommendedHooksConfig({ hookScriptPath: HOOK_SCRIPT });
  const names = cfg['aesop-tui-approvals'].PreToolUse[0].matcher.split('|');
  assert.deepEqual(names.sort(), ['run_command', 'run_shell_command', 'bash', 'shell', 'write_file',
    'edit_file', 'write_to_file', 'replace_file_content', 'multi_replace_file_content'].sort());
});

test('an oversized row leaves later complete requests selectable by their original number', () => {
  for (const chrome of ['classic', 'claude-agy']) {
    const state = { chrome, pendingApprovals: [
      { id: 'large', session: 'first', request: 'x'.repeat(3000) },
      { id: 'small', session: 'second', request: 'echo ready' },
      { id: 'huge', session: 'third', request: 'z'.repeat(3000) },
    ] };
    const opts = { columns: 80, rows: 24 };
    const frame = renderFrame(state, opts);
    assert.match(frame, /\[1\].*2 hidden/);
    assert.match(frame, /\[2\].*echo ready/);
    assert.deepEqual([...displayedApprovalRows(state, opts).keys()], [2]);
  }
});

test('a clipped wide glyph never counts as a displayed request', () => {
  const state = { chrome: 'claude-agy', pendingApprovals: [{ id: 'wide', session: 's', cwd: '/a', request: 'echo 一' }] };
  assert.equal(displayedApprovalRows(state, { columns: 7, rows: 60 }).size, 0);
});

test('displayed approvals exclude wrapped commands hidden by the claude-agy popup', () => {
  const state = {
    chrome: 'claude-agy', inputBuffer: 'first\n/', hint: 'choose a command',
    popup: ['/approve', '/deny', '/help', '/exit', '/clear', '/status'],
    pendingApprovals: [
      { rowNum: 4, id: 'first', request: 'echo shown' },
      { rowNum: 7, id: 'second', request: 'echo wrapped ' + 'x'.repeat(100) },
    ],
  };
  const opts = { columns: 96, rows: 17 };
  const frame = renderFrame(state, opts);
  assert.match(frame, /\[4\].*echo shown/);
  assert.match(frame, /\[7\].*hidden/);
  assert.doesNotMatch(frame, /echo wrapped/);
  assert.deepEqual([...displayedApprovalRows(state, opts).keys()], [4]);

  const closed = { ...state, popup: null };
  assert.match(renderFrame(closed, opts), /echo wrapped/);
  assert.deepEqual([...displayedApprovalRows(closed, opts).keys()], [4, 7]);
});

for (const opts of [undefined, { columns: 80 }]) {
  test('displayed approvals honor default dimensions with ' + (opts ? 'only columns' : 'no options'), () => {
    const pendingApprovals = Array.from({ length: 24 }, (_, i) => ({ request: 'echo cmd' + i }));
    const state = { pendingApprovals };
    const frame = renderFrame(state, opts);
    const shown = [...frame.matchAll(/\[(\d+)\] session=/g)].map((match) => Number(match[1]));
    assert.ok(shown.length > 0 && shown.length < pendingApprovals.length);
    assert.deepEqual([...displayedApprovalRows(state, opts).keys()], shown);
  });
}

test('approval deadline reserves time for denial before the runner timeout', async (t) => {
  for (const timeout of ['310000', '300000', '270001', undefined]) {
    const dir = freshDir();
    t.after(() => safeRm(dir));
    const env = { ...verifier, AESOP_AGY_APPROVAL_DIR: dir, AESOP_AGY_APPROVAL_TIMEOUT_MS: timeout };
    let tick = 1000;
    const hook = runApprovalHook({
      stdinText: JSON.stringify(makePayload()), env, now: () => tick, parentCommandLine: 'agy', settings: {},
    });
    const pending = listPendingApprovals({ env, nowMs: tick });
    tick += 320000;
    const result = await hook;
    assert.equal(result.decision, 'deny');
    if (timeout === undefined) {
      assert.equal(pending[0].expiresAtMs - pending[0].createdAtMs, 270000);
      assert.match(result.reason, /timed out/);
    } else {
      assert.equal(pending.length, 0, timeout + 'ms must never enqueue');
      assert.match(result.reason, /AESOP_AGY_APPROVAL_TIMEOUT_MS/);
      assert.equal(readAuditEntries(dir)[0].source, 'error');
    }
  }
});

test('generated command enforces a custom runner timeout before publishing', (t) => {
  const dir = freshDir();
  t.after(() => safeRm(dir));
  const config = recommendedHooksConfig({ hookScriptPath: HOOK_SCRIPT, timeoutSec: 2 });
  const hook = config['aesop-tui-approvals'].PreToolUse[0].hooks[0];
  assert.equal(hook.timeout, 2);
  const run = (timeout) => JSON.parse(execSync(hook.command, {
    input: JSON.stringify(makePayload()), encoding: 'utf8', timeout: 5000, windowsHide: true,
    env: isolatedHookEnv({
      AESOP_AGY_APPROVAL_DIR: dir, AESOP_AGY_PARENT_CMDLINE: 'agy',
      AESOP_AGY_SETTINGS_PATH: join(dir, 'settings.json'), AESOP_AGY_APPROVAL_TIMEOUT_MS: timeout,
    }),
  }));
  assert.equal(run('1900').decision, 'deny');
  assert.equal(existsSync(join(dir, 'pending')), false);
  assert.equal(readAuditEntries(dir)[0].source, 'error');
  assert.match(run('100').reason, /timed out/);
  assert.equal(readAuditEntries(dir)[1].source, 'timeout');
});

test('hook configuration rejects invalid runner timeout values', () => {
  for (const timeoutSec of [0, -1, 1.5, Infinity, '2 extra']) {
    assert.throws(() => recommendedHooksConfig({ hookScriptPath: HOOK_SCRIPT, timeoutSec }), RangeError);
  }
});

test('approve_and_deny_paths_unblock_hooks_with_audit_log', async () => {
  const dir = freshDir();
  const env = { AESOP_AGY_APPROVAL_DIR: dir, AESOP_AGY_SETTINGS_PATH: join(dir, 'settings.json'), AESOP_AGY_APPROVAL_TIMEOUT_MS: '5000', AESOP_AGY_APPROVAL_POLL_MS: '25' };
  let tui = null;
  const hooks = [];
  try {
    tui = await startTui({ dir });
    try {
      const h1 = spawnHook(JSON.stringify(makePayload({
        conversationId: 'sess-approve-01',
        cwd: 'C:/work/approve-dir',
        args: { CommandLine: 'echo APPROVE_ME', BypassSandbox: true },
      })), env);
      hooks.push(h1);
      assert.equal(await waitUntil(() => tui.latestFrame().includes('echo APPROVE_ME')), true);
      await tui.submit('/approve 1');
      const r1 = await h1;
      assert.equal(r1.code, 0);
      assert.equal(r1.json?.decision, 'allow');
      assert.equal(await waitUntil(() => !tui.latestFrame().includes('Pending agy approvals')), true);

      const h2 = spawnHook(JSON.stringify(makePayload({
        conversationId: 'sess-deny-02',
        cwd: 'C:/work/deny-dir',
        args: { CommandLine: 'rm -rf dangerous', BypassSandbox: true },
      })), env);
      hooks.push(h2);
      assert.equal(await waitUntil(() => tui.latestFrame().includes('rm -rf dangerous')), true);
      await tui.submit('/deny 1 too risky');
      assert.match(tui.latestFrame(), /\[2\] session=sess-deny-02/);
      assert.equal(readAuditEntries(dir).length, 1, 'stale deny must leave the second request pending');
      await tui.submit('/deny 2 too risky');
      const r2 = await h2;
      assert.equal(r2.code, 0);
      assert.equal(r2.json?.decision, 'deny');
      assert.match(r2.json?.reason ?? '', /too risky/);

      const audit = readAuditEntries(dir);
      assert.equal(audit.length, 2);
      assert.equal(audit[0].answer, 'allow');
      assert.equal(audit[1].answer, 'deny');
      assert.match(audit[1].reason, /too risky/);
    } finally {
      await cleanupHooks(hooks);
      if (tui) await tui.quit();
    }
  } finally {
    safeRm(dir);
  }
});

test('two_sessions_asking_at_once_both_appear_and_resolve_independently', async () => {
  const dir = freshDir();
  const env = { AESOP_AGY_APPROVAL_DIR: dir, AESOP_AGY_SETTINGS_PATH: join(dir, 'settings.json'), AESOP_AGY_APPROVAL_TIMEOUT_MS: '8000', AESOP_AGY_APPROVAL_POLL_MS: '25' };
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
      assert.equal(await waitUntil(() => listPendingApprovals({ env }).some((r) => r.session === 'sess-one-1111'), 4000), true);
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
      assert.equal(bothVisible, true);

      await tui.submit('/approve');
      assert.match(tui.allOutput(), /multiple pending/i);
      assert.equal(listPendingApprovals({ env }).length, 2);

      let hook2Done = false;
      hook2.then(() => { hook2Done = true; });
      await tui.submit('/approve 1');
      const res1 = await hook1;
      assert.equal(res1.code, 0);
      assert.equal(res1.json?.decision, 'allow');
      await sleep(60);
      assert.equal(hook2Done, false);
      assert.equal(listPendingApprovals({ env }).length, 1);

      const bad = resolveApprovalRequest({ idOrIndex: '2', decision: 'maybe', env });
      assert.equal(bad.ok, false);
      assert.equal(listPendingApprovals({ env }).length, 1);

      await tui.submit('/deny 2 hold off');
      const res2 = await hook2;
      assert.equal(res2.code, 0);
      assert.equal(res2.json?.decision, 'deny');
      assert.match(res2.json?.reason ?? '', /hold off/);

      await tui.submit('/approvals');
      assert.match(tui.allOutput(), /no pending agy requests/i);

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

test('p1_cli_external_resolution_keeps_panel_numbers_and_resolver_in_sync', async () => {
  const dir = freshDir();
  const env = { AESOP_AGY_APPROVAL_DIR: dir, AESOP_AGY_APPROVAL_TIMEOUT_MS: '8000', AESOP_AGY_APPROVAL_POLL_MS: '25' };
  let tui = null;
  try {
    const baseMs = Date.now();
    const reqA = normalizeHookPayload(makePayload({ conversationId: 'sess-sync-a', cwd: '/repo/a', args: { CommandLine: 'echo SYNC_A', BypassSandbox: true } }), { id: 'req-sync-a', nowMs: baseMs, timeoutMs: 60000 });
    const reqB = normalizeHookPayload(makePayload({ conversationId: 'sess-sync-b', cwd: '/repo/b', args: { CommandLine: 'echo SYNC_B', BypassSandbox: true } }), { id: 'req-sync-b', nowMs: baseMs + 1000, timeoutMs: 60000 });
    const reqC = normalizeHookPayload(makePayload({ conversationId: 'sess-sync-c', cwd: '/repo/c', args: { CommandLine: 'echo SYNC_C', BypassSandbox: true } }), { id: 'req-sync-c', nowMs: baseMs + 2000, timeoutMs: 60000 });
    enqueueApprovalRequest(reqA, { env });
    enqueueApprovalRequest(reqB, { env });
    enqueueApprovalRequest(reqC, { env });

    tui = await startTui({ dir, columns: 120, rows: 30 });
    try {
      await tui.submit('/approvals');
      assert.ok(tui.latestFrame().includes('[1]') && tui.latestFrame().includes('[2]') && tui.latestFrame().includes('[3]'));

      // External session resolves A while TUI is live.
      rmSync(join(dir, 'pending', `${reqA.id}.json`));
      const repainted = await waitUntil(() => {
        const panelLines = tui.latestFrame().split('\n').filter((l) => !l.trimStart().startsWith('*')).join('\n');
        return panelLines.includes('Pending agy approvals (2)') && !panelLines.includes('echo SYNC_A') && panelLines.includes('echo SYNC_B');
      }, 3000);
      assert.equal(repainted, true, `panel must repaint without A; frame:\n${tui.latestFrame()}`);

      const f = tui.latestFrame().split('\n').filter((l) => !l.trimStart().startsWith('*')).join('\n');
      assert.ok(f.includes('[2]') && f.includes('[3]'), `B and C must retain panel numbers [2] and [3] matching resolver; frame:\n${f}`);
      assert.match(f, /^ *\[2\] session=sess-sync-b .*echo SYNC_B/m);
      assert.match(f, /^ *\[3\] session=sess-sync-c .*echo SYNC_C/m);

      // Stale row 1 must be refused, never approving B!
      await tui.submit('/approve 1');
      assert.equal(existsSync(join(dir, 'answers', `${reqB.id}.json`)), false, 'stale /approve 1 must not approve B');

      // /approve 2 must approve B (labeled [2] on screen), NOT C ([3])!
      await tui.submit('/approve 2');
      assert.equal(existsSync(join(dir, 'answers', `${reqB.id}.json`)), true, '/approve 2 must approve B (displayed as [2])');
      assert.equal(existsSync(join(dir, 'answers', `${reqC.id}.json`)), false, '/approve 2 must NOT approve C');
    } finally {
      if (tui) await tui.quit();
    }
  } finally {
    safeRm(dir);
  }
});

function pendingFixture(t, args) {
  const dir = freshDir();
  t.after(() => safeRm(dir));
  const req = normalizeHookPayload(makePayload({ args }), { id: 'req-visible' });
  const pending = enqueueApprovalRequest(req, { dir });
  return { dir, req, pending, answer: join(dir, 'answers', req.id + '.json') };
}

for (const [name, idOrIndex, snapshot] of [
  ['numeric row with empty IDs', '1', { displayedIds: [] }],
  ['numeric row with conflicting snapshots', '1', { displayedIds: [], displayedRowMap: { 1: 'req-visible' } }],
  ['bare approval with empty IDs', '', { displayedIds: [] }],
  ['bare approval with empty object', '', { displayedRowMap: {} }],
  ['bare approval with empty Map', '', { displayedRowMap: new Map() }],
  ['bare approval with a stale row', '', { displayedRowMap: { 7: 'req-gone' } }],
  ['bare approval with duplicate rows', '', { displayedRowMap: { 7: 'req-visible', 8: 'req-visible' } }],
  ['exact ID outside snapshot', 'req-visible', { displayedRowMap: {} }],
  ['ID prefix outside snapshot', 'req-vis', { displayedIds: ['req-gone'] }],
  ['session prefix outside snapshot', 'sess-aaaa', { displayedRowMap: { 1: 'req-gone' } }],
]) {
  test('reject unseen request by ' + name, (t) => {
    const { dir, answer, pending } = pendingFixture(t);
    const result = resolveApprovalRequest({ dir, env: signer, decision: 'allow', idOrIndex, ...snapshot });
    assert.equal(result.ok, false);
    assert.equal(existsSync(answer), false);
    assert.equal(existsSync(pending), true);
    assert.deepEqual(readAuditEntries(dir), []);
  });
}

test('bare approval refuses a second pending request outside the displayed snapshot', (t) => {
  const { dir, req, answer } = pendingFixture(t);
  const options = { dir, env: signer, decision: 'allow', displayedRowMap: { 7: req } };
  enqueueApprovalRequest({ ...req, id: 'req-other' }, { dir });
  const result = resolveApprovalRequest(options);
  assert.equal(result.ok, false);
  assert.match(result.error, /multiple pending requests \(2\)/);
  assert.equal(existsSync(answer), false);
  assert.equal(listPendingApprovals({ dir }).length, 2);
  assert.equal(resolveApprovalRequest({ ...options, idOrIndex: '7' }).entry.id, req.id);
});

for (const key of ['req-visible', 'req-vis']) {
  test('report stable displayed row for ' + key, (t) => {
    const { dir, req } = pendingFixture(t);
    const result = resolveApprovalRequest({ dir, env: signer, decision: 'allow', idOrIndex: key, displayedRowMap: { 7: req.id } });
    assert.equal(result.rowIndex, 7);
  });
}

for (const consumed of [false, true]) {
  test('only one resolver wins even when answer consumed = ' + consumed, (t) => {
    const { dir, answer, req } = pendingFixture(t);
    const options = { dir, env: signer, displayedIds: [req.id] };
    // Interleave deterministically after selection, while the outer resolver formats its reason.
    const reason = {
      toString() {
        const winner = resolveApprovalRequest({ ...options, decision: 'deny' });
        assert.equal(winner.ok, true);
        if (consumed) rmSync(answer);
        return 'late approval';
      },
    };
    const late = resolveApprovalRequest({ ...options, decision: 'allow', reason });
    assert.equal(late.ok, false);
    if (consumed) assert.equal(existsSync(answer), false);
    else assert.equal(JSON.parse(readFileSync(answer, 'utf8')).decision, 'deny');
    assert.deepEqual(readAuditEntries(dir).map((entry) => entry.answer), ['deny']);
  });
}

test('queue preserves the full command and visibly escapes separators in summaries', (t) => {
  const command = 'echo ready\npwd\r\n' + 'x'.repeat(550) + '\techo END';
  const { dir } = pendingFixture(t, { CommandLine: command });
  const [stored] = listPendingApprovals({ dir });
  assert.equal(stored.command, command);
  assert.equal(stored.request, 'run_command: echo ready\\npwd\\r\\n' + 'x'.repeat(550) + '\\techo END');
  const panel = renderApprovalLines([stored], 100, false, false).map((line) => line.trimStart()).join(' ');
  assert.match(panel, /echo ready\\\\npwd\\\\r\\\\n/);
  assert.match(panel, /\\\\techo END/);
  const literalPanel = renderApprovalLines([{ ...stored, request: formatRequestSummary('run_command', { CommandLine: 'echo ready\\npwd' }) }], 100, false, false).map((line) => line.trimStart()).join(' ');
  assert.notEqual(panel, literalPanel);
});

test('panel distinguishes line breaks from spaces in raw approval requests', () => {
  const panel = renderApprovalLines([{ request: 'echo done\ngit push\r\npwd' }], 100, false, false);
  assert.match(panel.join('\n'), /echo done\\ngit push\\r\\npwd/);
});

test('stale typed row cannot resolve a replacement after an empty queue', async (t) => {
  const { dir, pending } = pendingFixture(t);
  const tui = await startTui({ dir });
  t.after(() => tui.quit());
  assert.match(tui.latestFrame(), /\[1\] session=sess-aaaa/);
  tui.type('/approve 1');
  rmSync(pending);
  assert.ok(await waitUntil(() => !tui.latestFrame().includes('Pending agy approvals')));
  const next = normalizeHookPayload(makePayload({ conversationId: 'replacement' }), { id: 'req-next' });
  enqueueApprovalRequest(next, { dir });
  assert.ok(await waitUntil(() => tui.latestFrame().includes('session=replacement')));
  tui.enter();
  assert.equal(existsSync(join(dir, 'answers', 'req-next.json')), false);
  assert.match(tui.latestFrame(), /\[2\] session=replacement/);
  await tui.submit('/approve 2');
  assert.equal(readAuditEntries(dir)[0].session, 'replacement');
});

test('changed session under the same ID invalidates the displayed row', async (t) => {
  const { dir, req, answer } = pendingFixture(t);
  const tui = await startTui({ dir });
  t.after(() => tui.quit());
  assert.match(tui.latestFrame(), /\[1\] session=sess-aaaa/);
  enqueueApprovalRequest({ ...req, session: 'replacement' }, { dir });
  await tui.submit('/approve 1');
  assert.equal(existsSync(answer), false);
  assert.match(tui.latestFrame(), /\[2\] session=replacement/);
});

test('overflow identifies a wrapped request and blocks approval of its hidden command', async (t) => {
  const { dir, answer } = pendingFixture(t, { CommandLine: 'echo ' + 'x'.repeat(360) + '\npwd' });
  const tui = await startTui({ dir, columns: 60, rows: 8 });
  t.after(() => tui.quit());
  assert.match(tui.latestFrame(), /\[1\].*sess-aaaa.*hidden/i);
  await tui.submit('/approve 1');
  assert.equal(existsSync(answer), false);
});


test('bare approval typed before the first request cannot follow a watcher update', async (t) => {
  const dir = freshDir();
  t.after(() => safeRm(dir));
  const tui = await startTui({ dir });
  t.after(() => tui.quit());
  tui.type('/approve');
  const req = normalizeHookPayload(makePayload(), { id: 'req-late' });
  enqueueApprovalRequest(req, { dir });
  assert.ok(await waitUntil(() => tui.latestFrame().includes('git status')));
  tui.enter();
  assert.equal(existsSync(join(dir, 'answers', 'req-late.json')), false);
  await tui.submit('/approve');
  assert.equal(readAuditEntries(dir)[0].id, req.id);
});

test('literal backslash n is distinct from a shell newline', () => {
  const summary = (cmd) => formatRequestSummary('run_command', { cmd });
  assert.notEqual(summary('echo ready\\npwd'), summary('echo ready\npwd'));
});

test('callers without a snapshot can still resolve the only pending request', (t) => {
  const { dir, req } = pendingFixture(t);
  const result = resolveApprovalRequest({ dir, env: signer, decision: 'deny' });
  assert.equal(result.ok, true);
  assert.equal(result.entry.id, req.id);
});


test('a second resolver cannot publish while the first is committing its answer', (t) => {
  const { dir, answer, req } = pendingFixture(t);
  const options = { dir, env: signer, displayedIds: [req.id] };
  const rename = fs.renameSync;
  let competing;
  try {
    fs.renameSync = (from, to) => {
      if (to === answer && !competing) {
        competing = 'in progress';
        competing = resolveApprovalRequest({ ...options, decision: 'allow' });
      }
      return rename(from, to);
    };
    syncBuiltinESMExports();
    assert.equal(resolveApprovalRequest({ ...options, decision: 'deny' }).ok, true);
    assert.equal(competing.ok, false);
    assert.equal(JSON.parse(readFileSync(answer, 'utf8')).decision, 'deny');
    assert.deepEqual(readAuditEntries(dir).map((entry) => entry.answer), ['deny']);
  } finally {
    fs.renameSync = rename;
    syncBuiltinESMExports();
  }
});


test('a prefix cannot become unambiguous because one displayed request disappeared', (t) => {
  const { dir, req, answer } = pendingFixture(t);
  const result = resolveApprovalRequest({
    dir, env: signer, decision: 'allow', idOrIndex: 'req-', displayedRowMap: { 1: 'req-gone', 2: req.id },
  });
  assert.equal(result.ok, false);
  assert.equal(existsSync(answer), false);
  assert.deepEqual(readAuditEntries(dir), []);
});


test('chat prints the hook configuration without starting a TUI', async () => {
  let output = '';
  const code = await runChat({ argv: ['--agy-hooks-config'], stdout: { write: text => { output += text; } } });
  assert.equal(code, 0);
  assert.deepEqual(JSON.parse(output), recommendedHooksConfig({ hookScriptPath: HOOK_SCRIPT }));
});

test('approval commands take precedence over harness routes', async (t) => {
  const { dir, answer } = pendingFixture(t);
  const config = join(dir, 'registry.json');
  writeFileSync(config, JSON.stringify({
    providers: { A: { type: 'openai-compatible', base_url: 'http://127.0.0.1:1', is_local: true, models: ['m'] } },
    default: 'A/m', routes: { deny: 'A/m' },
  }));
  const fetch = t.mock.method(globalThis, 'fetch', async () => { throw new Error('unexpected model call'); });
  const tui = await startTui({ dir, config });
  t.after(() => tui.quit());
  await tui.submit('/deny 1 private reason');
  assert.equal(fetch.mock.callCount(), 0);
  assert.equal(JSON.parse(readFileSync(answer, 'utf8')).reason, 'private reason');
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
  assert.ok(text.includes('/approvals') && text.includes('/approve') && text.includes('/deny'));
});

test('approval_dir_and_log_reject_drive_relative_windows_overrides', () => {
  assert.throws(
    () => approvalDir({ HOME: 'C:\\Users\\test', AESOP_AGY_APPROVAL_DIR: 'D:approvals' }, 'win32'),
    /drive-relative/i,
  );
  assert.throws(
    () => approvalLogPath(
      { HOME: 'C:\\Users\\test', AESOP_AGY_APPROVAL_DIR: 'C:\\q', AESOP_AGY_APPROVAL_LOG: 'D:audit.jsonl' },
      'win32',
    ),
    /drive-relative/i,
  );
});

test('approval_dir_and_log_accept_absolute_relative_and_linux_overrides', () => {
  assert.equal(
    approvalDir({ HOME: 'C:\\Users\\test', AESOP_AGY_APPROVAL_DIR: 'D:\\approvals' }, 'win32'),
    'D:\\approvals',
  );
  assert.equal(
    approvalDir({ HOME: 'C:\\Users\\test', AESOP_AGY_APPROVAL_DIR: '\\\\server\\share\\q' }, 'win32'),
    '\\\\server\\share\\q',
  );
  assert.equal(
    approvalLogPath(
      { HOME: 'C:\\Users\\test', AESOP_AGY_APPROVAL_DIR: 'C:\\q', AESOP_AGY_APPROVAL_LOG: 'D:/audit.jsonl' },
      'win32',
    ),
    'D:/audit.jsonl',
  );

  const relDir = approvalDir({ HOME: 'C:\\Users\\test', AESOP_AGY_APPROVAL_DIR: 'rel-queue' }, 'win32');
  assert.ok(relDir.endsWith(join('.aesop', 'state', 'rel-queue')));

  const relLog = approvalLogPath(
    { HOME: 'C:\\Users\\test', AESOP_AGY_APPROVAL_DIR: 'C:\\q', AESOP_AGY_APPROVAL_LOG: 'custom.jsonl' },
    'win32',
  );
  assert.ok(relLog.endsWith(join('q', 'custom.jsonl')));

  assert.doesNotThrow(() => approvalDir({ HOME: '/home/test', AESOP_AGY_APPROVAL_DIR: 'D:approvals' }, 'linux'));
});
