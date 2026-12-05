import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { EventEmitter } from 'node:events';
import { existsSync, mkdirSync, mkdtempSync, readFileSync, realpathSync, rmSync, symlinkSync, utimesSync, writeFileSync } from 'node:fs';
import { tmpdir, userInfo } from 'node:os';
import { dirname, join, win32 } from 'node:path';
import { fileURLToPath } from 'node:url';
import { spawn, spawnSync } from 'node:child_process';
import { PassThrough } from 'node:stream';
import {
  KIND_ROUTES,
  KINDS,
  LaunchError,
  ROSTER_LABELS,
  TUI_BOUND_LIFETIME,
  formatOrchestratorRequest,
  kindForRosterLabel,
  launch,
  launchCodexApp,
  launchSpec,
  TOMBSTONE_MAX_AGE_MS,
  probeProcess,
  pruneTombstones,
  readHandle,
  renderShellScript,
  resolveExecutable,
} from '../chat/launch_kinds.mjs';

// Launch lane for the aesop chat TUI. Nothing here starts a real worker: launch() and launchCodexApp()
// use fake children, the visible script is run by bash against a node stub that records its argv and
// cwd, and the launch_tui.py argument forms are parsed by a stand-in with the same options.
// Run: node --import ./tests/helpers/isolated-env.mjs --test --test-force-exit tests/chat-launch-kinds.test.mjs

const here = dirname(fileURLToPath(import.meta.url));
const SNAPSHOT = JSON.parse(readFileSync(join(here, 'fixtures', 'roster-kinds.json'), 'utf8'));
const BRIEF_BODY = 'SECRET-BRIEF-BODY-DO-NOT-INLINE';
const DASH_VALUES = ['-x', '--help', '-'];

// realpath.native canonicalises the temp dir: on Windows CI tmpdir() can return the 8.3 short form
// (RUNNER~1) while child processes report the long form, so every derived path must start canonical.
const root = mkdtempSync(join(realpathSync.native(tmpdir()), 'aesop-launch-kinds-'));
process.on('exit', () => { try { rmSync(root, { recursive: true, force: true }); } catch { /* best effort */ } });

/** Roster fixture with one table row per label, shaped like ~/.claude/docs/worker-roster.md. */
function writeRoster(name, labels) {
  const file = join(root, name);
  writeFileSync(file, ['# Worker roster', '', '| kind | invoke | when |', '|---|---|---|',
    ...labels.map((l) => `| ${l} | invoke | when |`)].join('\n') + '\n');
  return file;
}
const rosterFile = writeRoster('worker-roster.md', Object.values(ROSTER_LABELS));

const briefDir = join(root, 'briefs');
mkdirSync(briefDir, { recursive: true });
const brief = join(briefDir, 'brief.md');
writeFileSync(brief, `# brief\n${BRIEF_BODY}\n`);

const settings = join(root, 'agy-settings.json');
writeFileSync(settings, '{"allow":["bash","cd"]}\n');

const tuiLauncher = join(root, 'launch_tui.py');
writeFileSync(tuiLauncher, '# fixture stand-in for ~/scripts/launch_tui.py\n');

/** Stand-in for launch_tui.py's options (--script, --title, --pidfile): prints what argparse parsed. */
const argparseMimic = join(root, 'argparse_mimic.py');
writeFileSync(argparseMimic, [
  'import argparse, json',
  'p = argparse.ArgumentParser()',
  "p.add_argument('--script', required=True)",
  "p.add_argument('--title')",
  "p.add_argument('--pidfile')",
  'a = p.parse_args()',
  "print(json.dumps({'script': a.script, 'title': a.title}))",
  '',
].join('\n'));

/** Node stub used as the resolved worker: records its argv and cwd into STUB_RECORD. */
const stubEntry = join(root, 'stub-worker.mjs');
writeFileSync(stubEntry, [
  "import { writeFileSync } from 'node:fs';",
  'writeFileSync(process.env.STUB_RECORD, JSON.stringify({ argv: process.argv.slice(2), cwd: process.cwd() }));',
  '',
].join('\n'));

/** A sibling linked worktree on the real disk: .git is a FILE. */
function makeWorktree(dir) {
  mkdirSync(dir, { recursive: true });
  writeFileSync(join(dir, '.git'), 'gitdir: ' + join(root, 'primary', '.git', 'worktrees', 'x') + '\n');
  return dir;
}
const worktree = makeWorktree(join(root, 'aesop-wt-chat-launch-kinds'));

const env = {
  WORKER_ROSTER_FILE: rosterFile,
  AESOP_STATE_ROOT: join(root, 'state'),
  AESOP_LAUNCH_TUI: tuiLauncher,
};
const base = { brief, worktree, title: 'chat-launch', timeout: '30m', settings };

/** Fake resolver: every command resolves to a marker path with no prefix args. */
const fakeResolve = (name) => ({ command: `R:${name}`, prefixArgs: [] });
const deps = { resolve: fakeResolve };

/**
 * A fake filesystem for the worktree checks. entries: path -> 'dir' | 'file'. links: path -> real path.
 * Every method mirrors the real one: exists follows nothing, realpath follows links, lstat does not.
 */
function fakeFs({ entries = {}, links = {} }) {
  // Keys go through join() so they match the separators the module builds on this platform.
  const E = new Map(Object.entries(entries).map(([p, v]) => [join(p), v]));
  const L = new Map(Object.entries(links).map(([p, v]) => [join(p), join(v)]));
  const kindOf = (p) => E.get(join(p));
  return {
    exists: (p) => E.has(join(p)) || L.has(join(p)),
    realpath: (p) => (L.has(join(p)) ? L.get(join(p)) : join(p)),
    isDirectory: (p) => kindOf(p) === 'dir',
    lstat: (p) => ({ isDirectory: () => kindOf(p) === 'dir', isFile: () => kindOf(p) === 'file' }),
  };
}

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
const promptOf = (args, briefPath = brief) => args.find((a) => a.includes(briefPath));

/** A fake child: pid, unref and kill recorded; optional timed exit or spawn error. Timers are unref'd. */
function fakeChild({ pid = 4242, exitAfterMs = null, exitCode = 0, errorAfterMs = null, error = new Error('spawn ENOENT'), noPid = false } = {}) {
  const child = new EventEmitter();
  child.pid = noPid ? undefined : pid;
  child.unrefCalled = false;
  child.killed = false;
  child.unref = () => { child.unrefCalled = true; };
  child.kill = () => { child.killed = true; };
  if (exitAfterMs !== null) setTimeout(() => child.emit('exit', exitCode), exitAfterMs).unref();
  if (errorAfterMs !== null) setTimeout(() => child.emit('error', error), errorAfterMs).unref();
  return child;
}

/** A spawn that records each call and returns the child made by makeChild(). */
function recordingSpawn(makeChild = () => fakeChild()) {
  const calls = [];
  const spawn = (command, args, opts) => {
    calls.push({ command, args, opts });
    return makeChild({ command, args, opts });
  };
  return { spawn, calls };
}

/** Classifies a spec by the route it takes; 'UNHANDLED' means no route. */
function classify(spec) {
  if (spec.via === 'orchestrator' && spec.request) return 'orchestrator';
  if (spec.route === 'codex-app') return 'codex-app';
  if (spec.route === 'visible' && spec.visible === true) return 'visible';
  if (spec.route === 'process' && typeof spec.command === 'string') return 'process';
  return 'UNHANDLED';
}

test('codex cli: resolved command, then --cd= for the worktree, then a -- terminator before the prompt', () => {
  const spec = launchSpec('codex-cli', base, env, deps);
  assert.equal(Object.getPrototypeOf(spec), Object.prototype);
  assert.equal(spec.kind, 'codex-cli');
  assert.equal(spec.route, 'process');
  assert.equal(spec.command, 'R:codex');
  assert.deepEqual(spec.args.slice(0, 4), ['exec', '-s', 'workspace-write', `--cd=${worktree}`]);
  assert.equal(spec.args[4], '--');
  assert.equal(spec.args[5], promptOf(spec.args));
  assert.equal(spec.args.length, 6);
  assert.equal(spec.cwd, worktree);
  assert.equal(spec.visible, false);
  assert.ok(spec.logFile.startsWith(join(root, 'state', 'launch-logs')));
});

test('a resolved JavaScript shim puts its entry before the roster arguments, with no shell', () => {
  const shim = { codex: { command: process.execPath, prefixArgs: [stubEntry] } };
  const spec = launchSpec('codex-cli', base, env, { resolve: (n) => shim[n] });
  assert.equal(spec.command, process.execPath);
  assert.equal(spec.args[0], stubEntry);
  assert.deepEqual(spec.args.slice(1, 5), ['exec', '-s', 'workspace-write', `--cd=${worktree}`]);
});

test('codex interactive is visible: launch_tui.py gets --script= and --title= forms for a script in its own directory', () => {
  const spec = launchSpec('codex-interactive', base, env, deps);
  assert.equal(spec.route, 'visible');
  assert.equal(spec.visible, true);
  assert.equal(spec.command, 'R:python');
  assert.deepEqual(spec.args, [tuiLauncher, `--script=${spec.scriptPath}`, `--title=${base.title}`]);
  assert.equal(dirname(spec.scriptPath), spec.scriptDir);
  assert.ok(spec.scriptDir.startsWith(join(root, 'state', 'launch-logs')));
  assert.deepEqual(spec.script.program, ['R:codex']);
  assert.deepEqual(spec.script.args, ['--yolo', promptOf(spec.script.args)]);
  assert.equal(spec.script.cwd, worktree);
  assert.equal(spec.script.trapDir, spec.scriptDir);
});

