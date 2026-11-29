import { test } from 'node:test';
import assert from 'node:assert/strict';
import { EventEmitter } from 'node:events';
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir, userInfo } from 'node:os';
import { join, resolve as resolvePath } from 'node:path';
import { PassThrough } from 'node:stream';
import { spawnSync } from 'node:child_process';
import {
  KINDS,
  LaunchError,
  formatOrchestratorRequest,
  kindForRosterLabel,
  launch,
  launchCodexApp,
  launchSpec,
  renderShellScript,
  resolveExecutable,
} from '../chat/launch_kinds.mjs';

// Launch lane for the aesop chat TUI: builds a spawn spec per worker kind from the roster and
// launches it. Nothing here starts a real worker: launch() and launchCodexApp() use fake spawns, and
// the generated visible-window script is run by bash against a node stub that records its argv.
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

const tuiLauncher = join(root, 'launch_tui.py');
writeFileSync(tuiLauncher, '# fixture stand-in for ~/scripts/launch_tui.py\n');

/** Node stub used as the resolved worker: records its argv and cwd into STUB_RECORD. */
const stubEntry = join(root, 'stub-worker.mjs');
writeFileSync(stubEntry, [
  "import { writeFileSync } from 'node:fs';",
  'writeFileSync(process.env.STUB_RECORD, JSON.stringify({ argv: process.argv.slice(2), cwd: process.cwd() }));',
  '',
].join('\n'));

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

const env = {
  WORKER_ROSTER_FILE: rosterFile,
  AESOP_STATE_ROOT: join(root, 'state'),
  AESOP_LAUNCH_TUI: tuiLauncher,
};
const base = { brief, worktree, title: 'chat-launch', timeout: '30m', settings };

/** Fake resolver: every command resolves to a marker path with no prefix args. */
const fakeResolve = (name) => ({ command: `R:${name}`, prefixArgs: [] });
const deps = { resolve: fakeResolve };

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

/** Classifies a spec by the route it takes; 'UNHANDLED' means no route. */
function classify(spec) {
  if (spec.via === 'orchestrator' && spec.request) return 'orchestrator';
  if (spec.route === 'codex-app') return 'codex-app';
  if (spec.route === 'visible' && spec.visible === true) return 'visible';
  if (spec.route === 'process' && typeof spec.command === 'string') return 'process';
  return 'UNHANDLED';
}

test('codex cli builds a process spec from the resolved executable and the roster invoke', () => {
  const spec = launchSpec('codex-cli', base, env, deps);
  assert.equal(Object.getPrototypeOf(spec), Object.prototype);
  assert.equal(spec.kind, 'codex-cli');
  assert.equal(spec.route, 'process');
  assert.equal(spec.command, 'R:codex');
  assert.equal(spec.args.length, 6);
  assert.deepEqual(spec.args.slice(0, 5), ['exec', '-s', 'workspace-write', '-C', worktree]);
  assert.equal(spec.cwd, worktree);
  assert.equal(spec.visible, false);
  assert.ok(spec.logFile.startsWith(join(root, 'state', 'launch-logs')));
});

test('a resolved JavaScript shim puts its entry before the roster arguments, with no shell', () => {
  const shim = { codex: { command: process.execPath, prefixArgs: [stubEntry] } };
  const spec = launchSpec('codex-cli', base, env, { resolve: (n) => shim[n] });
  assert.equal(spec.command, process.execPath);
  assert.equal(spec.args[0], stubEntry);
  assert.deepEqual(spec.args.slice(1, 5), ['exec', '-s', 'workspace-write', '-C']);
});

test('codex interactive is a visible spec: launch_tui.py runs a generated script that runs codex --yolo', () => {
  const spec = launchSpec('codex-interactive', base, env, deps);
  assert.equal(spec.route, 'visible');
  assert.equal(spec.visible, true);
  assert.equal(spec.command, 'R:python');
  assert.equal(spec.args[0], tuiLauncher);
  assert.equal(spec.args[1], '--script');
  assert.equal(spec.args[2], spec.scriptPath);
  assert.equal(spec.args[3], '--title');
  assert.equal(spec.args[4], base.title);
  assert.equal(spec.args.length, 5);
  assert.ok(spec.scriptPath.endsWith('.sh') && spec.logFile.endsWith('.log'));
  assert.deepEqual(spec.script.program, ['R:codex']);
  assert.equal(spec.script.args[0], '--yolo');
  assert.equal(spec.script.args[1], promptOf({ args: spec.script.args }));
  assert.equal(spec.script.cwd, worktree);
});

