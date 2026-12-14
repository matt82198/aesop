// Hook subprocess fail-closed, deadline accounting, and symlink entrypoint tests.
// Run: node --import ./tests/helpers/isolated-env.mjs --test --test-force-exit tests/chat-agy-approval-hook.test.mjs

import { test } from 'node:test';
import { strict as assert } from 'node:assert';
import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { PassThrough } from 'node:stream';
import { mkdirSync, readFileSync, readdirSync, symlinkSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { pathToFileURL } from 'node:url';

import {
  approvalRequestDigest,
  enqueueApprovalRequest,
  formatRequestSummary,
  isHeadlessAgyCommandLine,
  listPendingApprovals,
  normalizeHookPayload,
  resolveApprovalRequest,
} from '../chat/agy_approvals.mjs';
import { displayedApprovalRows, escapeApprovalText, renderFrame } from '../chat/render.mjs';
import {
  defaultDetectParentCommandLine,
  isHookMainModule,
  runApprovalHook,
} from '../chat/agy_approval_hook.mjs';
import {
  HOOK_SCRIPT, isolatedHookEnv, signer, otherSigner, verifier,
  freshDir,
  makePayload,
  readAuditEntries,
  safeRm,
  spawnHook,
  waitUntil,
} from './helpers/agy-approvals-helper.mjs';

test('file approvals distinguish whitespace, controls and literal escapes in the panel', () => {
  const paths = ['file', ' file ', '   ', 'a\nb', 'a\\nb', 'a\tb', 'a\x1b[31mb', '"\u202e\u200b\u0085'];
  const requests = paths.map((TargetFile) => formatRequestSummary('edit_file', { TargetFile }));
  assert.notEqual(requests[0], requests[1]);
  const frames = [];
  for (const [i, request] of requests.entries()) {
    const encoded = request.slice('edit_file: '.length);
    assert.match(encoded, /^"[\x21-\x7e]*"$/);
    assert.equal(JSON.parse(encoded), paths[i]);
    const frame = renderFrame({ pendingApprovals: [{ request }] }, { columns: 140, rows: 12 });
    assert.ok(frame.includes(escapeApprovalText(request)));
    frames.push(frame);
  }
  assert.equal(new Set(frames).size, paths.length);
});

test('file approvals retain the full target for overflow refusal and audit', (t) => {
  const dir = freshDir();
  t.after(() => safeRm(dir));
  const path = '/folder'.repeat(160) + '/final name\n';
  const payload = makePayload({ toolName: 'write_file', args: { Path: path } });
  enqueueApprovalRequest(normalizeHookPayload(payload), { dir });
  const state = { pendingApprovals: listPendingApprovals({ dir }) };
  const small = displayedApprovalRows(state, { columns: 80, rows: 16 });
  assert.equal(small.size, 0);
  assert.equal(resolveApprovalRequest({ dir, env: signer, displayedRowMap: small, decision: 'allow' }).ok, false);
  const large = displayedApprovalRows(state, { columns: 80, rows: 32 });
  assert.equal(large.size, 1);
  assert.equal(resolveApprovalRequest({ dir, env: signer, displayedRowMap: large, decision: 'deny' }).ok, true);
  const [entry] = readAuditEntries(dir);
  assert.equal(entry.request, state.pendingApprovals[0].request);
  assert.equal(JSON.parse(entry.request.slice('write_file: '.length)), path);
});

// Keep process and built-in overrides confined to the hook subprocess.
function hookEnv(dir, preload = '') {
  return {
    ...verifier,
    AESOP_AGY_APPROVAL_DIR: dir,
    AESOP_AGY_APPROVAL_LOG: join(dir, 'audit.jsonl'),
    AESOP_AGY_APPROVAL_TIMEOUT_MS: '500',
    AESOP_AGY_SETTINGS_PATH: join(dir, 'settings.json'),
    AESOP_AGY_PARENT_CMDLINE: 'agy',
    NODE_OPTIONS: preload ? `--import=data:text/javascript;base64,${Buffer.from(preload).toString('base64')}` : '',
  };
}

for (const [platform, interactive] of [['linux', false], ['darwin', false], ['linux', true]]) {
  const scenario = interactive ? 'keeps -p inside a prompt argument' : 'keeps headless parent when the next ancestor exits';
  test(`${platform} ${scenario}`, async (t) => {
    const dir = freshDir();
    t.after(() => safeRm(dir));
    const argv = interactive ? ['agy', '--prompt-interactive', 'mention -p here'] : ['agy', '-p'];
    const env = hookEnv(dir, `
      import fs from 'node:fs';
      import cp from 'node:child_process';
      import { syncBuiltinESMExports } from 'node:module';
      Object.defineProperty(process, 'platform', { value: '${platform}' });
      Object.defineProperty(process, 'ppid', { get: () => 555, configurable: true });
      const read = fs.readFileSync;
      fs.readFileSync = (path, ...args) => {
        if (path === '/proc/555/cmdline') {
          const raw = ${JSON.stringify(argv.join('\0') + '\0')};
          return args[0] === 'utf8' ? raw : Buffer.from(raw);
        }
        if (path === '/proc/555/stat') return '555 (agy) S ${interactive ? 1 : 444}';
        if (path === '/proc/444/cmdline') throw new Error('ancestor gone');
        return read(path, ...args);
      };
      cp.execFileSync = (cmd, args) => {
        if (cmd === 'ps' && args.at(-1) === '555') return '444 agy -p';
        throw new Error('ancestor gone');
      };
      syncBuiltinESMExports();
    `);
    env.AESOP_AGY_PARENT_CMDLINE = '';
    const result = await spawnHook(JSON.stringify(makePayload()), env);
    assert.equal(result.code, 0, result.stderr);
    if (interactive) {
      assert.equal(result.json?.decision, 'deny');
      assert.equal(readAuditEntries(dir)[0]?.source, 'timeout');
      return;
    }
    assert.deepEqual(result.json, {});
    assert.deepEqual(readAuditEntries(dir), []);
  });
}

test('CLI denies and exits before the runner timeout even when stdin stays open', async (t) => {
  const dir = freshDir();
  t.after(() => safeRm(dir));
  const env = isolatedHookEnv({ ...hookEnv(dir), AESOP_AGY_APPROVAL_TIMEOUT_MS: '200' });
  const child = spawn(process.execPath, [HOOK_SCRIPT, '--runner-timeout-sec=2'], {
    env, windowsHide: true, timeout: 2000,
  });
  let stdout = '';
  child.stdout.on('data', chunk => { stdout += chunk; });
  child.stdin.write('{"toolCall":');
  const [code, signal] = await once(child, 'close');
  assert.equal(code, 0, 'runner killed the hook: ' + signal);
  const out = JSON.parse(stdout);
  assert.equal(out.decision, 'deny');
  assert.match(out.reason, /timed out.*stdin/i);
  assert.deepEqual(readAuditEntries(dir).map(entry => entry.source), ['timeout']);
  assert.deepEqual(listPendingApprovals({ env }), []);
});

test('slow stdin consumes the same deadline as the TUI approval wait', async (t) => {
  const dir = freshDir();
  t.after(() => safeRm(dir));
  const env = hookEnv(dir);
  const stdin = new PassThrough();
  let clock = 10000;
  const hook = runApprovalHook({ stdin, env, now: () => clock });
  clock += 200;
  stdin.end(JSON.stringify(makePayload()));
  const pending = () => listPendingApprovals({ env, nowMs: clock })[0];
  assert.ok(await waitUntil(() => pending() || readAuditEntries(dir).length));
  const req = pending();
  assert.equal(req?.expiresAtMs, 10500);
  clock = 10501;
  writeFileSync(join(dir, 'answers', `${req.id}.json`), JSON.stringify(allowAnswer(req)));
  const out = await hook;
  assert.equal(out.decision, 'deny');
  assert.match(out.reason, /timed out/i);
});

test('CLI flushes a buffered denial before exiting', async (t) => {
  const dir = freshDir();
  t.after(() => safeRm(dir));
  const env = hookEnv(dir, `
    const write = process.stdout.write.bind(process.stdout);
    process.stdout.write = (...args) => {
      setTimeout(() => write(...args), 25);
      return false;
    };
  `);
  const result = await spawnHook('{broken', env);
  assert.equal(result.code, 0, result.stderr);
  assert.equal(result.json?.decision, 'deny');
});

function allowAnswer(req) {
  return { id: req.id, session: req.session, requestDigest: approvalRequestDigest(req), decision: 'allow' };
}

for (const problem of ['unsigned', 'other signer', 'flipped denial', 'changed reason', 'replay', 'corrupt signature']) {
  test('queue writer cannot authorize a request via ' + problem, async (t) => {
    const dir = freshDir();
    t.after(() => safeRm(dir));
    const env = hookEnv(dir);
    const hook = runApprovalHook({ stdinText: JSON.stringify(makePayload()), env });
    const [req] = listPendingApprovals({ env });
    if (problem === 'replay') enqueueApprovalRequest({ ...req, id: 'different-request' }, { dir });
    const result = resolveApprovalRequest({
      dir, env: problem === 'other signer' ? otherSigner : signer,
      idOrIndex: problem === 'replay' ? 'different-request' : req.id,
      decision: problem === 'flipped denial' ? 'deny' : 'allow',
    });
    assert.equal(result.ok, true);
    const answer = JSON.parse(readFileSync(result.answerPath, 'utf8'));
    if (problem === 'unsigned') delete answer.signature;
    if (problem === 'corrupt signature') answer.signature += '!';
    if (problem === 'changed reason') answer.reason = 'modified';
    Object.assign(answer, allowAnswer(req));
    writeFileSync(join(dir, 'answers', req.id + '.json'), JSON.stringify(answer));
    const out = await hook;
    assert.equal(out.decision, 'deny');
    assert.match(out.reason, /signature/);
    assert.equal(readAuditEntries(dir).at(-1).answer, 'deny');
  });
}

test('missing or malformed public pin denies before publishing a request', async (t) => {
  const dir = freshDir();
  t.after(() => safeRm(dir));
  for (const pin of [undefined, 'bad', verifier.AESOP_AGY_APPROVAL_PUBLIC_KEY + '!']) {
    const env = { ...hookEnv(dir), AESOP_AGY_APPROVAL_PUBLIC_KEY: pin };
    const hook = runApprovalHook({ stdinText: JSON.stringify(makePayload()), env });
    assert.deepEqual(listPendingApprovals({ env }), []);
    assert.equal((await hook).decision, 'deny');
  }
});

test('missing, malformed or in-queue signing key leaves the request pending', (t) => {
  const dir = freshDir();
  t.after(() => safeRm(dir));
  enqueueApprovalRequest(normalizeHookPayload(makePayload()), { dir });
  const inside = join(dir, 'key.pem');
  writeFileSync(inside, readFileSync(signer.AESOP_AGY_APPROVAL_SIGNING_KEY_FILE));
  for (const file of [undefined, HOOK_SCRIPT, inside]) {
    const env = { AESOP_AGY_APPROVAL_SIGNING_KEY_FILE: file };
    const result = resolveApprovalRequest({ dir, env, decision: 'allow' });
    assert.equal(result.ok, false);
    assert.match(result.error, /signing key/);
    assert.equal(listPendingApprovals({ dir }).length, 1);
    assert.deepEqual(readAuditEntries(dir), []);
  }
});

for (const persistent of [false, true]) {
  test(`answer lock ${persistent ? 'denies at deadline' : 'retries on a later poll'}`, async (t) => {
    const dir = freshDir();
    t.after(() => safeRm(dir));
    const env = hookEnv(dir, `
      import fs from 'node:fs';
      import { syncBuiltinESMExports } from 'node:module';
      import { dirname, basename } from 'node:path';
      const read = fs.readFileSync;
      let locked = true;
      fs.readFileSync = (path, ...args) => {
        if (locked && typeof path === 'string' && basename(dirname(path)) === 'answers' && fs.existsSync(path)) {
          if (!${persistent}) setImmediate(() => { locked = false; });
          throw Object.assign(new Error('locked'), { code: 'EBUSY' });
        }
        return read(path, ...args);
      };
      syncBuiltinESMExports();
    `);
    env.AESOP_AGY_APPROVAL_TIMEOUT_MS = '1500';
    const hook = spawnHook(JSON.stringify(makePayload()), env);
    assert.ok(await waitUntil(() => listPendingApprovals({ env }).length === 1));
    assert.equal(resolveApprovalRequest({ dir, env: signer, decision: 'allow' }).ok, true);
    const result = await hook;
    assert.equal(result.code, 0, result.stderr);
    assert.equal(result.json?.decision, persistent ? 'deny' : 'allow');
    if (persistent) assert.match(result.json.reason, /timed out/i);
  });
}

for (const field of ['session', 'command']) {
  test(`a refreshed approval for a replaced ${field} cannot authorize the waiting hook`, async (t) => {
    const dir = freshDir();
    t.after(() => safeRm(dir));
    const env = hookEnv(dir);
    const hook = runApprovalHook({ stdinText: JSON.stringify(makePayload()), env });
    const [req] = listPendingApprovals({ env });
    const replacement = field === 'session'
      ? { ...req, session: 'other-session' }
      : { ...req, command: 'pwd', request: 'run_command [BypassSandbox]: pwd' };
    enqueueApprovalRequest(replacement, { env });
    const displayedRowMap = displayedApprovalRows({ pendingApprovals: listPendingApprovals({ env }) }, { columns: 140, rows: 24 });
    assert.equal(resolveApprovalRequest({ env: { ...env, ...signer }, displayedRowMap, decision: 'allow' }).ok, true);
    assert.equal((await hook).decision, 'deny');
    const denial = readAuditEntries(dir).at(-1);
    assert.equal(denial.answer, 'deny');
    assert.equal(denial.session, req.session);
    assert.equal(denial.request, req.request);
  });
}

for (const problem of ['invalid UTF-8', 'missing id', 'wrong session', 'missing digest']) {
  test(`an allow answer with ${problem} is denied`, async (t) => {
    const dir = freshDir();
    t.after(() => safeRm(dir));
    const env = hookEnv(dir);
    const hook = runApprovalHook({ stdinText: JSON.stringify(makePayload()), env });
    const [req] = listPendingApprovals({ env });
    const answer = allowAnswer(req);
    if (problem === 'missing id') delete answer.id;
    if (problem === 'wrong session') answer.session = 'other-session';
    if (problem === 'missing digest') delete answer.requestDigest;
    if (problem === 'invalid UTF-8') answer.reason = '\xff';
    writeFileSync(join(dir, 'answers', `${req.id}.json`), JSON.stringify(answer), 'latin1');
    assert.equal((await hook).decision, 'deny');
    assert.equal(readAuditEntries(dir)[0]?.answer, 'deny');
  });
}

for (const signal of ['SIGINT', 'SIGTERM']) {
  test(`${signal} denies and exits promptly with no pending request`, async (t) => {
    const dir = freshDir();
    t.after(() => safeRm(dir));
    // Windows kill() forcibly terminates the process. Deliver the Node event there.
    const env = hookEnv(dir, process.platform === 'win32' ? `
      process.on('newListener', name => {
        if (name === '${signal}') setImmediate(() => process.emit(name, name));
      });
    ` : '');
    env.AESOP_AGY_APPROVAL_TIMEOUT_MS = '6000';
    const hook = spawnHook(JSON.stringify(makePayload()), env);
    try {
      if (process.platform !== 'win32') {
        assert.ok(await waitUntil(() => listPendingApprovals({ env }).length === 1));
        hook.proc.kill(signal);
      }
      assert.ok(await waitUntil(() => hook.proc.exitCode !== null, 2500), 'hook still running after cancellation');
      const result = await hook;
      assert.equal(result.code, 0, result.stderr);
      assert.equal(result.json?.decision, 'deny');
      assert.match(result.json.reason, /cancel|interrupt|signal/i);
      assert.deepEqual(readdirSync(join(dir, 'pending')), []);
      assert.equal(readAuditEntries(dir)[0]?.answer, 'deny');
    } finally {
      if (hook.proc.exitCode === null) hook.proc.kill('SIGKILL');
      await hook;
    }
  });
}

test('timeout_and_malformed_input_default_to_deny_with_exit_0_and_audit_log', async () => {
  const dir = freshDir();
  try {
    const env = { ...verifier, AESOP_AGY_APPROVAL_DIR: dir, AESOP_AGY_APPROVAL_TIMEOUT_MS: '150', AESOP_AGY_APPROVAL_POLL_MS: '25' };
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
      const env2 = { ...verifier, AESOP_AGY_APPROVAL_DIR: dir2, AESOP_AGY_APPROVAL_TIMEOUT_MS: '2000', AESOP_AGY_APPROVAL_POLL_MS: '20' };
      const hookRun = runApprovalHook({
        stdinText: JSON.stringify(makePayload({ conversationId: 'sess-badans', cwd: '/bad' })),
        env: env2,
      });
      assert.equal(await waitUntil(() => listPendingApprovals({ env: env2 }).length === 1), true);
      const [req] = listPendingApprovals({ env: env2 });
      mkdirSync(join(dir2, 'answers'), { recursive: true });
      writeFileSync(join(dir2, 'answers', `${req.id}.json`), JSON.stringify({ id: req.id, session: req.session, requestDigest: approvalRequestDigest(req), decision: 'bogus' }), 'utf8');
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
    const env = { ...verifier, AESOP_AGY_APPROVAL_DIR: dir, AESOP_AGY_APPROVAL_TIMEOUT_MS: '60', AESOP_AGY_APPROVAL_POLL_MS: '15' };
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
    writeFileSync(join(dir, 'answers', `${req.id}.json`), JSON.stringify({ id: req.id, session: req.session, requestDigest: approvalRequestDigest(req), decision: 'allow', reason: 'too late' }), 'utf8');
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
    const env = { ...verifier, AESOP_AGY_APPROVAL_DIR: dir, AESOP_AGY_APPROVAL_TIMEOUT_MS: '100', AESOP_AGY_APPROVAL_POLL_MS: '15' };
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
    const res = await spawnHook('{not json', hookEnv(dir), linkedScript);
    assert.equal(readAuditEntries(dir).length, 1);
    assert.equal(res.code, 0);
    assert.equal(res.json?.decision, 'deny');
  } finally {
    safeRm(dir);
  }
});

test('a slow Windows ancestor lookup leaves time to queue before the approval deadline', async (t) => {
  const dir = freshDir();
  t.after(() => safeRm(dir));
  const env = hookEnv(dir, `
    import cp from 'node:child_process';
    import { syncBuiltinESMExports } from 'node:module';
    const platform = process.platform;
    const start = Date.now();
    let elapsed = 0;
    Date.now = () => start + elapsed;
    Object.defineProperty(process, 'platform', { value: 'win32' });
    cp.execFileSync = (cmd, args, { timeout }) => {
      // Simulate using the entire lookup budget, then use native queue paths.
      Object.defineProperty(process, 'platform', { value: platform });
      elapsed += timeout;
      throw Object.assign(new Error('lookup timed out'), { code: 'ETIMEDOUT' });
    };
    syncBuiltinESMExports();
  `);
  env.AESOP_AGY_PARENT_CMDLINE = '';
  env.AESOP_AGY_APPROVAL_TIMEOUT_MS = '2000';
  const hook = spawnHook(JSON.stringify(makePayload()), env);
  await waitUntil(() => hook.proc.exitCode !== null || listPendingApprovals({ env }).length === 1);
  const [pending] = listPendingApprovals({ env });
  const result = await hook;
  assert.equal(result.code, 0, result.stderr);
  assert.ok(pending, 'lookup consumed the entire approval deadline');
  assert.equal(pending.expiresAtMs - pending.createdAtMs, 2000);
  assert.equal(result.json?.decision, 'deny');
  assert.match(result.json.reason, /timed out/i);
  assert.deepEqual(listPendingApprovals({ env }), []);
});

test('Darwin ps calls share one deadline and stop before consuming the approval budget', async (t) => {
  const dir = freshDir();
  t.after(() => safeRm(dir));
  const env = hookEnv(dir, `
    import cp from 'node:child_process';
    import { syncBuiltinESMExports } from 'node:module';
    process.argv.push('--runner-timeout-sec=2');
    Object.defineProperty(process, 'platform', { value: 'darwin' });
    Object.defineProperty(process, 'ppid', { value: 555 });
    let clock = Date.now();
    Date.now = () => clock;
    cp.execFileSync = (cmd, args, { timeout }) => {
      process.stderr.write(cmd + ':' + timeout + '\\n');
      clock += Math.min(300, timeout);
      return (Number(args.at(-1)) - 1) + ' sh';
    };
    syncBuiltinESMExports();
  `);
  env.AESOP_AGY_PARENT_CMDLINE = '';
  env.AESOP_AGY_APPROVAL_TIMEOUT_MS = '1000';
  const result = await spawnHook(JSON.stringify(makePayload()), env);
  assert.equal(result.code, 0, result.stderr);
  assert.deepEqual(result.stderr.match(/ps:\d+/g), ['ps:500', 'ps:200']);
  assert.equal(result.json?.decision, 'deny');
  assert.equal(readAuditEntries(dir)[0]?.source, 'timeout');
});

test('Linux direct parent ppid === 1 inspects PID 1 and detects headless agy', () => {
  const reads = [];
  const proc = {
    '/proc/1/cmdline': 'agy\0-p\0hello\0',
    '/proc/1/stat': '1 (agy) S 0 1 1 0 -1 4194560 0 0 0 0',
  };
  const lines = defaultDetectParentCommandLine(2000, {
    platform: 'linux',
    ppid: 1,
    readFile: (path) => {
      reads.push(path);
      if (!(path in proc)) throw Object.assign(new Error(`ENOENT: ${path}`), { code: 'ENOENT' });
      return proc[path];
    },
  });
  assert.deepEqual(lines, ['"agy" "-p" "hello"']);
  assert.equal(isHeadlessAgyCommandLine(lines), true);
  assert.deepEqual(reads, ['/proc/1/cmdline', '/proc/1/stat']);
});

test('Linux shell wrapper under PID 1 traverses to PID 1, stops cleanly, and detects headless agy', () => {
  const reads = [];
  const proc = {
    '/proc/42/cmdline': '/bin/sh\0-c\0hook\0',
    '/proc/42/stat': '42 (sh) S 1 1 1 0 -1 4194560 0 0 0 0',
    '/proc/1/cmdline': 'agy\0-p\0run\0',
    '/proc/1/stat': '1 (agy) S 0 1 1 0 -1 4194560 0 0 0 0',
  };
  const lines = defaultDetectParentCommandLine(2000, {
    platform: 'linux',
    ppid: 42,
    readFile: (path) => {
      reads.push(path);
      if (!(path in proc)) throw Object.assign(new Error(`ENOENT: ${path}`), { code: 'ENOENT' });
      return proc[path];
    },
  });
  assert.deepEqual(lines, ['"/bin/sh" "-c" "hook"', '"agy" "-p" "run"']);
  assert.equal(isHeadlessAgyCommandLine(lines), true);
  assert.deepEqual(reads, [
    '/proc/42/cmdline',
    '/proc/42/stat',
    '/proc/1/cmdline',
    '/proc/1/stat',
  ]);
});

test('Linux non-headless PID 1 inspects PID 1 once, stops cleanly, and returns false', () => {
  const reads = [];
  const proc = {
    '/proc/1/cmdline': '/sbin/init\0',
    '/proc/1/stat': '1 (init) S 0 1 1 0 -1 4194560 0 0 0 0',
  };
  const lines = defaultDetectParentCommandLine(2000, {
    platform: 'linux',
    ppid: 1,
    readFile: (path) => {
      reads.push(path);
      if (!(path in proc)) throw Object.assign(new Error(`ENOENT: ${path}`), { code: 'ENOENT' });
      return proc[path];
    },
  });
  assert.deepEqual(lines, ['"/sbin/init"']);
  assert.equal(isHeadlessAgyCommandLine(lines), false);
  assert.deepEqual(reads, ['/proc/1/cmdline', '/proc/1/stat']);
});

test('Darwin ps path reaching PID 1 inspects PID 1, stops cleanly, and detects headless agy', () => {
  const queriedPids = [];
  const psTable = {
    '42': '1 /bin/sh -c hook\n',
    '1': '0 agy -p hello\n',
  };
  const lines = defaultDetectParentCommandLine(2000, {
    platform: 'darwin',
    ppid: 42,
    execFile: (cmd, args) => {
      assert.equal(cmd, 'ps');
      const pid = args.at(-1);
      queriedPids.push(pid);
      if (!(pid in psTable)) throw new Error(`unexpected pid ${pid}`);
      return psTable[pid];
    },
  });
  assert.deepEqual(lines, ['/bin/sh -c hook', 'agy -p hello']);
  assert.equal(isHeadlessAgyCommandLine(lines), true);
  assert.deepEqual(queriedPids, ['42', '1']);
});

test('runApprovalHook denies instead of rejecting when approvalDir(env) throws', async (t) => {
  const dir = freshDir();
  t.after(() => safeRm(dir));
  const stdinText = JSON.stringify(makePayload({ conversationId: 'sess-bad-dir', cwd: '/work/bad-dir' }));

  // Cross-platform case: approvalDir(env) throws when env.HOME is non-string (path.join TypeError).
  const crossPlatformEnv = {
    ...verifier,
    HOME: 123,
    AESOP_AGY_APPROVAL_LOG: join(dir, 'audit.jsonl'),
    AESOP_AGY_APPROVAL_TIMEOUT_MS: '500',
    AESOP_AGY_PARENT_CMDLINE: 'agy',
  };
  const crossRes = await runApprovalHook({ stdinText, env: crossPlatformEnv, settings: {}, parentCommandLine: 'agy' });
  assert.equal(crossRes.decision, 'deny');
  assert.match(crossRes.reason, /default deny/i);
  const auditEntries = readAuditEntries(dir);
  assert.equal(auditEntries.length, 1);
  assert.equal(auditEntries[0].answer, 'deny');
  assert.equal(auditEntries[0].source, 'error');
  assert.equal(auditEntries[0].session, 'sess-bad-dir');

  // Also verify bestEffortAudit does not re-throw when AESOP_AGY_APPROVAL_LOG is unset and approvalDir(env) throws.
  const noLogEnv = {
    ...verifier,
    HOME: 123,
    AESOP_AGY_APPROVAL_TIMEOUT_MS: '500',
    AESOP_AGY_PARENT_CMDLINE: 'agy',
  };
  const noLogRes = await runApprovalHook({ stdinText, env: noLogEnv, settings: {}, parentCommandLine: 'agy' });
  assert.equal(noLogRes.decision, 'deny');
  assert.match(noLogRes.reason, /default deny/i);

  // Windows drive-relative AESOP_AGY_APPROVAL_DIR throws in approvalDir(env).
  if (process.platform === 'win32') {
    const driveRelEnv = {
      ...verifier,
      AESOP_AGY_APPROVAL_DIR: 'D:approvals',
      AESOP_AGY_APPROVAL_TIMEOUT_MS: '500',
      AESOP_AGY_PARENT_CMDLINE: 'agy',
    };
    const winRes = await runApprovalHook({ stdinText, env: driveRelEnv, settings: {}, parentCommandLine: 'agy' });
    assert.equal(winRes.decision, 'deny');
    assert.match(winRes.reason, /Drive-relative Windows path/i);
    assert.match(winRes.reason, /default deny/i);
  }
});