test('the script directory name carries 128 bits of randomness (32 hex digits) and differs per launch', () => {
  const a = launchSpec('codex-interactive', base, env, deps);
  const b = launchSpec('codex-interactive', base, env, deps);
  assert.match(a.scriptDir, /[\\/]run-[0-9a-f]{32}$/);
  assert.notEqual(a.scriptDir, b.scriptDir);
});

test('agy interactive is visible; the prompt and model use the --name= form and the model defaults', () => {
  const spec = launchSpec('agy-interactive', base, env, deps);
  assert.equal(spec.route, 'visible');
  assert.deepEqual(spec.script.program, ['R:agy']);
  assert.deepEqual(spec.script.args, [promptOf(spec.script.args), '--model=gemini-4-carbon-high']);
  assert.ok(promptOf(spec.script.args).startsWith('--prompt-interactive='));
  const other = launchSpec('agy-interactive', { ...base, model: 'gemini-other' }, env, deps);
  assert.deepEqual(other.script.args.slice(1), ['--model=gemini-other']);
});

test('agy headless is a process spec: every option uses the --name=value form', () => {
  const spec = launchSpec('agy-headless', base, env, deps);
  assert.equal(spec.route, 'process');
  assert.equal(spec.command, 'R:agy');
  assert.deepEqual(spec.args, [
    promptOf(spec.args), '--output-format=json', '--print-timeout=30m', `--settings=${settings}`,
  ]);
  assert.ok(promptOf(spec.args).startsWith('--print='));
  assert.equal(spec.visible, false);
  assert.equal(spec.cwd, worktree);
});

test('codex app headless is a codex-app spec that says it lives only while the TUI is open', () => {
  const spec = launchSpec('codex-app-headless', base, env, deps);
  assert.equal(spec.route, 'codex-app');
  assert.equal(spec.lifetime, TUI_BOUND_LIFETIME);
  assert.equal(spec.command, 'R:codex');
  assert.deepEqual(spec.args, ['app-server', '--listen', 'stdio://']);
  assert.ok(spec.prompt.includes(brief) && !spec.prompt.includes('\n'));
});

test('haiku is an orchestrator request with a well-formed request object', () => {
  for (const kind of ['haiku']) {
    const spec = launchSpec(kind, base, env, deps);
    assert.equal(spec.via, 'orchestrator', kind);
    assert.deepEqual(spec.request, { kind, brief, worktree, title: base.title, brief_sha256: createHash('sha256').update(readFileSync(brief)).digest('hex') }, kind);
    assert.equal('command' in spec, false, `${kind}: must not invent a command`);
  }
});

test('the brief is a pointer line: the brief body is never inlined into any argument, script or request', () => {
  for (const kind of KINDS) {
    const spec = launchSpec(kind, base, env, deps);
    assert.ok(!JSON.stringify(spec).includes(BRIEF_BODY), `${kind}: brief body inlined`);
    const args = spec.args ?? spec.script?.args ?? [];
    const prompt = promptOf(args);
    if (prompt !== undefined) assert.ok(!prompt.includes('\n') && !prompt.includes('\r'), `${kind}: one line`);
  }
});

test('KINDS lists exactly the six live roster kinds', () => {
  assert.deepEqual([...KINDS].sort(), [
    'agy-headless', 'agy-interactive', 'codex-app-headless', 'codex-cli', 'codex-interactive', 'haiku',
  ]);
});

test('every roster snapshot label maps to a kind, and that kind has a route in KIND_ROUTES (every run)', () => {
  assert.deepEqual([...SNAPSHOT.labels].sort(), Object.values(ROSTER_LABELS).sort(), 'snapshot and module labels differ');
  for (const label of SNAPSHOT.labels) {
    const kind = kindForRosterLabel(label);
    assert.ok(KIND_ROUTES[kind], `snapshot kind "${label}" (${kind}) has no route`);
    const spec = launchSpec(kind, base, env, deps);
    assert.equal(classify(spec), KIND_ROUTES[kind], `${kind} takes a different route than KIND_ROUTES says`);
  }
});

test('every route names a snapshot kind (every run)', () => {
  const routed = new Set(SNAPSHOT.labels.map((label) => kindForRosterLabel(label)));
  for (const kind of Object.keys(KIND_ROUTES)) {
    assert.ok(routed.has(kind), `route for ${kind} names no roster label in the snapshot`);
  }
  assert.deepEqual(Object.keys(KIND_ROUTES).sort(), [...KINDS].sort());
});

test('codex cli through the agent is one kind with codex cli: its label is no roster row, and codex cli keeps its process route (every run)', () => {
  assertRefused(() => kindForRosterLabel('codex cli (launched through agent)'), 'UNHANDLED_ROSTER_KIND');
  assert.equal(KIND_ROUTES['codex-cli'], 'process');
  assert.equal(classify(launchSpec('codex-cli', base, env, deps)), 'process');
});

test('the live roster, when present, lists exactly the snapshot kinds; absent, this check is SKIPPED', (t) => {
  const live = process.env.WORKER_ROSTER_FILE || join(userInfo().homedir, '.claude', 'docs', 'worker-roster.md');
  if (!existsSync(live)) {
    t.skip(`no live roster at ${live}; the snapshot checks above still run`);
    return;
  }
  const labels = readFileSync(live, 'utf8').split(/\r?\n/)
    .filter((line) => line.startsWith('|'))
    .map((line) => line.split('|')[1].trim())
    .filter((cell) => cell !== 'kind' && !cell.startsWith('---'));
  assert.deepEqual([...labels].sort(), [...SNAPSHOT.labels].sort(),
    `live roster ${live} changed: update tests/fixtures/roster-kinds.json, chat/launch_kinds.mjs and KIND_ROUTES together`);
});

test('an unknown kind is refused with UNKNOWN_KIND', () => {
  assertRefused(() => launchSpec('claude-code', base, env, deps), 'UNKNOWN_KIND');
});

test('a missing or nonexistent or directory brief is refused with BRIEF_MISSING', () => {
  assertRefused(() => launchSpec('codex-cli', { ...base, brief: join(root, 'nope.md') }, env, deps), 'BRIEF_MISSING');
  assertRefused(() => launchSpec('codex-cli', { ...base, brief: briefDir }, env, deps), 'BRIEF_MISSING');
  assertRefused(() => launchSpec('codex-cli', { ...base, brief: undefined }, env, deps), 'BAD_ARG');
});

test('a worktree path that does not exist is refused with WORKTREE_MISSING', () => {
  assertRefused(() => launchSpec('codex-cli', { ...base, worktree: join(root, 'aesop-wt-missing') }, env, deps), 'WORKTREE_MISSING');
});

test('a primary checkout (.git is a directory) is refused with WORKTREE_PRIMARY', () => {
  const fs = fakeFs({ entries: { '/fx/aesop': 'dir', '/fx/aesop/.git': 'dir' } });
  assertRefused(() => launchSpec('codex-cli', { ...base, worktree: '/fx/aesop' }, env, { ...deps, fs }), 'WORKTREE_PRIMARY');
});

test('a real linked worktree (.git is a file) is accepted', () => {
  const fs = fakeFs({ entries: { '/fx/aesop-wt-ok': 'dir', '/fx/aesop-wt-ok/.git': 'file' } });
  const spec = launchSpec('codex-cli', { ...base, worktree: '/fx/aesop-wt-ok' }, env, { ...deps, fs });
  assert.equal(spec.cwd, '/fx/aesop-wt-ok');
});

test('a directory with no .git at all is refused with WORKTREE_NOT_WORKTREE', () => {
  const fs = fakeFs({ entries: { '/fx/aesop-wt-plain': 'dir' } });
  assertRefused(() => launchSpec('codex-cli', { ...base, worktree: '/fx/aesop-wt-plain' }, env, { ...deps, fs }), 'WORKTREE_NOT_WORKTREE');
});

test('a symlink or junction is resolved first: one whose real path is a primary is refused with WORKTREE_PRIMARY', () => {
  const fs = fakeFs({
    entries: { '/fx/aesop': 'dir', '/fx/aesop/.git': 'dir' },
    links: { '/fx/looks-like-a-worktree': '/fx/aesop' },
  });
  assertRefused(() => launchSpec('codex-cli', { ...base, worktree: '/fx/looks-like-a-worktree' }, env, { ...deps, fs }), 'WORKTREE_PRIMARY');
});

test('a symlink to a real linked worktree is accepted', () => {
  const fs = fakeFs({
    entries: { '/fx/aesop-wt-real': 'dir', '/fx/aesop-wt-real/.git': 'file' },
    links: { '/fx/alias': '/fx/aesop-wt-real' },
  });
  assert.equal(launchSpec('codex-cli', { ...base, worktree: '/fx/alias' }, env, { ...deps, fs }).kind, 'codex-cli');
});

test('worktree names containing ilure or task-f are refused with WORKTREE_NAME in any letter case', () => {
  const names = ['/fx/aesop-wt-Failure-retry', '/fx/aesop-wt-TaSk-F-9', '/fx/aesop-wt-ILURE', '/fx/aesop-wt-Task-f'];
  for (const name of names) {
    const fs = fakeFs({ entries: { [name]: 'dir', [`${name}/.git`]: 'file' } });
    assertRefused(() => launchSpec('codex-cli', { ...base, worktree: name }, env, { ...deps, fs }), 'WORKTREE_NAME');
  }
});

