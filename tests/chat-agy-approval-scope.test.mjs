// Interactive-only scope narrowing, path resolution, and P2 field/quoting regression tests.
// Run: node --import ./tests/helpers/isolated-env.mjs --test --test-force-exit tests/chat-agy-approval-scope.test.mjs

import { test } from 'node:test';
import { strict as assert } from 'node:assert';
import { existsSync, writeFileSync } from 'node:fs';
import { isAbsolute, join, resolve } from 'node:path';

import {
  approvalDir,
  approvalLogPath,
  classifyApprovalScope,
  enqueueApprovalRequest,
  isHeadlessAgyCommandLine,
  listPendingApprovals,
  normalizeHookPayload,
  recommendedHooksConfig,
  resolveApprovalRequest,
} from '../chat/agy_approvals.mjs';
import { runApprovalHook } from '../chat/agy_approval_hook.mjs';
import {
  freshDir,
  makePayload,
  readAuditEntries,
  safeRm,
} from './helpers/agy-approvals-helper.mjs';

test('relative_approval_dir_and_log_resolve_under_shared_user_base', () => {
  const dir = freshDir();
  try {
    const fakeHome = join(dir, 'fakehome');
    const relQueue = approvalDir({ HOME: fakeHome, AESOP_AGY_APPROVAL_DIR: 'rel-queue' });
    assert.equal(isAbsolute(relQueue), true);
    assert.equal(relQueue, resolve(fakeHome, '.aesop', 'state', 'rel-queue'));
    const relLog = approvalLogPath({ HOME: fakeHome, AESOP_AGY_APPROVAL_DIR: 'rel-queue', AESOP_AGY_APPROVAL_LOG: 'custom.jsonl' });
    assert.equal(isAbsolute(relLog), true);
    assert.equal(relLog, resolve(relQueue, 'custom.jsonl'));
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
    assert.equal(rec.command, 'echo via-cmd');

    enqueueApprovalRequest(rec, { env });
    writeFileSync(join(env.AESOP_AGY_APPROVAL_DIR, 'pending', 'req-nosess.json'), JSON.stringify({
      version: 1,
      id: 'req-nosess',
      createdAtMs: nowMs - 500,
      expiresAtMs: nowMs + 60000,
      tool: 'run_command',
      request: 'run_command: echo missing session',
    }), 'utf8');

    const res = resolveApprovalRequest({ idOrIndex: 'sess-aaaa', decision: 'allow', env });
    assert.equal(res.ok, true);
    assert.equal(existsSync(fakeLog), true);

    const posixCfg = recommendedHooksConfig({ hookScriptPath: '/tmp/dir\\with/$HOME/agy_approval_hook.mjs', platform: 'linux' });
    assert.equal(posixCfg['aesop-tui-approvals'].PreToolUse[0].hooks[0].command, "node '/tmp/dir\\with/$HOME/agy_approval_hook.mjs'");

    const winCfg = recommendedHooksConfig({ hookScriptPath: 'C:\\tools\\hook.mjs', platform: 'win32' });
    assert.equal(winCfg['aesop-tui-approvals'].PreToolUse[0].hooks[0].command, 'node "C:/tools/hook.mjs"');
  } finally {
    safeRm(dir);
  }
});