test('agy interactive is visible and defaults to gemini-4-carbon-high; a model override reaches the worker', () => {
  const spec = launchSpec('agy-interactive', base, env, deps);
  assert.equal(spec.route, 'visible');
  assert.deepEqual(spec.script.program, ['R:agy']);
  assert.deepEqual(spec.script.args, ['-i', promptOf({ args: spec.script.args }), '--model', 'gemini-4-carbon-high']);
  const other = launchSpec('agy-interactive', { ...base, model: 'gemini-other' }, env, deps);
  assert.deepEqual(other.script.args.slice(2), ['--model', 'gemini-other']);
});

test('agy headless builds -p with json output, print-timeout and the settings allow-list', () => {
  const spec = launchSpec('agy-headless', base, env, deps);
  assert.equal(spec.route, 'process');
  assert.equal(spec.command, 'R:agy');
  assert.deepEqual(spec.args, [
    '-p', promptOf(spec), '--output-format', 'json', '--print-timeout', '30m', '--settings', settings,
  ]);
  assert.equal(spec.visible, false);
  assert.equal(spec.cwd, worktree);
});

test('codex app headless is a codex-app spec: app-server over stdio plus the pointer prompt for the driver', () => {
  const spec = launchSpec('codex-app-headless', base, env, deps);
  assert.equal(spec.route, 'codex-app');
  assert.equal(spec.command, 'R:codex');
  assert.deepEqual(spec.args, ['app-server', '--listen', 'stdio://']);
  assert.ok(spec.prompt.includes(brief) && !spec.prompt.includes('\n'));
});

test('codex cli through the runner and haiku are orchestrator requests with a well-formed request object', () => {
  for (const kind of ['codex-cli-runner', 'haiku']) {
    const spec = launchSpec(kind, base, env, deps);
    assert.equal(spec.via, 'orchestrator', kind);
    assert.deepEqual(spec.request, { kind, brief, worktree, title: base.title }, kind);
    assert.equal('command' in spec, false, `${kind}: must not invent a command`);
  }
});

test('the brief is a pointer line: the brief body is never inlined into any argument or request', () => {
  for (const kind of KINDS) {
    const spec = launchSpec(kind, base, env, deps);
    assert.ok(!JSON.stringify(spec).includes(BRIEF_BODY), `${kind}: brief body inlined`);
    const prompt = spec.args ? promptOf(spec) : undefined;
    if (prompt !== undefined) assert.ok(!prompt.includes('\n') && !prompt.includes('\r'), `${kind}: one line`);
  }
});

test('KINDS lists exactly the seven roster kinds', () => {
  assert.deepEqual([...KINDS].sort(), [
    'agy-headless', 'agy-interactive', 'codex-app-headless', 'codex-cli', 'codex-cli-runner',
    'codex-interactive', 'haiku',
  ]);
});

test('every kind on the roster is handled by exactly one route', () => {
  // The live roster (WORKER_ROSTER_FILE or the home roster) is parsed when it exists, and must list exactly
  // the kinds this test knows: a roster row added later fails here until it has a route and is added below.
  // CI has no live roster, so the test then iterates its own list of the seven rows.
  const liveRoster = process.env.WORKER_ROSTER_FILE || join(userInfo().homedir, '.claude', 'docs', 'worker-roster.md');
  const labels = existsSync(liveRoster)
    ? readFileSync(liveRoster, 'utf8').split(/\r?\n/)
      .filter((line) => line.startsWith('|'))
      .map((line) => line.split('|')[1].trim())
      .filter((cell) => cell !== 'kind' && !cell.startsWith('---'))
    : LABELS;
  assert.deepEqual([...labels].sort(), [...LABELS].sort(), `roster ${liveRoster} lists kinds this test does not cover`);
  const realEnv = { ...env, WORKER_ROSTER_FILE: existsSync(liveRoster) ? liveRoster : rosterFile };
  for (const label of labels) {
    const kind = kindForRosterLabel(label);
    const spec = launchSpec(kind, base, realEnv, deps);
    assert.notEqual(classify(spec), 'UNHANDLED', `roster row "${label}" (${kind}) has no route`);
    assert.equal(spec.unsupported, undefined, `${kind}: unsupported is not a route`);
  }
});