test('a symlink with a clean name whose real path is named task-f is refused with WORKTREE_NAME', () => {
  const fs = fakeFs({
    entries: { '/fx/aesop-wt-Task-F-real': 'dir', '/fx/aesop-wt-Task-F-real/.git': 'file' },
    links: { '/fx/clean-name': '/fx/aesop-wt-Task-F-real' },
  });
  assertRefused(() => launchSpec('codex-cli', { ...base, worktree: '/fx/clean-name' }, env, { ...deps, fs }), 'WORKTREE_NAME');
});

test('agy headless without a settings allow-list file is refused with SETTINGS_MISSING', () => {
  assertRefused(() => launchSpec('agy-headless', { ...base, settings: undefined }, env, deps), 'SETTINGS_MISSING');
  assertRefused(() => launchSpec('agy-headless', { ...base, settings: join(root, 'no.json') }, env, deps), 'SETTINGS_MISSING');
});

test('a visible kind without its launcher script is refused with TUI_LAUNCHER_MISSING', () => {
  const noLauncher = { ...env, AESOP_LAUNCH_TUI: join(root, 'no-launch_tui.py') };
  assertRefused(() => launchSpec('codex-interactive', base, noLauncher, deps), 'TUI_LAUNCHER_MISSING');
});

test('a resolution failure from the resolver propagates as its typed refusal', () => {
  const failing = () => { throw new LaunchError('EXECUTABLE_NOT_FOUND', 'cannot resolve "codex"'); };
  assertRefused(() => launchSpec('codex-cli', base, env, { resolve: failing }), 'EXECUTABLE_NOT_FOUND');
});

test('an unreadable roster fails closed with ROSTER_UNREADABLE', () => {
  const broken = { ...env, WORKER_ROSTER_FILE: join(root, 'no-such-roster.md') };
  assertRefused(() => launchSpec('codex-cli', base, broken, deps), 'ROSTER_UNREADABLE');
});

test('a kind with no exact roster row is refused with ROSTER_KIND_MISSING', () => {
  const labels = Object.values(ROSTER_LABELS).filter((l) => l !== 'codex cli');
  const noCodexCli = writeRoster('roster-no-codex-cli.md', labels);
  // 'codex cli (launched through agent)' is a different row and must not satisfy 'codex cli'.
  assertRefused(() => launchSpec('codex-cli', base, { ...env, WORKER_ROSTER_FILE: noCodexCli }, deps), 'ROSTER_KIND_MISSING');
});

test('a model is refused for kinds that take none, and a multi-line model is refused', () => {
  assertRefused(() => launchSpec('codex-cli', { ...base, model: 'x' }, env, deps), 'BAD_ARG');
  assertRefused(() => launchSpec('agy-interactive', { ...base, model: 'a\nb' }, env, deps), 'BAD_ARG');
});

test('a dash-leading title or model reaches launch_tui.py and the worker as one --name=value token', () => {
  for (const value of DASH_VALUES) {
    const spec = launchSpec('codex-interactive', { ...base, title: value }, env, deps);
    assert.ok(spec.args.includes(`--title=${value}`), `title ${JSON.stringify(value)} not in --title= form`);
    assert.ok(!spec.args.includes(value), `title ${JSON.stringify(value)} passed as its own token`);
    const parsed = spawnSync('python', ['-I', argparseMimic, ...spec.args.slice(1)], { encoding: 'utf8' });
    assert.equal(parsed.status, 0, `argparse refused title ${JSON.stringify(value)}: ${parsed.stderr}`);
    assert.deepEqual(JSON.parse(parsed.stdout), { script: spec.scriptPath, title: value });

    const agy = launchSpec('agy-interactive', { ...base, model: value }, env, deps);
    assert.ok(agy.script.args.includes(`--model=${value}`), `model ${JSON.stringify(value)} not in --model= form`);
    assert.ok(!agy.script.args.includes(value));
  }
});

test('codex exec terminates options before the prompt, so a prompt that begins with a dash is a prompt', () => {
  const spec = launchSpec('codex-cli', { ...base, title: '-x' }, env, deps);
  const dashIndex = spec.args.indexOf('--');
  assert.equal(dashIndex, spec.args.length - 2);
  assert.equal(spec.args[spec.args.length - 1], promptOf(spec.args));
});

test('hostile brief path, worktree and title come through as single literal arguments', () => {
  const hostileDir = join(root, 'hostile ; & $(echo PWNED) `x` \'q\'');
  mkdirSync(hostileDir, { recursive: true });
  const hostileBrief = join(hostileDir, 'brief ; & $(echo PWNED) `x`.md');
  writeFileSync(hostileBrief, 'body\n');
  const hostileWt = makeWorktree(join(hostileDir, 'wt ; & $(echo PWNED) `x` \'q\''));
  const title = 'chat "quoted" | pipe ; amp & $(boom) `tick`';
  const hostile = { brief: hostileBrief, worktree: hostileWt, title, settings, timeout: '5m' };

  const cli = launchSpec('codex-cli', hostile, env, deps);
  assert.equal(cli.args[3], `--cd=${hostileWt}`);
  assert.ok(cli.args[5].includes(hostileBrief));

  const agy = launchSpec('agy-headless', hostile, env, deps);
  assert.ok(agy.args[0].includes(hostileBrief));
  assert.equal(agy.args[3], `--settings=${settings}`);

  const orch = launchSpec('haiku', { ...hostile, title }, env, deps);
  assert.equal(orch.request.title, title);
  assert.equal(orch.request.brief, hostileBrief);
});

test('the generated visible script passes hostile brief, worktree and title through bash as literal argv', async () => {
  const hostileDir = join(root, 'vis ; & $(echo PWNED) `x` \'q\'');
  mkdirSync(hostileDir, { recursive: true });
  const hostileBrief = join(hostileDir, 'brief ; & $(echo PWNED) `x`.md');
  writeFileSync(hostileBrief, 'body\n');
  const hostileWt = makeWorktree(join(hostileDir, 'wt ; & $(echo PWNED) `x` \'q\''));
  const title = 'chat "quoted" | pipe ; $(boom) `tick` \'single\'';
  const shim = { codex: { command: process.execPath, prefixArgs: [stubEntry] } };
  const spec = launchSpec('codex-interactive', { brief: hostileBrief, worktree: hostileWt, title }, env,
    { resolve: (n) => shim[n] ?? fakeResolve(n) });

  const rec = recordingSpawn();
  const job = await launch(spec, { spawn: rec.spawn, windowMs: 30 });
  assert.equal(job.failed, undefined, `launch failed: ${job.reason}`);
  assert.ok(existsSync(spec.scriptPath), 'the script exists while its window has not run yet');
  assert.ok(readFileSync(spec.scriptPath, 'utf8').startsWith('#!/usr/bin/env bash\n'));
  assert.equal(rec.calls[0].command, 'R:python');

  const record = join(root, 'stub-record.json');
  const run = spawnSync('bash', [spec.scriptPath], { encoding: 'utf8', env: { ...process.env, STUB_RECORD: record } });
  assert.equal(run.status, 0, `script exited ${run.status}: ${run.stderr}`);
  const seen = JSON.parse(readFileSync(record, 'utf8'));
  const prompt = `Worker "${title}": read your brief at ${hostileBrief} and carry it out. Verify brief SHA-256 ${createHash('sha256').update('body\n').digest('hex')} before acting.`;
  assert.deepEqual(seen.argv, ['--yolo', prompt]);
  assert.equal(realpathSync.native(seen.cwd), realpathSync.native(hostileWt));
  assert.equal(existsSync(spec.scriptDir), false, 'the script trap removes its directory when the worker ends');
});

test('renderShellScript quotes every argument for bash, adds the EXIT trap, and normalises only program, cwd and trap paths', () => {
  const text = renderShellScript({
    program: ['C:\\Program Files\\nodejs\\node.exe', 'C:\\npm\\x.js'],
    args: ["it's", '$(boom)', 'a "b" | c'],
    cwd: 'C:\\work\\wt one',
    trapDir: 'C:\\state\\run-ab',
  });
  assert.equal(text, [
    '#!/usr/bin/env bash',
    "trap 'rm -rf -- '\\''C:/state/run-ab'\\'' 2>/dev/null; true' EXIT",
    "cd -- 'C:/work/wt one' || exit 1",
    "'C:/Program Files/nodejs/node.exe' 'C:/npm/x.js' 'it'\\''s' '$(boom)' 'a \"b\" | c'",
    '',
  ].join('\n'));
});

test('a script path that already exists is refused with SCRIPT_EXISTS and nothing is written through it', async () => {
  const spec = launchSpec('codex-interactive', base, env, deps);
  mkdirSync(spec.scriptDir);
  writeFileSync(spec.scriptPath, 'attacker content\n');
  const rec = recordingSpawn();
  await assert.rejects(() => launch(spec, { spawn: rec.spawn, windowMs: 10 }),
    (err) => err instanceof LaunchError && err.code === 'SCRIPT_EXISTS');
  assert.equal(readFileSync(spec.scriptPath, 'utf8'), 'attacker content\n', 'the existing file was overwritten');
  assert.equal(rec.calls.length, 0, 'nothing was spawned');
  rmSync(spec.scriptDir, { recursive: true, force: true });
});