test('scope_narrowing_headless_agy_print_passes_through_untouched', async () => {
  for (const cmdline of [
    'agy.exe -p "do work"',
    'agy --print "do work"',
    'agy --prompt "do work"',
    'agy --model gemini --print "x"',
    'agy --dangerously-skip-permissions',
    'agy --mode auto',
    'agy acp',
  ]) {
    assert.equal(isHeadlessAgyCommandLine(cmdline), true, `expected headless: ${cmdline}`);
  }
  assert.equal(isHeadlessAgyCommandLine('agy --prompt-interactive "mention -p here"'), false);
  assert.equal(isHeadlessAgyCommandLine('agy --model gemini-4'), false);

  const dir = freshDir();
  try {
    const baseEnv = { AESOP_AGY_APPROVAL_DIR: dir, AESOP_AGY_APPROVAL_TIMEOUT_MS: '500', AESOP_AGY_APPROVAL_POLL_MS: '20' };
    for (const c of [
      { env: baseEnv, extra: {}, parentCommandLine: 'agy.exe -p "run turn"' },
      { env: { ...baseEnv, AESOP_AGY_HEADLESS: '1' }, extra: {}, parentCommandLine: 'agy' },
      { env: baseEnv, extra: { printMode: true }, parentCommandLine: 'agy' },
      { env: baseEnv, extra: { headless: true }, parentCommandLine: 'agy' },
      { env: baseEnv, extra: { mode: 'auto' }, parentCommandLine: 'agy' },
    ]) {
      const res = await runApprovalHook({
        stdinText: JSON.stringify(makePayload({ conversationId: 'sess-hd', args: { CommandLine: 'git push', BypassSandbox: true }, extra: c.extra })),
        env: c.env,
        parentCommandLine: c.parentCommandLine,
        settings: {},
      });
      assert.deepEqual(res, {});
    }
    assert.deepEqual(listPendingApprovals({ env: baseEnv }), []);
    assert.deepEqual(readAuditEntries(dir), []);

    const interactiveRes = await runApprovalHook({
      stdinText: JSON.stringify(makePayload({ conversationId: 'sess-int', args: { CommandLine: 'git push', BypassSandbox: true } })),
      env: { ...baseEnv, AESOP_AGY_APPROVAL_TIMEOUT_MS: '80' },
      parentCommandLine: 'agy --prompt-interactive "check -p handling"',
      settings: {},
    });
    assert.equal(interactiveRes.decision, 'deny');
  } finally {
    safeRm(dir);
  }
});

test('scope_narrowing_interactive_non_prompting_calls_pass_through_and_elevated_queue', async () => {
  const dir = freshDir();
  try {
    const env = { AESOP_AGY_APPROVAL_DIR: dir, AESOP_AGY_APPROVAL_TIMEOUT_MS: '80', AESOP_AGY_APPROVAL_POLL_MS: '20' };
    const settings = {
      allowNonWorkspaceAccess: false,
      permissions: { allow: ['command(git status)', 'command(npm test:*)'] },
      trustedWorkspaces: ['C:/trusted/ws'],
    };

    for (const p of [
      makePayload({ args: { CommandLine: 'echo sandboxed' } }),
      makePayload({ args: { CommandLine: 'git status', BypassSandbox: true } }),
      makePayload({ args: { CommandLine: 'npm test -- --watch', BypassSandbox: true } }),
      makePayload({ toolName: 'write_file', cwd: 'C:/work/project-a', args: { Path: 'C:/work/project-a/sub/f.txt' } }),
      makePayload({ toolName: 'edit_file', cwd: 'C:/work/project-a', args: { TargetFile: 'C:/trusted/ws/file.js' } }),
      makePayload({ toolName: 'read_file', cwd: 'C:/work/project-a', args: { Path: 'C:/outside/secret.txt' } }),
    ]) {
      const res = await runApprovalHook({
        stdinText: JSON.stringify(p),
        env,
        parentCommandLine: 'agy',
        settings,
      });
      assert.deepEqual(res, {}, `expected passthrough: ${classifyApprovalScope(p, { env, settings }).reason}`);
    }

    for (const p of [
      makePayload({ args: { CommandLine: 'git push origin main', BypassSandbox: true } }),
      makePayload({ args: { CommandLine: 'npm test && rm -rf /tmp/x', BypassSandbox: true } }),
      makePayload({ toolName: 'write_file', cwd: 'C:/work/project-a', args: { Path: 'C:/work/project-a-other/escape.txt' } }),
    ]) {
      const res = await runApprovalHook({
        stdinText: JSON.stringify(p),
        env,
        parentCommandLine: 'agy',
        settings,
      });
      assert.equal(res.decision, 'deny');
    }
  } finally {
    safeRm(dir);
  }
});