test('a roster label with no kind handler is refused with UNHANDLED_ROSTER_KIND', () => {
  assertRefused(() => kindForRosterLabel('claude code agent'), 'UNHANDLED_ROSTER_KIND');
});

test('an unknown kind is refused with UNKNOWN_KIND', () => {
  assertRefused(() => launchSpec('claude-code', base, env, deps), 'UNKNOWN_KIND');
});

test('a missing or nonexistent or directory brief is refused with BRIEF_MISSING', () => {
  assertRefused(() => launchSpec('codex-cli', { ...base, brief: join(root, 'nope.md') }, env, deps), 'BRIEF_MISSING');
  assertRefused(() => launchSpec('codex-cli', { ...base, brief: briefDir }, env, deps), 'BRIEF_MISSING');
  assertRefused(() => launchSpec('codex-cli', { ...base, brief: undefined }, env, deps), 'BAD_ARG');
});

test('a worktree that is the primary checkout is refused with WORKTREE_PRIMARY', () => {
  assertRefused(() => launchSpec('codex-cli', { ...base, worktree: primary }, env, deps), 'WORKTREE_PRIMARY');
});

test('a directory that is not a linked worktree is refused, and a nonexistent one too', () => {
  const plain = join(root, 'aesop-wt-plain');
  mkdirSync(plain);
  assertRefused(() => launchSpec('codex-cli', { ...base, worktree: plain }, env, deps), 'WORKTREE_NOT_WORKTREE');
  assertRefused(() => launchSpec('codex-cli', { ...base, worktree: join(root, 'aesop-wt-missing') }, env, deps), 'WORKTREE_MISSING');
});

test('worktree names containing ilure or task-f are refused with WORKTREE_NAME', () => {
  const failure = makeWorktree(join(root, 'aesop-wt-Failure-retry'));
  const taskF = makeWorktree(join(root, 'aesop-wt-task-f-9'));
  assertRefused(() => launchSpec('codex-cli', { ...base, worktree: failure }, env, deps), 'WORKTREE_NAME');
  assertRefused(() => launchSpec('codex-cli', { ...base, worktree: taskF }, env, deps), 'WORKTREE_NAME');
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
  const noCodexCli = writeRoster('roster-no-codex-cli.md', LABELS.filter((l) => l !== 'codex cli'));
  // 'codex cli (launched through agent)' is a different row and must not satisfy 'codex cli'.
  assertRefused(() => launchSpec('codex-cli', base, { ...env, WORKER_ROSTER_FILE: noCodexCli }, deps), 'ROSTER_KIND_MISSING');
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
  assert.equal(cli.args.length, 6);
  assert.equal(cli.args[4], hostileWt);
  assert.ok(cli.args[5].includes(hostileBrief));

  const agy = launchSpec('agy-headless', hostile, env, deps);
  assert.equal(agy.args.length, 8);
  assert.ok(agy.args[1].includes(hostileBrief));
  assert.equal(agy.args[7], settings);

  const fake = fakeSpawn();
  launch(cli, { spawn: fake.spawn });
  assert.deepEqual(fake.calls[0].args, cli.args);
  assert.equal(fake.calls[0].opts.shell, false);

  const orch = launchSpec('haiku', { ...hostile, title }, env, deps);
  assert.equal(orch.request.title, title);
  assert.equal(orch.request.brief, hostileBrief);
});