test('a symlink or junction at the predicted script directory is refused, and its target is untouched', async () => {
  const spec = launchSpec('codex-interactive', base, env, deps);
  const victim = join(root, 'victim-dir');
  mkdirSync(victim, { recursive: true });
  writeFileSync(join(victim, 'keep.txt'), 'victim\n');
  symlinkSync(victim, spec.scriptDir, 'junction');
  const rec = recordingSpawn();
  await assert.rejects(() => launch(spec, { spawn: rec.spawn, windowMs: 10 }),
    (err) => err instanceof LaunchError && err.code === 'SCRIPT_EXISTS');
  assert.equal(readFileSync(join(victim, 'keep.txt'), 'utf8'), 'victim\n');
  assert.equal(existsSync(join(victim, 'launch.sh')), false, 'a script was written through the link');
  assert.equal(rec.calls.length, 0);
});

test('a script directory cannot be created because a file already sits there: refused with SCRIPT_EXISTS', async () => {
  const spec = launchSpec('codex-interactive', base, env, deps);
  mkdirSync(dirname(spec.scriptDir), { recursive: true });
  writeFileSync(spec.scriptDir, 'not a directory\n');
  await assert.rejects(() => launch(spec, { spawn: recordingSpawn().spawn, windowMs: 10 }),
    (err) => err instanceof LaunchError && err.code === 'SCRIPT_EXISTS');
  assert.equal(readFileSync(spec.scriptDir, 'utf8'), 'not a directory\n');
});

test('launch starts a process spec detached and reports a job when the child is still running after the window', async () => {
  const spec = launchSpec('codex-cli', base, env, deps);
  const rec = recordingSpawn(() => fakeChild({ pid: 4242 }));
  const started = Date.now();
  const job = await launch(spec, { spawn: rec.spawn, windowMs: 40 });
  assert.ok(Date.now() - started < 2000, 'launch waited longer than its window');
  assert.notEqual(typeof job.then, 'function');
  assert.equal(job.failed, undefined);
  assert.equal(job.pid, 4242);
  assert.equal(job.logFile, spec.logFile);
  assert.equal(job.kind, 'codex-cli');
  assert.ok(!Number.isNaN(Date.parse(job.startedAt)));
  const { command, args, opts } = rec.calls[0];
  assert.equal(command, 'R:codex');
  assert.deepEqual(args, spec.args);
  assert.equal(opts.shell, false);
  assert.equal(opts.detached, true);
  assert.equal(opts.cwd, worktree);
  assert.equal(opts.stdio[1], opts.stdio[2], 'stdout and stderr share the log file');
  assert.ok(existsSync(spec.logFile));
});

test('a child that is still running after the window keeps no exit listener from the launch', async () => {
  const child = fakeChild();
  await launch(launchSpec('agy-headless', base, env, deps), { spawn: recordingSpawn(() => child).spawn, windowMs: 20 });
  assert.equal(child.listenerCount('exit'), 0);
  assert.equal(child.unrefCalled, true);
});

test('a child that exits non-zero inside the window is a failed launch with exitCode and logTail', async () => {
  const spec = launchSpec('codex-cli', base, env, deps);
  const spawn = (command, args, opts) => {
    writeFileSync(spec.logFile, 'error: unrecognized argument\n');
    return fakeChild({ exitAfterMs: 0, exitCode: 2 });
  };
  const job = await launch(spec, { spawn, windowMs: 200 });
  assert.equal(job.failed, true);
  assert.equal(job.exitCode, 2);
  assert.ok(job.logTail.includes('unrecognized argument'));
  assert.equal(job.pid, undefined);
});

test('a spawn error (ENOENT: no pid, error event) is a failed launch, not a job', async () => {
  const spec = launchSpec('codex-cli', base, env, deps);
  const child = fakeChild({ noPid: true, errorAfterMs: 0, error: new Error('spawn R:codex ENOENT') });
  const job = await launch(spec, { spawn: () => child, windowMs: 200 });
  assert.equal(job.failed, true);
  assert.equal(job.exitCode, null);
  assert.ok(job.reason.includes('ENOENT'), job.reason);
});

test('a spawn that throws synchronously is a failed launch', async () => {
  const spec = launchSpec('codex-cli', base, env, deps);
  const job = await launch(spec, { spawn: () => { throw new Error('EACCES'); }, windowMs: 50 });
  assert.equal(job.failed, true);
  assert.ok(job.reason.includes('EACCES'));
});

test('outcome 1, expected launcher: exit 0 inside the window is launched, untracked, with no pid, script kept for the trap', async () => {
  const spec = launchSpec('codex-interactive', base, env, deps);
  assert.equal(spec.expectsLauncherExit, true);
  const job = await launch(spec, { spawn: () => fakeChild({ exitAfterMs: 0, exitCode: 0 }), windowMs: 200 });
  assert.equal(job.failed, undefined);
  assert.equal(job.finished, undefined);
  assert.equal(job.launched, true);
  assert.equal(job.tracked, false);
  assert.equal('pid' in job, false, 'a dead launcher pid must not be returned as the worker');
  assert.equal(job.launcherExitCode, 0);
  assert.ok(existsSync(spec.scriptPath));
});

test('outcome 2, expected launcher: non-zero exit inside the window is a failure with exitCode and logTail', async () => {
  const spec = launchSpec('agy-interactive', base, env, deps);
  const job = await launch(spec, {
    spawn: () => { writeFileSync(spec.logFile, 'window: cannot find terminal\n'); return fakeChild({ exitAfterMs: 0, exitCode: 3 }); },
    windowMs: 200,
  });
  assert.equal(job.failed, true);
  assert.equal(job.exitCode, 3);
  assert.ok(job.logTail.includes('cannot find terminal'));
  assert.equal(existsSync(spec.scriptDir), false);
});

test('outcome 3, plain process: exit 0 inside the window is finished, not a failure and not a running job', async () => {
  const spec = launchSpec('codex-cli', base, env, deps);
  assert.equal(spec.expectsLauncherExit, false);
  const spawn = () => {
    writeFileSync(spec.logFile, 'worker done in 0.1s\n');
    return fakeChild({ exitAfterMs: 0, exitCode: 0 });
  };
  const job = await launch(spec, { spawn, windowMs: 200 });
  assert.equal(job.failed, undefined);
  assert.equal(job.finished, true);
  assert.equal(job.exitCode, 0);
  assert.ok(job.logTail.includes('worker done'));
  assert.equal('pid' in job, false);
});

test('outcome 4, plain process: a child still running after the window is a tracked job with its pid', async () => {
  const spec = launchSpec('codex-cli', base, env, deps);
  const job = await launch(spec, { spawn: () => fakeChild({ pid: 4242 }), windowMs: 40 });
  assert.equal(job.failed, undefined);
  assert.equal(job.finished, undefined);
  assert.equal(job.pid, 4242);
  assert.equal(job.tracked, true);
});

test('blocker: a visible launcher still running at the end of the window is never a tracked job, and its pid is only launcherPid', async () => {
  const spec = launchSpec('codex-interactive', base, env, deps);
  const job = await launch(spec, { spawn: () => fakeChild({ pid: 4242 }), windowMs: 40 });
  assert.equal(job.failed, undefined);
  assert.equal(job.tracked, false);
  assert.equal('pid' in job, false, 'the window launcher must not be returned as the worker pid');
  assert.equal(job.launcherPid, 4242);
  assert.equal(job.handleFile, spec.handleFile);
});

test('blocker: a visible launcher that exited 0 is untracked, and never reports a pid', async () => {
  const spec = launchSpec('agy-interactive', base, env, deps);
  const job = await launch(spec, { spawn: () => fakeChild({ pid: 4242, exitAfterMs: 0, exitCode: 0 }), windowMs: 200 });
  assert.equal(job.tracked, false);
  assert.equal('pid' in job, false);
  assert.equal('launcherPid' in job, false);
  assert.equal(job.handleFile, spec.handleFile);
});

/**
 * A handle file for unit tests. fingerprint is written into the handle as the script would write it: the default is
 * the worker's start time 'FP-A'; pass null for "not captured", or undefined to omit the field entirely.
 */
function unitHandle(name, opts = {}) {
  const pid = opts.pid ?? 31337;
  const fingerprint = 'fingerprint' in opts ? opts.fingerprint : 'FP-A';
  const dir = join(root, 'handles-unit');
  mkdirSync(dir, { recursive: true });
  const file = join(dir, `${name}.json`);
  rmSync(file, { recursive: true, force: true });
  rmSync(join(dir, `${name}.ended.json`), { recursive: true, force: true });
  const obj = { runId: name, kind: 'codex-interactive', title: 'a "t"', startedAt: '2026-11-29T00:00:00.000Z', pid };
  if (fingerprint !== undefined) obj.fingerprint = fingerprint;
  writeFileSync(file, JSON.stringify(obj));
  return file;
}
const alive = (fingerprint) => () => ({ alive: true, fingerprint });

test('readHandle: pending before any write; running with the worker pid once written; a missing handle with no tombstone is pending', () => {
  const dir = join(root, 'handles-unit');
  mkdirSync(dir, { recursive: true });
  const absent = join(dir, 'run-absent.json');
  assert.deepEqual(readHandle(absent, { probe: alive('FP-A') }), { state: 'pending' });
  const file = unitHandle('run-running');
  const running = readHandle(file, { probe: alive('FP-A') });
  assert.equal(running.state, 'running');
  assert.equal(running.pid, 31337);
  assert.equal(running.title, 'a "t"');
  assert.equal(running.kind, 'codex-interactive');
  assert.equal(running.startedAt, '2026-11-29T00:00:00.000Z');
});

