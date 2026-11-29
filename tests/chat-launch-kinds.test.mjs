import { test } from 'node:test';
import assert from 'node:assert/strict';
import { existsSync, mkdirSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { KINDS, LaunchError, launch, launchSpec } from '../chat/launch_kinds.mjs';

// Launch lane for the aesop chat TUI: builds a spawn spec per worker kind from the roster and
// launches it detached through an injected spawn. Every test here uses a fake spawn or stops before
// spawning; no real worker is ever started. Fixtures live under a fresh mkdtemp root.
// Run: node --import ./tests/helpers/isolated-env.mjs --test --test-force-exit tests/chat-launch-kinds.test.mjs

const LABELS = [
  'codex app headless',
  'agy headless',
  'agy',
  'codex',
  'codex cli',
  'codex cli (launched through agent)',
  'haiku',
];
const BRIEF_BODY = 'SECRET-BRIEF-BODY-DO-NOT-INLINE';

const root = mkdtempSync(join(tmpdir(), 'aesop-launch-kinds-'));
process.on('exit', () => { try { rmSync(root, { recursive: true, force: true }); } catch { /* best effort */ } });

/** Roster fixture with one table row per label, shaped like ~/.claude/docs/worker-roster.md. */
function writeRoster(name, labels) {
  const file = join(root, name);
  writeFileSync(file, ['# Worker roster', '', '| kind | invoke | when |', '|---|---|---|',
    ...labels.map((l) => `| ${l} | invoke | when |`)].join('\n') + '\n');
  return file;
}
const rosterFile = writeRoster('worker-roster.md', LABELS);

const briefDir = join(root, 'briefs');
mkdirSync(briefDir, { recursive: true });
const brief = join(briefDir, 'brief.md');
writeFileSync(brief, `# brief\n${BRIEF_BODY}\n`);

const settings = join(root, 'agy-settings.json');
writeFileSync(settings, '{"allow":["bash","cd"]}\n');

/** A sibling linked worktree: .git is a FILE, as git writes for linked worktrees. */
function makeWorktree(dir) {
  mkdirSync(dir, { recursive: true });
  writeFileSync(join(dir, '.git'), 'gitdir: C:/Users/Mattt/Desktop/aesop/.git/worktrees/x\n');
  return dir;
}
const worktree = makeWorktree(join(root, 'aesop-wt-chat-launch-kinds'));

/** A primary checkout: .git is a DIRECTORY. */
const primary = join(root, 'aesop');
mkdirSync(join(primary, '.git'), { recursive: true });

const env = { WORKER_ROSTER_FILE: rosterFile, AESOP_STATE_ROOT: join(root, 'state') };
const base = { brief, worktree, title: 'chat-launch', timeout: '30m', settings };

/** Asserts fn throws a LaunchError with the given code and a non-empty message. */
function assertRefused(fn, code) {
  let caught;
  try { fn(); } catch (err) { caught = err; }
  assert.ok(caught, `expected refusal ${code}, nothing was thrown`);
  assert.ok(caught instanceof LaunchError, `expected LaunchError, got ${caught?.name}: ${caught?.message}`);
  assert.equal(caught.code, code);
  assert.ok(caught.message.length > 0);
}

/** The single argv element that carries the pointer line (the brief path is inside it). */
const promptOf = (spec, briefPath = brief) => spec.args.find((a) => a.includes(briefPath));

/** A fake spawn: records each call, returns a child with a pid and records listeners. */
function fakeSpawn({ pid = 4242, throws = null } = {}) {
  const calls = [];
  const listeners = [];
  const child = {
    pid,
    unrefCalled: false,
    unref() { this.unrefCalled = true; },
    on(event) { listeners.push(event); },
  };
  const spawn = (command, args, opts) => {
    calls.push({ command, args, opts });
    if (throws) throw throws;
    return child;
  };
  return { spawn, calls, child, listeners };
}

test('codex cli builds the roster invoke as an argv array with the worktree as -C', () => {
  const spec = launchSpec('codex-cli', base, env);
  assert.equal(Object.getPrototypeOf(spec), Object.prototype);
  assert.equal(spec.kind, 'codex-cli');
  assert.equal(spec.command, 'codex');
  assert.equal(spec.args.length, 6);
  assert.deepEqual(spec.args.slice(0, 5), ['exec', '-s', 'workspace-write', '-C', worktree]);
  assert.equal(spec.cwd, worktree);
  assert.equal(spec.visible, false);
  assert.ok(spec.logFile.startsWith(join(root, 'state', 'launch-logs')));
});

test('codex interactive builds codex --yolo with the pointer prompt and is visible', () => {
  const spec = launchSpec('codex-interactive', base, env);
  assert.equal(spec.command, 'codex');
  assert.equal(spec.args.length, 2);
  assert.equal(spec.args[0], '--yolo');
  assert.equal(spec.args[1], promptOf(spec));
  assert.equal(spec.visible, true);
  assert.equal(spec.cwd, worktree);
});

test('agy interactive defaults to gemini-4-carbon-high and honours a model override', () => {
  const spec = launchSpec('agy-interactive', base, env);
  assert.equal(spec.command, 'agy');
  assert.deepEqual(spec.args, ['-i', promptOf(spec), '--model', 'gemini-4-carbon-high']);
  assert.equal(spec.visible, true);
  const other = launchSpec('agy-interactive', { ...base, model: 'gemini-other' }, env);
  assert.deepEqual(other.args.slice(2), ['--model', 'gemini-other']);
});

test('agy headless builds -p with json output, print-timeout and the settings allow-list', () => {
  const spec = launchSpec('agy-headless', base, env);
  assert.equal(spec.command, 'agy');
  assert.deepEqual(spec.args, [
    '-p', promptOf(spec), '--output-format', 'json', '--print-timeout', '30m', '--settings', settings,
  ]);
  assert.equal(spec.visible, false);
  assert.equal(spec.cwd, worktree);
});

test('the brief is a pointer line: the brief body is never inlined into any argument', () => {
  for (const kind of ['codex-cli', 'codex-interactive', 'agy-interactive', 'agy-headless']) {
    const spec = launchSpec(kind, base, env);
    const prompt = promptOf(spec);
    assert.ok(prompt, `${kind}: no argv element carries the brief path`);
    assert.ok(!prompt.includes('\n') && !prompt.includes('\r'), `${kind}: pointer must be one line`);
    for (const arg of spec.args) assert.ok(!arg.includes(BRIEF_BODY), `${kind}: brief body inlined`);
  }
});

test('unsupported kinds return {unsupported, reason} and no command', () => {
  for (const kind of ['codex-app-headless', 'codex-cli-runner', 'haiku']) {
    const spec = launchSpec(kind, base, env);
    assert.equal(spec.unsupported, true, kind);
    assert.ok(typeof spec.reason === 'string' && spec.reason.length > 20, `${kind}: reason too thin`);
    assert.equal('command' in spec, false, `${kind}: must not invent a command`);
  }
});

test('KINDS lists exactly the seven roster kinds', () => {
  assert.deepEqual([...KINDS].sort(), [
    'agy-headless', 'agy-interactive', 'codex-app-headless', 'codex-cli', 'codex-cli-runner',
    'codex-interactive', 'haiku',
  ]);
});

test('an unknown kind is refused with UNKNOWN_KIND', () => {
  assertRefused(() => launchSpec('claude-code', base, env), 'UNKNOWN_KIND');
});

test('a missing or nonexistent or directory brief is refused with BRIEF_MISSING', () => {
  assertRefused(() => launchSpec('codex-cli', { ...base, brief: join(root, 'nope.md') }, env), 'BRIEF_MISSING');
  assertRefused(() => launchSpec('codex-cli', { ...base, brief: briefDir }, env), 'BRIEF_MISSING');
  assertRefused(() => launchSpec('codex-cli', { ...base, brief: undefined }, env), 'BAD_ARG');
});

test('a worktree that is the primary checkout is refused with WORKTREE_PRIMARY', () => {
  assertRefused(() => launchSpec('codex-cli', { ...base, worktree: primary }, env), 'WORKTREE_PRIMARY');
});

test('a directory that is not a linked worktree is refused, and a nonexistent one too', () => {
  const plain = join(root, 'aesop-wt-plain');
  mkdirSync(plain);
  assertRefused(() => launchSpec('codex-cli', { ...base, worktree: plain }, env), 'WORKTREE_NOT_WORKTREE');
  assertRefused(() => launchSpec('codex-cli', { ...base, worktree: join(root, 'aesop-wt-missing') }, env), 'WORKTREE_MISSING');
});

test('worktree names containing ilure or task-f are refused with WORKTREE_NAME', () => {
  const failure = makeWorktree(join(root, 'aesop-wt-Failure-retry'));
  const taskF = makeWorktree(join(root, 'aesop-wt-task-f-9'));
  assertRefused(() => launchSpec('codex-cli', { ...base, worktree: failure }, env), 'WORKTREE_NAME');
  assertRefused(() => launchSpec('codex-cli', { ...base, worktree: taskF }, env), 'WORKTREE_NAME');
});

test('agy headless without a settings allow-list file is refused with SETTINGS_MISSING', () => {
  assertRefused(() => launchSpec('agy-headless', { ...base, settings: undefined }, env), 'SETTINGS_MISSING');
  assertRefused(() => launchSpec('agy-headless', { ...base, settings: join(root, 'no.json') }, env), 'SETTINGS_MISSING');
});

test('an unreadable roster fails closed with ROSTER_UNREADABLE', () => {
  const broken = { WORKER_ROSTER_FILE: join(root, 'no-such-roster.md'), AESOP_STATE_ROOT: env.AESOP_STATE_ROOT };
  assertRefused(() => launchSpec('codex-cli', base, broken), 'ROSTER_UNREADABLE');
});

test('a kind with no exact roster row is refused with ROSTER_KIND_MISSING', () => {
  const noCodexCli = writeRoster('roster-no-codex-cli.md', LABELS.filter((l) => l !== 'codex cli'));
  // 'codex cli (launched through agent)' is a different row and must not satisfy 'codex cli'.
  assertRefused(() => launchSpec('codex-cli', base, { ...env, WORKER_ROSTER_FILE: noCodexCli }), 'ROSTER_KIND_MISSING');
});

test('hostile brief path, worktree and title come through as single literal arguments', () => {
  const hostileDir = join(root, 'hostile ; & $(echo PWNED) `x` \'q\'');
  mkdirSync(hostileDir, { recursive: true });
  const hostileBrief = join(hostileDir, 'brief ; & $(echo PWNED) `x`.md');
  writeFileSync(hostileBrief, 'body\n');
  const hostileWt = makeWorktree(join(hostileDir, 'wt ; & $(echo PWNED) `x` \'q\''));
  const title = 'chat "quoted" | pipe ; amp & $(boom) `tick`';
  const hostile = { brief: hostileBrief, worktree: hostileWt, title, settings, timeout: '5m' };

  const cli = launchSpec('codex-cli', hostile, env);
  assert.equal(cli.args.length, 6);
  assert.equal(cli.args[4], hostileWt);
  assert.ok(cli.args[5].includes(hostileBrief) && cli.args[5].includes(title));

  const agy = launchSpec('agy-headless', hostile, env);
  assert.equal(agy.args.length, 8);
  assert.ok(agy.args[1].includes(hostileBrief) && agy.args[1].includes(title));
  assert.equal(agy.args[7], settings);

  const fake = fakeSpawn();
  launch(cli, { spawn: fake.spawn });
  assert.deepEqual(fake.calls[0].args, cli.args);
  assert.equal(fake.calls[0].opts.shell, false);
});

test('launch starts the spec detached through the injected spawn and returns synchronously', () => {
  const spec = launchSpec('codex-cli', base, env);
  const fake = fakeSpawn({ pid: 4242 });
  const result = launch(spec, { spawn: fake.spawn });
  assert.notEqual(typeof result.then, 'function', 'launch must not return a promise');
  assert.equal(result.pid, 4242);
  assert.equal(result.logFile, spec.logFile);
  assert.equal(result.kind, 'codex-cli');
  assert.ok(!Number.isNaN(Date.parse(result.startedAt)));
  assert.equal(fake.calls.length, 1);
  const { command, args, opts } = fake.calls[0];
  assert.equal(command, 'codex');
  assert.deepEqual(args, spec.args);
  assert.equal(opts.shell, false);
  assert.equal(opts.detached, true);
  assert.equal(opts.cwd, worktree);
  assert.equal(typeof opts.stdio[1], 'number');
  assert.equal(opts.stdio[1], opts.stdio[2], 'stdout and stderr share the log file');
  assert.ok(existsSync(spec.logFile), 'log file is created before spawn');
  assert.equal(fake.child.unrefCalled, true);
});

test('launch never waits on the worker: no exit or close listener is attached', () => {
  const fake = fakeSpawn();
  launch(launchSpec('agy-headless', base, env), { spawn: fake.spawn });
  assert.ok(!fake.listeners.includes('exit') && !fake.listeners.includes('close'));
});

test('launch refuses an unsupported spec and never spawns', () => {
  const fake = fakeSpawn();
  assertRefused(() => launch(launchSpec('haiku', base, env), { spawn: fake.spawn }), 'UNSUPPORTED');
  assert.equal(fake.calls.length, 0);
});

test('launch reports SPAWN_FAILED when spawn throws or returns no pid', () => {
  const spec = launchSpec('codex-cli', base, env);
  assertRefused(() => launch(spec, { spawn: fakeSpawn({ throws: new Error('ENOENT') }).spawn }), 'SPAWN_FAILED');
  // null, not undefined: a destructuring default would turn undefined back into pid 4242.
  assertRefused(() => launch(spec, { spawn: fakeSpawn({ pid: null }).spawn }), 'SPAWN_FAILED');
});