test('the generated visible script passes hostile brief, worktree and title through bash as literal argv', () => {
  const hostileDir = join(root, 'vis ; & $(echo PWNED) `x` \'q\'');
  mkdirSync(hostileDir, { recursive: true });
  const hostileBrief = join(hostileDir, 'brief ; & $(echo PWNED) `x`.md');
  writeFileSync(hostileBrief, 'body\n');
  const hostileWt = makeWorktree(join(hostileDir, 'wt ; & $(echo PWNED) `x` \'q\''));
  const title = 'chat "quoted" | pipe ; $(boom) `tick` \'single\'';
  const shim = { codex: { command: process.execPath, prefixArgs: [stubEntry] } };
  const spec = launchSpec('codex-interactive', { brief: hostileBrief, worktree: hostileWt, title }, env,
    { resolve: (n) => shim[n] ?? fakeResolve(n) });

  const fake = fakeSpawn();
  launch(spec, { spawn: fake.spawn });
  assert.ok(existsSync(spec.scriptPath), 'launch writes the generated script before spawning');
  assert.ok(readFileSync(spec.scriptPath, 'utf8').startsWith('#!/usr/bin/env bash\n'));
  assert.equal(fake.calls[0].command, 'R:python');

  const record = join(root, 'stub-record.json');
  const run = spawnSync('bash', [spec.scriptPath], {
    encoding: 'utf8',
    env: { ...process.env, STUB_RECORD: record },
  });
  assert.equal(run.status, 0, `script exited ${run.status}: ${run.stderr}`);
  const seen = JSON.parse(readFileSync(record, 'utf8'));
  const prompt = `Worker "${title}": read your brief at ${hostileBrief} and carry it out.`;
  assert.deepEqual(seen.argv, ['--yolo', prompt]);
  assert.equal(resolvePath(seen.cwd), resolvePath(hostileWt));
});

test('renderShellScript quotes every argument for bash and normalises only the program and cwd paths', () => {
  const text = renderShellScript({
    program: ['C:\\Program Files\\nodejs\\node.exe', 'C:\\npm\\x.js'],
    args: ["it's", '$(boom)', 'a "b" | c'],
    cwd: 'C:\\Users\\Mattt\\wt one',
  });
  assert.equal(text, [
    '#!/usr/bin/env bash',
    "cd -- 'C:/Users/Mattt/wt one' || exit 1",
    "exec 'C:/Program Files/nodejs/node.exe' 'C:/npm/x.js' 'it'\\''s' '$(boom)' 'a \"b\" | c'",
    '',
  ].join('\n'));
});

test('launch starts a process spec detached through the injected spawn and returns synchronously', () => {
  const spec = launchSpec('codex-cli', base, env, deps);
  const fake = fakeSpawn({ pid: 4242 });
  const result = launch(spec, { spawn: fake.spawn });
  assert.notEqual(typeof result.then, 'function', 'launch must not return a promise');
  assert.equal(result.pid, 4242);
  assert.equal(result.logFile, spec.logFile);
  assert.equal(result.kind, 'codex-cli');
  assert.ok(!Number.isNaN(Date.parse(result.startedAt)));
  assert.equal(fake.calls.length, 1);
  const { command, args, opts } = fake.calls[0];
  assert.equal(command, 'R:codex');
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
  launch(launchSpec('agy-headless', base, env, deps), { spawn: fake.spawn });
  assert.ok(!fake.listeners.includes('exit') && !fake.listeners.includes('close'));
});

test('launch refuses codex-app and orchestrator specs: they never spawn as a plain process', () => {
  const fake = fakeSpawn();
  assertRefused(() => launch(launchSpec('codex-app-headless', base, env, deps), { spawn: fake.spawn }), 'USE_DRIVER');
  assertRefused(() => launch(launchSpec('haiku', base, env, deps), { spawn: fake.spawn }), 'NOT_A_PROCESS');
  assert.equal(fake.calls.length, 0);
});