test('a live pid whose start time differs from the handle fingerprint is unknown, never running', () => {
  const file = unitHandle('run-reused');
  const r = readHandle(file, { probe: alive('FP-B') });
  assert.equal(r.state, 'unknown');
  assert.notEqual(r.state, 'running');
});

test('reviewer scenario 1b: the worker exits, its pid is reused by another process, a later read is unknown and never running', () => {
  // The handle was written with the worker's own fingerprint. The pid now belongs to another process.
  const file = unitHandle('run-1b', { fingerprint: 'Mon Nov 29 19:00:00 2026' });
  const r = readHandle(file, { probe: alive('Tue Nov 30 08:15:00 2026') });
  assert.equal(r.state, 'unknown');
  assert.notEqual(r.state, 'running');
  assert.equal(existsSync(`${file}.fp`), false, 'no fingerprint side file any more');
});

test('a handle whose fingerprint is null (never captured) is unknown for a live pid, never running', () => {
  const file = unitHandle('run-null', { fingerprint: null });
  const r = readHandle(file, { probe: alive('FP-A') });
  assert.equal(r.state, 'unknown');
  assert.notEqual(r.state, 'running');
});

test('a handle with no fingerprint field at all is unknown for a live pid, never running', () => {
  const file = unitHandle('run-missing-fp', { fingerprint: undefined });
  assert.equal(readHandle(file, { probe: alive('FP-A') }).state, 'unknown');
});

test('a live pid whose start time cannot be read is unknown', () => {
  const file = unitHandle('run-unreadable');
  assert.equal(readHandle(file, { probe: () => ({ alive: null, fingerprint: null }) }).state, 'unknown');
});

test('a handle path that is a directory is unknown with a reason, not a raw filesystem error', () => {
  const dir = join(root, 'handles-unit');
  mkdirSync(dir, { recursive: true });
  const path = join(dir, 'run-dir-handle.json');
  rmSync(path, { recursive: true, force: true });
  mkdirSync(path);
  const r = readHandle(path, { probe: alive('FP-A') });
  assert.equal(r.state, 'unknown');
  assert.ok(r.reason.includes('cannot be read'), r.reason);
});

test('a tombstone path that is a directory is unknown with a reason', () => {
  const file = unitHandle('run-dir-tomb');
  rmSync(file, { force: true });
  const tomb = join(dirname(file), 'run-dir-tomb.ended.json');
  rmSync(tomb, { recursive: true, force: true });
  mkdirSync(tomb);
  const r = readHandle(file, { probe: alive('FP-A') });
  assert.equal(r.state, 'unknown');
  assert.ok(r.reason.includes('cannot be read'), r.reason);
});

test('a dead pid is ended', () => {
  const file = unitHandle('run-dead');
  const r = readHandle(file, { probe: () => ({ alive: false, fingerprint: null }) });
  assert.equal(r.state, 'ended');
});

test('a tombstone makes ended visible to a reader that never saw the handle (second process), with the exit code and end time', () => {
  const file = unitHandle('run-tomb');
  rmSync(file, { force: true });
  const tomb = join(dirname(file), 'run-tomb.ended.json');
  writeFileSync(tomb, JSON.stringify({ runId: 'run-tomb', exitCode: 5, endedAt: '2026-11-29T01:02:03Z' }));
  const r = readHandle(file, { probe: alive('FP-A') });
  assert.equal(r.state, 'ended');
  assert.equal(r.exitCode, 5);
  assert.equal(r.endedAt, '2026-11-29T01:02:03Z');
});

test('tombstones older than the maximum age are removed on the next visible launch; fresh ones stay', async () => {
  const handlesDir = join(root, 'state', 'launch-logs', 'handles');
  mkdirSync(handlesDir, { recursive: true });
  const old = join(handlesDir, 'run-old.ended.json');
  const fresh = join(handlesDir, 'run-fresh.ended.json');
  writeFileSync(old, '{"exitCode":0}');
  writeFileSync(fresh, '{"exitCode":0}');
  const longAgo = new Date(Date.now() - TOMBSTONE_MAX_AGE_MS - 60_000);
  utimesSync(old, longAgo, longAgo);
  const spec = launchSpec('codex-interactive', base, env, deps);
  await launch(spec, { spawn: () => fakeChild({ exitAfterMs: 0, exitCode: 0 }), windowMs: 100 });
  assert.equal(existsSync(old), false, 'the old tombstone was not pruned');
  assert.equal(existsSync(fresh), true, 'a fresh tombstone was pruned');
  rmSync(fresh, { force: true });
});

test('readHandle refuses a present file that is not a valid handle', () => {
  const dir = join(root, 'handles-unit');
  mkdirSync(dir, { recursive: true });
  const file = join(dir, 'run-bad.json');
  writeFileSync(file, '{"pid":"x"}');
  assertRefused(() => readHandle(file), 'HANDLE_MALFORMED');
});

test('a directory named like a tombstone does not break a visible launch; the launch succeeds and the problem is logged', async () => {
  const handlesDir = join(root, 'state', 'launch-logs', 'handles');
  mkdirSync(join(handlesDir, 'run-dirtomb.ended.json'), { recursive: true });
  const spec = launchSpec('codex-interactive', base, env, deps);
  const job = await launch(spec, { spawn: () => fakeChild({ exitAfterMs: 0, exitCode: 0 }), windowMs: 100 });
  assert.equal(job.launched, true, JSON.stringify(job));
  assert.equal(existsSync(join(handlesDir, 'run-dirtomb.ended.json')), true, 'a directory is never removed by pruning');
  rmSync(join(handlesDir, 'run-dirtomb.ended.json'), { recursive: true, force: true });
});

test('pruning considers only regular files: a directory and a symlink are skipped, never removed', () => {
  const removed = [];
  const longAgo = { mtimeMs: 0 };
  const fsOps = {
    readdir: () => ['run-dir.ended.json', 'run-link.ended.json', 'run-old.ended.json'],
    lstat: (p) => {
      if (p.endsWith('run-dir.ended.json')) return { isFile: () => false, isDirectory: () => true, ...longAgo };
      if (p.endsWith('run-link.ended.json')) return { isFile: () => false, isSymbolicLink: () => true, ...longAgo };
      return { isFile: () => true, ...longAgo };
    },
    rm: (p) => removed.push(p),
  };
  const r = pruneTombstones('/fx/handles', Date.now(), TOMBSTONE_MAX_AGE_MS, fsOps);
  assert.deepEqual(removed.map((p) => p.split(/[\\/]/).pop()), ['run-old.ended.json']);
  assert.equal(r.skipped, 2);
  assert.equal(r.removed, 1);
  assert.deepEqual(r.errors, []);
});

test('an unreadable entry is reported in errors, and the other entries are still pruned', () => {
  const removed = [];
  const fsOps = {
    readdir: () => ['run-bad.ended.json', 'run-old.ended.json'],
    lstat: (p) => {
      if (p.endsWith('run-bad.ended.json')) throw Object.assign(new Error('EACCES: permission denied'), { code: 'EACCES' });
      return { isFile: () => true, mtimeMs: 0 };
    },
    rm: (p) => removed.push(p),
  };
  const r = pruneTombstones('/fx/handles', Date.now(), TOMBSTONE_MAX_AGE_MS, fsOps);
  assert.equal(r.errors.length, 1);
  assert.ok(r.errors[0].message.includes('EACCES'));
  assert.equal(removed.length, 1, 'the readable old tombstone was still pruned');
});

test('a readdir failure is reported in errors and never thrown', () => {
  const r = pruneTombstones('/fx/handles', Date.now(), TOMBSTONE_MAX_AGE_MS, {
    readdir: () => { throw Object.assign(new Error('EIO: i/o error'), { code: 'EIO' }); },
    lstat: () => ({}),
    rm: () => {},
  });
  assert.equal(r.errors.length, 1);
});

test('a handle path that already exists is refused with SCRIPT_EXISTS before anything is spawned', async () => {
  const spec = launchSpec('codex-interactive', base, env, deps);
  mkdirSync(dirname(spec.handleFile), { recursive: true });
  writeFileSync(spec.handleFile, '{"pid":1,"kind":"x","title":"x"}');
  const rec = recordingSpawn();
  await assert.rejects(() => launch(spec, { spawn: rec.spawn, windowMs: 10 }),
    (err) => err instanceof LaunchError && err.code === 'SCRIPT_EXISTS');
  assert.equal(rec.calls.length, 0);
  rmSync(spec.handleFile, { force: true });
});

