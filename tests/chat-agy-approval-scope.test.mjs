// Interactive-only scope narrowing, path resolution, and P2 field/quoting regression tests.
// Run: node --import ./tests/helpers/isolated-env.mjs --test --test-force-exit tests/chat-agy-approval-scope.test.mjs

import { test } from 'node:test';
import { strict as assert } from 'node:assert';
import { execSync } from 'node:child_process';
import { existsSync, mkdirSync, symlinkSync, writeFileSync } from 'node:fs';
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
import { tokenizeCommandLine } from '../chat/agy_approval_scope.mjs';
import {
  freshDir, signer, verifier,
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
    const env = { ...signer, AESOP_AGY_APPROVAL_DIR: join(dir, 'queue'), AESOP_AGY_APPROVAL_LOG: fakeLog };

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

function hookCommand(platform, hookScriptPath) {
  const config = recommendedHooksConfig({ platform, hookScriptPath });
  return config['aesop-tui-approvals'].PreToolUse[0].hooks[0].command;
}

test('hook commands keep shell metacharacters quoted after a backslash and quote', () => {
  assert.equal(hookCommand('win32', 'C:\\tools\\"& busy\\"hook.mjs'), 'node "C:/tools/""& busy/""hook.mjs"');
  assert.equal(hookCommand('linux', "/tmp/\\'& busy/hook.mjs"), "node '/tmp/\\'\\''& busy/hook.mjs'");
});

test('the host shell passes the quoted hook path to node as one argument', () => {
  const windows = process.platform === 'win32';
  const path = windows ? 'C:\\tools\\"& echo check' : "/tmp/\\'& echo check";
  // Inspect argv instead of loading a script. Only use the fixed fixtures above.
  const probe = hookCommand(process.platform, path)
    .replace(/^node /, 'node -p "JSON.stringify(process.argv.slice(1))" -- ');
  const output = execSync(probe, { encoding: 'utf8' });
  assert.equal(output.trim(), JSON.stringify([windows ? 'C:/tools/"& echo check' : path]));
});

test('hook commands handle a trailing backslash without losing the closing quote', () => {
  assert.equal(hookCommand('win32', 'C:\\my tools\\'), 'node "C:/my tools/"');
  assert.equal(hookCommand('linux', '/tmp/my tools\\'), "node '/tmp/my tools\\'");
});

test('hook commands preserve paths with spaces and no backslashes', () => {
  assert.equal(hookCommand('win32', 'C:/my tools/hook.mjs'), 'node "C:/my tools/hook.mjs"');
  assert.equal(hookCommand('linux', "/tmp/user's tools/hook.mjs"), "node '/tmp/user'\\''s tools/hook.mjs'");
});

function scopeFor(input, settings = {}) {
  return classifyApprovalScope(makePayload(input), { env: {}, settings, parentCommandLine: 'agy' });
}

function linkedWorkspace(t) {
  const dir = freshDir();
  t.after(() => safeRm(dir));
  const cwd = join(dir, 'workspace');
  const outside = join(dir, 'workspace-sibling');
  const alias = join(dir, 'alias');
  mkdirSync(cwd);
  mkdirSync(outside);
  writeFileSync(join(outside, 'existing.txt'), 'outside');
  const kind = process.platform === 'win32' ? 'junction' : 'dir';
  symlinkSync(outside, join(cwd, 'external'), kind);
  symlinkSync(cwd, alias, kind);
  return { cwd, alias, outside, kind };
}

test('workspace links to outside files require approval for existing and new targets', (t) => {
  const { cwd } = linkedWorkspace(t);
  for (const Path of [join(cwd, 'external', 'existing.txt'), 'external/new/file.txt', 'external/../file.txt']) {
    assert.equal(scopeFor({ toolName: 'write_file', cwd, args: { Path } }).queue, true, Path);
  }
});

test('junction traversal with dot, duplicate slash, or nested parent segments requires approval', (t) => {
  const { cwd, outside } = linkedWorkspace(t);
  mkdirSync(join(outside, 'sub'));
  mkdirSync(join(cwd, 'sub'));
  writeFileSync(join(cwd, 'file.txt'), 'inside');

  for (const Path of ['external/./../file.txt', 'external//../file.txt', 'external/sub/../../file.txt']) {
    assert.deepEqual(
      scopeFor({ toolName: 'write_file', cwd, args: { Path } }),
      { queue: true, reason: process.platform === 'win32' ? 'unresolved-target-path' : 'outside-workspace-edit' },
      Path,
    );
  }

  assert.deepEqual(
    scopeFor({ toolName: 'write_file', cwd, args: { Path: 'sub/./../file.txt' } }),
    { queue: false, reason: 'in-workspace-edit' },
  );
});

test('dangling links cannot pass as new workspace files even with non-workspace access', (t) => {
  const { cwd, outside, kind } = linkedWorkspace(t);
  symlinkSync(join(outside, 'missing'), join(cwd, 'dangling'), kind);
  for (const settings of [{}, { allowNonWorkspaceAccess: true }]) {
    for (const Path of ['dangling', 'dangling/file', 'dangling//file']) {
      assert.equal(scopeFor({ toolName: 'edit_file', cwd, args: { Path } }, settings).queue, true, Path);
    }
  }
});

test('canonical workspace and trusted roots allow edits via aliases and real paths', (t) => {
  const { cwd, alias, outside } = linkedWorkspace(t);
  for (const [root, Path] of [[alias, join(cwd, 'new/file')], [cwd, join(alias, 'file')]]) {
    const input = { toolName: 'edit_file', cwd: root, args: { Path } };
    assert.equal(scopeFor(input).queue, false, Path);
    assert.equal(scopeFor({ ...input, cwd: outside }, { trustedWorkspaces: [root] }).queue, false, Path);
  }
});

test('a literal POSIX backslash cannot turn a sibling into a workspace child', () => {
  const cwd = '/work/project';
  for (const Path of ['/work/project\\outside.txt', '../project\\outside.txt', '/work/Project/file']) {
    assert.equal(scopeFor({ toolName: 'write_file', cwd, args: { Path } }).queue, true, Path);
  }
});

test('a second command after an ampersand needs approval even with an allowed prefix', () => {
  const settings = { permissions: { allow: ['command(echo:*)'] } };
  const args = { CommandLine: 'echo ready & whoami', BypassSandbox: true };
  assert.equal(scopeFor({ args }, settings).queue, true);
});

test('explicit approval takes precedence over command and workspace allowances', () => {
  const settings = { permissions: { allow: ['command(git status)'] }, allowNonWorkspaceAccess: true };
  for (const input of [
    { toolName: 'edit_file', args: { TargetFile: 'src/index.js', requiresApproval: true } },
    { toolName: 'run_command', args: { CommandLine: 'git status', BypassSandbox: true, requiresApproval: true } },
  ]) {
    for (const cfg of [{}, settings]) {
      assert.equal(scopeFor(input, cfg).queue, true, input.toolName);
    }
  }
});

test('npm test wildcard permissions exclude a single ampersand chain', () => {
  const settings = { permissions: { allow: ['command(npm test:*)'] } };
  const args = { CommandLine: 'npm test & calc.exe', BypassSandbox: true };
  assert.equal(scopeFor({ args }, settings).queue, true);
});

test('drive-relative targets cannot inherit the workspace drive', () => {
  for (const Path of ['D:secret.txt', 'd:..\\outside.txt', 'C:file.txt', 'D:']) {
    assert.equal(scopeFor({ toolName: 'write_file', args: { Path } }).queue, true, Path);
  }
});

test('wildcard rules also reject adjacent ampersands in command aliases', () => {
  const settings = { permissions: { allow: ['command(echo:*)'] } };
  const args = { cmd: 'echo ready&whoami', SafeToAutoRun: false };
  assert.equal(scopeFor({ toolName: 'shell', args }, settings).queue, true);
});

test('wildcard rules reject PowerShell parenthesized subexpressions while preserving plain and exact allow rules', () => {
  const wildcardSettings = { permissions: { allow: ['command(echo:*)'] } };
  for (const CommandLine of ['echo (calc.exe)', 'echo @(calc.exe)']) {
    assert.deepEqual(
      scopeFor({ args: { CommandLine, BypassSandbox: true } }, wildcardSettings),
      { queue: true, reason: 'elevated-command' },
      CommandLine,
    );
  }
  assert.deepEqual(
    scopeFor({ args: { CommandLine: 'echo hello', BypassSandbox: true } }, wildcardSettings),
    { queue: false, reason: 'settings-allow' },
  );
  const exactSettings = { permissions: { allow: ['command(echo (ok))'] } };
  assert.deepEqual(
    scopeFor({ args: { CommandLine: 'echo (ok)', BypassSandbox: true } }, exactSettings),
    { queue: false, reason: 'settings-allow' },
  );
});

test('a drive-relative parent traversal is never resolved under cwd', () => {
  const args = { TargetFile: 'C:../outside.txt' };
  assert.equal(scopeFor({ toolName: 'edit_file', args }).queue, true);
});

test('command tools honor requiresApproval without sandbox flags', () => {
  for (const toolName of ['run_command', 'run_shell_command', 'shell', 'bash']) {
    const args = { command: 'echo ready', requiresApproval: true };
    assert.equal(scopeFor({ toolName, args }).queue, true, toolName);
  }
});

test('unresolved paths need approval even with non-workspace access enabled', () => {
  const settings = { allowNonWorkspaceAccess: true };
  for (const [cwd, Path] of [
    ['C:/work', 'D:file'], ['C:/work', '\\rooted'], ['C:/work', ''],
    ['', 'relative.txt'], ['D:work', 'relative.txt'], ['/work', '..\\outside'],
  ]) {
    assert.equal(scopeFor({ toolName: 'edit_file', cwd, args: { Path } }, settings).queue, true, Path);
  }
});

test('missing and malformed commands cannot pass through or match a rule by coercion', () => {
  const settings = { permissions: { allow: ['command(echo:*)'] } };
  for (const args of [{}, { cmd: ' ' }, { command: ['echo ready'], BypassSandbox: true }]) {
    assert.equal(scopeFor({ args }, settings).queue, true);
  }
});

test('ordinary POSIX and Windows workspace edits still pass through', () => {
  for (const [cwd, Path] of [
    ['/work/project', 'sub/file'], ['C:\\work\\project', 'sub\\file'],
    ['C:/work/project', 'c:\\work\\project\\file'],
  ]) {
    assert.equal(scopeFor({ toolName: 'edit_file', cwd, args: { Path } }).queue, false, Path);
  }
});

test('multiline interactive prompt text is not another process', () => {
  assert.equal(isHeadlessAgyCommandLine('agy --prompt-interactive "print help for\nagy -p example"'), false);
});

test('nearest agy invocation determines whether to prompt', () => {
  assert.equal(isHeadlessAgyCommandLine(['sh', 'agy -p inner', 'agy']), true);
  assert.equal(isHeadlessAgyCommandLine(['sh', 'agy', 'agy -p outer']), false);
});

test('Windows command lines treat apostrophes as literal characters while POSIX preserves single quotes', () => {
  assert.deepEqual(
    tokenizeCommandLine("agy.exe --project C:\\O'Brien\\repo --print hello", { platform: 'win32' }),
    ['agy.exe', '--project', "C:\\O'Brien\\repo", '--print', 'hello'],
  );
  assert.equal(isHeadlessAgyCommandLine("agy.exe --project C:\\O'Brien\\repo --print hello"), true);
  assert.equal(isHeadlessAgyCommandLine("agy --project C:\\O'Brien\\repo --print hello", { platform: 'win32' }), true);
  assert.equal(isHeadlessAgyCommandLine("agy --prompt-interactive 'mention -p here'", { platform: 'linux' }), false);
});

test('short runner preserves detected headless pass-through', async (t) => {
  const dir = freshDir();
  t.after(() => safeRm(dir));
  const result = await runApprovalHook({
    stdinText: JSON.stringify(makePayload()), settings: {}, runnerTimeoutSec: 30,
    env: { AESOP_AGY_APPROVAL_DIR: dir }, detectParentCommandLine: () => ['sh', 'agy -p task'],
  });
  assert.deepEqual(result, {});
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
    const baseEnv = { ...verifier, AESOP_AGY_APPROVAL_DIR: dir, AESOP_AGY_APPROVAL_TIMEOUT_MS: '500', AESOP_AGY_APPROVAL_POLL_MS: '20' };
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
    const env = { ...verifier, AESOP_AGY_APPROVAL_DIR: dir, AESOP_AGY_APPROVAL_TIMEOUT_MS: '80', AESOP_AGY_APPROVAL_POLL_MS: '20' };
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