test('launch reports SPAWN_FAILED when spawn throws or returns no pid', () => {
  const spec = launchSpec('codex-cli', base, env, deps);
  assertRefused(() => launch(spec, { spawn: fakeSpawn({ throws: new Error('ENOENT') }).spawn }), 'SPAWN_FAILED');
  // null, not undefined: a destructuring default would turn undefined back into pid 4242.
  assertRefused(() => launch(spec, { spawn: fakeSpawn({ pid: null }).spawn }), 'SPAWN_FAILED');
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

test('launchCodexApp runs initialize, initialized, thread/start, turn/start and returns the thread id', async () => {
  const child = fakeAppServer('ok');
  const fake = appSpawn(child);
  const spec = appSpec();
  const result = await launchCodexApp(spec, { spawn: fake.spawn, timeoutMs: 2000 });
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

/** A fake filesystem: only the listed absolute paths exist, and readFile returns their text. */
function fakeFs(files) {
  return {
    exists: (p) => Object.prototype.hasOwnProperty.call(files, p),
    readFile: (p) => files[p],
  };
}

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
const WIN_ENV = { PATH: 'C:\\Program Files\\Tool Dir;C:\\npm', PATHEXT: '.COM;.EXE;.BAT;.CMD' };
const CODEX_ENTRY = 'C:\\npm\\node_modules\\@openai\\codex\\bin\\codex.js';

test('resolveExecutable uses a real .exe on PATH directly', () => {
  const fs = fakeFs({ 'C:\\npm\\codex.exe': 'MZ' });
  assert.deepEqual(resolveExecutable('codex', { env: WIN_ENV, platform: 'win32', ...fs }),
    { command: 'C:\\npm\\codex.exe', prefixArgs: [] });
});

test('resolveExecutable resolves a .cmd npm shim to node plus its JavaScript entry, never to the shim', () => {
  const fs = fakeFs({ 'C:\\npm\\codex.cmd': NPM_CMD_SHIM, [CODEX_ENTRY]: '// entry' });
  assert.deepEqual(resolveExecutable('codex', { env: WIN_ENV, platform: 'win32', ...fs }),
    { command: process.execPath, prefixArgs: [CODEX_ENTRY] });
});

test('resolveExecutable resolves a .ps1 npm shim the same way', () => {
  const fs = fakeFs({ 'C:\\npm\\codex.ps1': NPM_PS1_SHIM, [CODEX_ENTRY]: '// entry' });
  assert.deepEqual(resolveExecutable('codex', { env: WIN_ENV, platform: 'win32', ...fs }),
    { command: process.execPath, prefixArgs: [CODEX_ENTRY] });
});

test('resolveExecutable prefers .exe, then .cmd, then .ps1 within one PATH directory', () => {
  const fs = fakeFs({
    'C:\\npm\\codex.ps1': NPM_PS1_SHIM,
    'C:\\npm\\codex.cmd': NPM_CMD_SHIM,
    [CODEX_ENTRY]: '// entry',
  });
  const r = resolveExecutable('codex', { env: WIN_ENV, platform: 'win32', ...fs });
  assert.equal(r.command, process.execPath);
  assert.deepEqual(r.prefixArgs, [CODEX_ENTRY]);
});

test('resolveExecutable finds a shim in a PATH entry that contains spaces', () => {
  const entry = 'C:\\Program Files\\Tool Dir\\node_modules\\agy\\bin\\agy.js';
  const shim = NPM_CMD_SHIM.replace('@openai\\codex\\bin\\codex.js', 'agy\\bin\\agy.js');
  const fs = fakeFs({ 'C:\\Program Files\\Tool Dir\\agy.cmd': shim, [entry]: '// entry' });
  assert.deepEqual(resolveExecutable('agy', { env: WIN_ENV, platform: 'win32', ...fs }),
    { command: process.execPath, prefixArgs: [entry] });
});

test('resolveExecutable refuses with EXECUTABLE_NOT_FOUND and names what it searched', () => {
  const fs = fakeFs({});
  let caught;
  try { resolveExecutable('codex', { env: WIN_ENV, platform: 'win32', ...fs }); } catch (err) { caught = err; }
  assert.ok(caught instanceof LaunchError);
  assert.equal(caught.code, 'EXECUTABLE_NOT_FOUND');
  assert.ok(caught.message.includes('C:\\Program Files\\Tool Dir'), caught.message);
  assert.ok(caught.message.includes('C:\\npm'), caught.message);
  assert.ok(caught.message.includes('codex.cmd') && caught.message.includes('codex.exe'), caught.message);
});

test('resolveExecutable refuses a shim whose JavaScript entry is missing with EXECUTABLE_UNRESOLVED', () => {
  const fs = fakeFs({ 'C:\\npm\\codex.cmd': NPM_CMD_SHIM });
  assert.throws(() => resolveExecutable('codex', { env: WIN_ENV, platform: 'win32', ...fs }),
    (err) => err instanceof LaunchError && err.code === 'EXECUTABLE_UNRESOLVED');
});

test('resolveExecutable on POSIX takes the bare name found on PATH as the command', () => {
  const fs = fakeFs({ '/usr/local/bin/codex': '#!/bin/sh\n' });
  assert.deepEqual(resolveExecutable('codex', { env: { PATH: '/usr/local/bin' }, platform: 'linux', ...fs }),
    { command: '/usr/local/bin/codex', prefixArgs: [] });
});