test('a visible worker writes a handle with its live Windows pid, readHandle reports it, the EXIT trap removes it', async () => {
  const pidFile = join(root, 'handle-stub.pid');
  const releaseFile = join(root, 'handle-stub.release');
  const handleStub = join(root, 'handle-stub.mjs');
  // The stub stays alive until the test has observed the live handle and creates the release file. The safety
  // timer ends it if the test never releases it, so a failed run cannot leave a worker running.
  writeFileSync(handleStub, [
    "import { writeFileSync, existsSync } from 'node:fs';",
    'writeFileSync(process.env.STUB_PID_FILE, String(process.pid));',
    'const safety = setTimeout(() => process.exit(3), 60000);',
    'const poll = setInterval(() => {',
    '  if (existsSync(process.env.STUB_RELEASE_FILE)) { clearInterval(poll); clearTimeout(safety); }',
    '}, 20);',
    '',
  ].join('\n'));
  const hostileTitle = 'hostile "title" \' ; $(x) `y`';
  const shim = { codex: { command: process.execPath, prefixArgs: [handleStub] } };
  const spec = launchSpec('codex-interactive', { ...base, title: hostileTitle }, env, { resolve: (n) => shim[n] ?? fakeResolve(n) });
  const job = await launch(spec, { spawn: () => fakeChild({ exitAfterMs: 0, exitCode: 0 }), windowMs: 200 });
  assert.equal(job.tracked, false);
  assert.equal(readHandle(spec.handleFile).state, 'pending');

  const bash = spawn('bash', [spec.scriptPath], { env: { ...process.env, STUB_PID_FILE: pidFile, STUB_RELEASE_FILE: releaseFile }, stdio: 'ignore' });
  const exited = new Promise((resolveExit) => bash.on('exit', resolveExit));
  // Diagnostic only: on timeout the error names the last readHandle result and whether the handle file existed,
  // so a red run says what the reader saw. The deadline and the poll are unchanged.
  let lastRead = null;
  const handle = await pollUntil(() => {
    lastRead = readHandle(spec.handleFile);
    return lastRead.state === 'running' ? lastRead : null;
  }, 10000).catch((err) => {
    throw new Error(`${err.message}; last readHandle=${JSON.stringify(lastRead)} handleFileExists=${existsSync(spec.handleFile)}`);
  });
  const stubPid = await pollUntil(() => (existsSync(pidFile) ? Number(readFileSync(pidFile, 'utf8')) : null), 10000);
  assert.equal(handle.pid, stubPid, 'the handle pid must be the stub process pid');
  const raw = JSON.parse(readFileSync(spec.handleFile, 'utf8'));
  assert.equal(typeof raw.fingerprint, 'string', 'the script wrote the worker start time into the handle');
  assert.equal(raw.fingerprint, probeProcess(stubPid).fingerprint, 'the script fingerprint is the canonical probe format');
  assert.equal(handle.title, hostileTitle);
  assert.equal(handle.kind, 'codex-interactive');
  assert.equal(isAlive(handle.pid), true, 'the handle pid is a live process while the worker runs');

  // Only now let the worker finish: the live handle has been observed, so the removal is what is tested.
  writeFileSync(releaseFile, '');
  await exited;
  assert.equal(isAlive(stubPid), false, 'the handle pid is gone after the worker exits');
  assert.equal(readHandle(spec.handleFile).state, 'ended');
  assert.equal(existsSync(spec.scriptDir), false);
});

test('a worker that exits 5 leaves exitCode 5 in the launcher log line and in the tombstone, and readHandle reports it', async () => {
  const pidFile = join(root, 'exit5-stub.pid');
  const exit5Stub = join(root, 'exit5-stub.mjs');
  writeFileSync(exit5Stub, [
    "import { writeFileSync } from 'node:fs';",
    'writeFileSync(process.env.STUB_PID_FILE, String(process.pid));',
    'setTimeout(() => process.exit(5), 300);',
    '',
  ].join('\n'));
  const shim = { codex: { command: process.execPath, prefixArgs: [exit5Stub] } };
  const spec = launchSpec('codex-interactive', base, env, { resolve: (n) => shim[n] ?? fakeResolve(n) });
  await launch(spec, { spawn: () => fakeChild({ exitAfterMs: 0, exitCode: 0 }), windowMs: 100 });
  const bash = spawn('bash', [spec.scriptPath], { env: { ...process.env, STUB_PID_FILE: pidFile }, stdio: 'ignore' });
  const code = await new Promise((resolveExit) => bash.on('exit', resolveExit));
  assert.equal(code, 5, 'the window script exits with the worker code');
  const logLines = readFileSync(spec.logFile, 'utf8').split('\n').filter((l) => l.includes('"type":"worker-exit"'));
  assert.equal(logLines.length, 1, 'exactly one worker-exit line in the launcher log');
  assert.equal(JSON.parse(logLines[0]).exitCode, 5);
  const r = readHandle(spec.handleFile);
  assert.equal(r.state, 'ended');
  assert.equal(r.exitCode, 5);
  assert.equal(r.exitLine, true);
  assert.equal(existsSync(spec.handleFile), false);
});

/** Wrapper that runs a window script in the background, sends it a signal after a short delay, and reports its status. */
const SIGNAL_WRAPPER = join(root, 'signal-wrapper.sh');
writeFileSync(SIGNAL_WRAPPER, [
  // Job control gives the background script its own process group and stops bash from ignoring SIGINT for it.
  'set -m',
  'bash "$1" & p=$!',
  'sleep 1.5',
  'kill -"$2" "$p" 2>/dev/null',
  'wait "$p"',
  'echo "status=$?"',
  '',
].join('\n'));

/**
 * Runs a real visible script under bash with a stub worker. With a signal name, the script is signalled from
 * inside bash (the wrapper), since Windows node cannot deliver SIGHUP or SIGINT to a bash child. The stub worker
 * is killed at the end so nothing outlives the test.
 */
async function runVisibleScript(name, stubBody, signal) {
  const pidFile = join(root, `${name}.pid`);
  const stub = join(root, `${name}.mjs`);
  writeFileSync(stub, ["import { writeFileSync } from 'node:fs';", 'writeFileSync(process.env.STUB_PID_FILE, String(process.pid));', stubBody, ''].join('\n'));
  const shim = { codex: { command: process.execPath, prefixArgs: [stub] } };
  const spec = launchSpec('codex-interactive', { ...base, title: `run-${name}` }, env, { resolve: (n) => shim[n] ?? fakeResolve(n) });
  await launch(spec, { spawn: () => fakeChild({ exitAfterMs: 0, exitCode: 0 }), windowMs: 100 });
  const childEnv = { ...process.env, STUB_PID_FILE: pidFile };
  let status;
  if (signal) {
    const r = spawnSync('bash', [SIGNAL_WRAPPER, spec.scriptPath, signal], { encoding: 'utf8', env: childEnv });
    status = Number(/status=(\d+)/.exec(r.stdout)[1]);
  } else {
    status = spawnSync('bash', [spec.scriptPath], { env: childEnv }).status;
  }
  const pid = existsSync(pidFile) ? Number(readFileSync(pidFile, 'utf8')) : null;
  if (pid) { try { process.kill(pid); } catch { /* already gone */ } }
  return { spec, status };
}

for (const [signal, number] of [['HUP', 129], ['INT', 130], ['TERM', 143]]) {
  test(`a script ended by SIG${signal} records signal ${signal} and exitCode null, never a clean exit (real bash)`, async () => {
    const { spec, status } = await runVisibleScript(`sig-${signal}`, 'setTimeout(() => {}, 4000);', signal);
    assert.equal(status, number, `the script exits ${number} on SIG${signal}`);
    const r = readHandle(spec.handleFile);
    assert.equal(r.state, 'ended');
    assert.equal(r.exitCode, null, 'a cut-off worker has no exit code');
    assert.equal(r.signal, signal);
    assert.equal(r.outcome, 'signal');
    const logLine = JSON.parse(readFileSync(spec.logFile, 'utf8').split('\n').find((l) => l.includes('"type":"worker-exit"')));
    assert.equal(logLine.exitCode, null);
    assert.equal(logLine.signal, signal);
  });
}

test('a worker that exits 0 normally records exitCode 0 with outcome exit and no signal (real bash)', async () => {
  const { spec, status } = await runVisibleScript('exit-zero', 'setTimeout(() => process.exit(0), 300);', null);
  assert.equal(status, 0);
  const r = readHandle(spec.handleFile);
  assert.equal(r.state, 'ended');
  assert.equal(r.exitCode, 0);
  assert.equal(r.signal, null);
  assert.equal(r.outcome, 'exit');
});

test('a worker that exits 5 normally records exitCode 5 with outcome exit (real bash)', async () => {
  const { spec, status } = await runVisibleScript('exit-five', 'setTimeout(() => process.exit(5), 300);', null);
  assert.equal(status, 5);
  const r = readHandle(spec.handleFile);
  assert.equal(r.exitCode, 5);
  assert.equal(r.signal, null);
  assert.equal(r.outcome, 'exit');
});

test('skipped prune entries each get one launcher log line that says why, and a hostile name cannot add a second line', async () => {
  const hostile = 'run-evil.ended.json\n{"type":"worker-exit","runId":"run-evil","exitCode":0,"endedAt":"x"}\r .ended.json';
  const kinds = { 'run-dir.ended.json': 'dir', 'run-link.ended.json': 'link', [hostile]: 'link' };
  const pruneFs = {
    readdir: () => Object.keys(kinds),
    lstat: (p) => {
      const name = p.split(/[\\/]/).pop();
      if (kinds[name] === 'dir') return { isFile: () => false, isDirectory: () => true, isSymbolicLink: () => false, mtimeMs: 0 };
      return { isFile: () => false, isDirectory: () => false, isSymbolicLink: () => true, mtimeMs: 0 };
    },
    rm: () => { throw new Error('nothing should be removed'); },
  };
  const spec = launchSpec('codex-interactive', { ...base, title: 'prune-log' }, env, deps);
  const job = await launch(spec, { spawn: () => fakeChild({ exitAfterMs: 0, exitCode: 0 }), windowMs: 100, pruneFs });
  assert.equal(job.launched, true);
  const lines = readFileSync(spec.logFile, 'utf8').split('\n').filter((l) => l.length > 0);
  const skipLines = lines.filter((l) => l.startsWith('tombstone prune skipped'));
  assert.equal(skipLines.length, 3, `expected one line per skipped entry, got ${skipLines.length}: ${skipLines.join(' | ')}`);
  assert.ok(skipLines.some((l) => l.endsWith('(directory)')), 'the directory is named as a directory');
  assert.equal(skipLines.filter((l) => l.endsWith('(symlink)')).length, 2, 'both symlink-like entries say symlink');
  const parsesAsExit = lines.some((l) => {
    try { return JSON.parse(l).type === 'worker-exit'; } catch { return false; }
  });
  assert.equal(parsesAsExit, false, 'a hostile name produced a line that parses as a worker-exit record');
  assert.equal(lines.length, 3, 'the hostile name stays inside its own single line');
});

/** Polls fn every 50 ms until it returns a non-null value, or fails after timeoutMs. */
async function pollUntil(fn, timeoutMs) {
  const deadline = Date.now() + timeoutMs;
  for (;;) {
    const value = fn();
    if (value !== null && value !== undefined) return value;
    if (Date.now() > deadline) throw new Error('timed out waiting for condition');
    await new Promise((r) => setTimeout(r, 50));
  }
}

/** True while a process with this pid exists (signal 0 probes without signalling). */
function isAlive(pid) {
  try {
    process.kill(pid, 0);
    return true;
  } catch {
    return false;
  }
}

test('any kind: a spawn error inside the window is a failure, whatever the expectation', async () => {
  for (const kind of ['codex-cli', 'codex-interactive']) {
    const spec = launchSpec(kind, base, env, deps);
    const job = await launch(spec, {
      spawn: () => fakeChild({ noPid: true, errorAfterMs: 0, error: new Error('spawn ENOENT') }),
      windowMs: 200,
    });
    assert.equal(job.failed, true, kind);
    assert.ok(job.reason.includes('ENOENT'), kind);
  }
});

const EXPECTATION = {
  'codex-app-headless': false,
  'agy-headless': false,
  'agy-interactive': true,
  'codex-interactive': true,
  'codex-cli': false,
  haiku: false,
};
for (const kind of KINDS) {
  test(`roster kind ${kind} declares expectsLauncherExit = ${EXPECTATION[kind]}`, () => {
    assert.ok(kind in EXPECTATION, `no expectation written for ${kind}`);
    assert.equal(launchSpec(kind, base, env, deps).expectsLauncherExit, EXPECTATION[kind]);
  });
}

test('a visible launch that fails removes the script directory it created', async () => {
  const spec = launchSpec('codex-interactive', base, env, deps);
  const job = await launch(spec, { spawn: () => fakeChild({ exitAfterMs: 0, exitCode: 1 }), windowMs: 200 });
  assert.equal(job.failed, true);
  assert.equal(existsSync(spec.scriptDir), false, 'the failed launch left its script directory behind');
});

test('launch refuses codex-app and orchestrator specs before spawning anything', async () => {
  const rec = recordingSpawn();
  await assert.rejects(() => launch(launchSpec('codex-app-headless', base, env, deps), { spawn: rec.spawn }),
    (err) => err instanceof LaunchError && err.code === 'USE_DRIVER');
  await assert.rejects(() => launch(launchSpec('haiku', base, env, deps), { spawn: rec.spawn }),
    (err) => err instanceof LaunchError && err.code === 'NOT_A_PROCESS');
  assert.equal(rec.calls.length, 0);
});

test('formatOrchestratorRequest renders one pointer line and JSON-quotes hostile values', () => {
  const hostileDir = join(root, 'orch ; & $(echo PWNED) `x` \'q\'');
  mkdirSync(hostileDir, { recursive: true });
  const hostileBrief = join(hostileDir, 'brief "q" ; | `x`.md');
  const hostileWt = join(hostileDir, 'wt $(boom) \\ back');
  const title = 'a "b" | c ; $(d) `e` \\ f';
  const line = formatOrchestratorRequest({ kind: 'haiku', brief: hostileBrief, worktree: hostileWt, title });
  assert.ok(!/[\r\n\u2028\u2029]/.test(line), 'one line');
  assert.ok(line.startsWith('DISPATCH kind=haiku '));
  const decode = (key) => JSON.parse(new RegExp(`${key}=("(?:[^"\\\\]|\\\\.)*")`).exec(line)[1]);
  assert.equal(decode('brief'), hostileBrief);
  assert.equal(decode('worktree'), hostileWt);
  assert.equal(decode('title'), title);
});

test('formatOrchestratorRequest refuses a multi-line value and a malformed request', () => {
  assertRefused(() => formatOrchestratorRequest({ kind: 'haiku', brief, worktree, title: 'a\nb' }), 'BAD_ARG');
  assertRefused(() => formatOrchestratorRequest({ kind: 'haiku', brief, worktree }), 'BAD_ARG');
});

/** A fake codex app-server: answers the protocol per scenario and records what it was sent. */
function fakeAppServer(scenario = 'ok') {
  const child = new EventEmitter();
  child.pid = 777;
  child.killed = false;
  child.unrefCalled = false;
  child.sent = [];
  child.stdout = new PassThrough();
  const say = (text) => setImmediate(() => child.stdout.write(text));
  const line = (obj) => `${JSON.stringify(obj)}\n`;
  const reply = (msg) => {
    if (msg.method === 'initialized') return undefined;
    if (msg.method === 'initialize') {
      if (scenario === 'malformed') return say('this is not json\n');
      if (scenario === 'exit-early') return setImmediate(() => child.emit('exit', 1));
      if (scenario === 'silent') return undefined;
      return say(line({ id: msg.id, result: { userAgent: 'fake' } }));
    }
    if (msg.method === 'thread/start') {
      if (scenario === 'error') return say(line({ id: msg.id, error: { code: -32000, message: 'thread refused' } }));
      if (scenario === 'no-thread-id') return say(line({ id: msg.id, result: { thread: {} } }));
      return say(line({ id: msg.id, result: { thread: { id: 'thr-1' } } }));
    }
    if (msg.method === 'turn/start') {
      if (scenario === 'null-turn') return say(line({ id: msg.id, result: { turn: null } }));
      return say(line({ id: msg.id, result: { turn: { id: 'turn-1', items: [], status: 'inProgress' } } }));
    }
    return undefined;
  };
  child.stdin = {
    write(text) {
      for (const raw of text.split('\n').filter((l) => l !== '')) {
        const msg = JSON.parse(raw);
        child.sent.push(msg);
        reply(msg);
      }
      return true;
    },
    on() {},
  };
  child.kill = () => { child.killed = true; return true; };
  child.unref = () => { child.unrefCalled = true; };
  return child;
}

function appSpawn(child) {
  const calls = [];
  const spawn = (command, args, opts) => { calls.push({ command, args, opts }); return child; };
  return { spawn, calls };
}

const appSpec = () => launchSpec('codex-app-headless', base, env, deps);

test('launchCodexApp runs initialize, initialized, thread/start, turn/start and returns exactly pid, threadId, logFile', async () => {
  const child = fakeAppServer('ok');
  const fake = appSpawn(child);
  const spec = appSpec();
  const result = await launchCodexApp(spec, { spawn: fake.spawn, timeoutMs: 2000 });
  assert.deepEqual(Object.keys(result).sort(), ['logFile', 'pid', 'threadId']);
  assert.deepEqual(result, { pid: 777, threadId: 'thr-1', logFile: spec.logFile });
  assert.equal(fake.calls[0].command, 'R:codex');
  assert.deepEqual(fake.calls[0].args, ['app-server', '--listen', 'stdio://']);
  assert.equal(fake.calls[0].opts.shell, false);
  assert.deepEqual(child.sent.map((m) => m.method), ['initialize', 'initialized', 'thread/start', 'turn/start']);
  assert.equal(child.sent[1].id, undefined, 'initialized is a notification');
  assert.equal(child.sent[2].params.cwd, worktree);
  assert.equal(child.sent[3].params.threadId, 'thr-1');
  assert.deepEqual(child.sent[3].params.input, [{ type: 'text', text: spec.prompt }]);
  assert.equal(child.killed, false, 'a healthy server is left running');
  assert.equal(child.unrefCalled, true);
});

test('launchCodexApp refuses a non-codex-app spec without spawning', async () => {
  const fake = appSpawn(fakeAppServer('ok'));
  await assert.rejects(() => launchCodexApp(launchSpec('agy-headless', base, env, deps), { spawn: fake.spawn }),
    (err) => err instanceof LaunchError && err.code === 'BAD_ARG');
  assert.equal(fake.calls.length, 0);
});

test('launchCodexApp refuses a null turn acknowledgement', async () => {
  const child = fakeAppServer('null-turn');
  await assert.rejects(() => launchCodexApp(appSpec(), { spawn: appSpawn(child).spawn, timeoutMs: 2000 }),
    err => err.code === 'MALFORMED_REPLY');
});

test('launchCodexApp rejects a malformed reply with MALFORMED_REPLY and kills the child', async () => {
  const child = fakeAppServer('malformed');
  await assert.rejects(() => launchCodexApp(appSpec(), { spawn: appSpawn(child).spawn, timeoutMs: 2000 }),
    (err) => err instanceof LaunchError && err.code === 'MALFORMED_REPLY');
  assert.equal(child.killed, true);
});

test('launchCodexApp rejects a thread/start reply without a thread id with MALFORMED_REPLY', async () => {
  const child = fakeAppServer('no-thread-id');
  await assert.rejects(() => launchCodexApp(appSpec(), { spawn: appSpawn(child).spawn, timeoutMs: 2000 }),
    (err) => err instanceof LaunchError && err.code === 'MALFORMED_REPLY');
  assert.equal(child.killed, true);
});

test('launchCodexApp times out on a reply that never comes and kills the child', async () => {
  const child = fakeAppServer('silent');
  await assert.rejects(() => launchCodexApp(appSpec(), { spawn: appSpawn(child).spawn, timeoutMs: 50 }),
    (err) => err instanceof LaunchError && err.code === 'HANDSHAKE_TIMEOUT');
  assert.equal(child.killed, true, 'timed-out child is cleaned up');
});

test('launchCodexApp surfaces an error response as APP_ERROR and kills the child', async () => {
  const child = fakeAppServer('error');
  await assert.rejects(() => launchCodexApp(appSpec(), { spawn: appSpawn(child).spawn, timeoutMs: 2000 }),
    (err) => err instanceof LaunchError && err.code === 'APP_ERROR' && err.message.includes('thread refused'));
  assert.equal(child.killed, true);
});

test('launchCodexApp reports a child that exits before answering as CHILD_EXITED', async () => {
  const child = fakeAppServer('exit-early');
  await assert.rejects(() => launchCodexApp(appSpec(), { spawn: appSpawn(child).spawn, timeoutMs: 2000 }),
    (err) => err instanceof LaunchError && err.code === 'CHILD_EXITED');
  assert.equal(child.killed, true);
});

const NPM_CMD_SHIM = [
  '@ECHO off',
  'IF EXIST "%dp0%\\node.exe" (',
  '  SET "_prog=%dp0%\\node.exe"',
  ')',
  'endLocal & goto #_undefined_# 2>NUL || title %COMSPEC% & "%_prog%"  "%dp0%\\node_modules\\@openai\\codex\\bin\\codex.js" %*',
  '',
].join('\r\n');
const NPM_PS1_SHIM = [
  '#!/usr/bin/env pwsh',
  '$basedir=Split-Path $MyInvocation.MyCommand.Definition -Parent',
  '& "$basedir/node$exe"  "$basedir/node_modules/@openai/codex/bin/codex.js" $args',
  '',
].join('\n');
const WIN_PATH = 'C:\\Program Files\\Tool Dir;C:\\npm';
const WIN_ENV = { PATH: WIN_PATH, PATHEXT: '.COM;.EXE;.BAT;.CMD' };
const CODEX_ENTRY = 'C:\\npm\\node_modules\\@openai\\codex\\bin\\codex.js';
const CWD = 'C:\\proj';
const resolveWin = (fs, extra = {}) => resolveExecutable('codex', {
  env: WIN_ENV, platform: 'win32', cwd: CWD, avoid: ['C:\\wt'], ...fs, ...extra,
});

/** A fake filesystem for resolveExecutable: only the listed paths exist, and readFile returns their text. */
function execFs(files) {
  return {
    exists: (p) => Object.prototype.hasOwnProperty.call(files, p),
    readFile: (p) => files[p],
  };
}

test('resolveExecutable uses a real .exe on PATH directly and the result is absolute', () => {
  const r = resolveWin(execFs({ 'C:\\npm\\codex.exe': 'MZ' }));
  assert.deepEqual(r, { command: 'C:\\npm\\codex.exe', prefixArgs: [] });
  assert.ok(win32.isAbsolute(r.command));
});

test('resolveExecutable resolves a .cmd npm shim to node plus its JavaScript entry, never to the shim', () => {
  const r = resolveWin(execFs({ 'C:\\npm\\codex.cmd': NPM_CMD_SHIM, [CODEX_ENTRY]: '// entry' }));
  assert.deepEqual(r, { command: process.execPath, prefixArgs: [CODEX_ENTRY] });
});

test('resolveExecutable resolves a .ps1 npm shim the same way', () => {
  const r = resolveWin(execFs({ 'C:\\npm\\codex.ps1': NPM_PS1_SHIM, [CODEX_ENTRY]: '// entry' }));
  assert.deepEqual(r, { command: process.execPath, prefixArgs: [CODEX_ENTRY] });
});

test('resolveExecutable prefers .exe, then .cmd, then .ps1 within one PATH directory', () => {
  const r = resolveWin(execFs({
    'C:\\npm\\codex.ps1': NPM_PS1_SHIM,
    'C:\\npm\\codex.cmd': NPM_CMD_SHIM,
    [CODEX_ENTRY]: '// entry',
  }));
  assert.equal(r.command, process.execPath);
  assert.deepEqual(r.prefixArgs, [CODEX_ENTRY]);
});

test('resolveExecutable finds a shim in a PATH entry that contains spaces', () => {
  const entry = 'C:\\Program Files\\Tool Dir\\node_modules\\agy\\bin\\agy.js';
  const shim = NPM_CMD_SHIM.replace('@openai\\codex\\bin\\codex.js', 'agy\\bin\\agy.js');
  const r = resolveExecutable('agy', {
    env: WIN_ENV, platform: 'win32', cwd: CWD, avoid: [], ...execFs({ 'C:\\Program Files\\Tool Dir\\agy.cmd': shim, [entry]: '// entry' }),
  });
  assert.deepEqual(r, { command: process.execPath, prefixArgs: [entry] });
});

test('resolveExecutable skips empty, "." and relative PATH entries, so a codex.cmd there is never chosen', () => {
  const env = { PATH: ';.;relative\\dir;C:\\npm', PATHEXT: '.EXE;.CMD' };
  const planted = { '.\\codex.cmd': NPM_CMD_SHIM, 'relative\\dir\\codex.cmd': NPM_CMD_SHIM, 'C:\\npm\\codex.exe': 'MZ' };
  const r = resolveExecutable('codex', { env, platform: 'win32', cwd: CWD, avoid: [], ...execFs(planted) });
  assert.deepEqual(r, { command: 'C:\\npm\\codex.exe', prefixArgs: [] });
});

test('resolveExecutable never probes a relative PATH entry, even when a relative copy exists', () => {
  const present = new Set(['relative\\bin\\codex.exe', 'C:\\npm\\codex.exe']);
  const probes = [];
  const exists = (p) => {
    if (!win32.isAbsolute(p)) probes.push(p);
    return present.has(p);
  };
  const r = resolveExecutable('codex', {
    env: { PATH: 'relative\\bin;C:\\npm', PATHEXT: '.EXE' }, platform: 'win32', cwd: CWD, avoid: [], exists, readFile: () => '',
  });
  assert.deepEqual(probes, [], `relative paths were probed: ${probes.join(', ')}`);
  assert.deepEqual(r, { command: 'C:\\npm\\codex.exe', prefixArgs: [] });
});

test('resolveExecutable never chooses a codex planted inside the target worktree', () => {
  const planted = { 'C:\\wt\\codex.cmd': NPM_CMD_SHIM, [CODEX_ENTRY]: '// entry', 'C:\\npm\\codex.exe': 'MZ' };
  const env = { PATH: 'C:\\wt;C:\\npm', PATHEXT: '.EXE;.CMD' };
  const r = resolveExecutable('codex', { env, platform: 'win32', cwd: CWD, avoid: ['C:\\wt'], ...execFs(planted) });
  assert.deepEqual(r, { command: 'C:\\npm\\codex.exe', prefixArgs: [] });
});

test('resolveExecutable never chooses a codex planted inside the current working directory', () => {
  const planted = { 'C:\\proj\\bin\\codex.exe': 'MZ', 'C:\\npm\\codex.exe': 'MZ' };
  const env = { PATH: 'C:\\proj\\bin;C:\\npm', PATHEXT: '.EXE' };
  const r = resolveExecutable('codex', { env, platform: 'win32', cwd: 'C:\\proj', avoid: [], ...execFs(planted) });
  assert.equal(r.command, 'C:\\npm\\codex.exe');
});

test('resolveExecutable refuses when only a planted copy exists, and names what it skipped', () => {
  const env = { PATH: 'C:\\wt', PATHEXT: '.EXE' };
  let caught;
  try {
    resolveExecutable('codex', { env, platform: 'win32', cwd: CWD, avoid: ['C:\\wt'], ...execFs({ 'C:\\wt\\codex.exe': 'MZ' }) });
  } catch (err) { caught = err; }
  assert.ok(caught instanceof LaunchError);
  assert.equal(caught.code, 'EXECUTABLE_NOT_FOUND');
  assert.ok(caught.message.includes('skipped 1'), caught.message);
});

test('resolveExecutable on POSIX takes the first usable absolute PATH match as the command', () => {
  const r = resolveExecutable('codex', {
    env: { PATH: ':relative:/usr/local/bin' }, platform: 'linux', cwd: '/home/x/proj', avoid: [], ...execFs({ '/usr/local/bin/codex': '#!/bin/sh\n' }),
  });
  assert.deepEqual(r, { command: '/usr/local/bin/codex', prefixArgs: [] });
});

test('resolveExecutable refuses a shim whose JavaScript entry is missing with EXECUTABLE_UNRESOLVED', () => {
  assert.throws(() => resolveWin(execFs({ 'C:\\npm\\codex.cmd': NPM_CMD_SHIM })),
    (err) => err instanceof LaunchError && err.code === 'EXECUTABLE_UNRESOLVED');
});

test('resolveExecutable refuses a shim that names no JavaScript entry with EXECUTABLE_UNRESOLVED', () => {
  assert.throws(() => resolveWin(execFs({ 'C:\\npm\\codex.cmd': '@echo off\r\nrem nothing here\r\n' })),
    (err) => err instanceof LaunchError && err.code === 'EXECUTABLE_UNRESOLVED');
});
