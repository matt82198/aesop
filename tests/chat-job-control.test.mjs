import { test } from 'node:test';
import assert from 'node:assert/strict';
import { spawn, spawnSync } from 'node:child_process';
import { appendFileSync, existsSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

// Job control for workers the chat TUI launched: registry, status, watch, follow-up, stop.
// Every process probe, kill and sender is injected or pointed at a stub. No test kills a process
// other than a child this file spawned itself. Node built-ins only.
// Run: node --import ./tests/helpers/isolated-env.mjs --test --test-force-exit tests/chat-job-control.test.mjs

const root = join(dirname(fileURLToPath(import.meta.url)), '..');
const modUrl = pathToFileURL(join(root, 'chat', 'job_control.mjs')).href;
const load = () => import(modUrl);

const dirs = [];
const tmp = () => {
  const d = mkdtempSync(join(tmpdir(), 'aesop-job-control-'));
  dirs.push(d);
  return d;
};
process.on('exit', () => {
  for (const d of dirs) {
    try { rmSync(d, { recursive: true, force: true }); } catch { /* best effort */ }
  }
});

/** A probe that says the pid is alive with the given start fingerprint. */
const alive = (fingerprint) => () => ({ alive: true, fingerprint });
const dead = () => ({ alive: false, fingerprint: null });

/** Spawns a long-lived child this test owns. */
function spawnSleeper() {
  return spawn(process.execPath, ['-e', 'setTimeout(() => {}, 60000)'], { stdio: 'ignore', windowsHide: true });
}
const exited = (child) => new Promise((resolve) => child.once('exit', resolve));

/** Writes a stub sender that prints its argv as JSON and, when the last arg is a file, that file's text. */
function writeStub(name) {
  const f = join(tmp(), name);
  writeFileSync(f, [
    "import { readFileSync, existsSync } from 'node:fs';",
    'const argv = process.argv.slice(2);',
    'const last = argv[argv.length - 1];',
    "const fileText = last && existsSync(last) ? readFileSync(last, 'utf8') : null;",
    "process.stdout.write(JSON.stringify({ argv, fileText }));",
    '',
  ].join('\n'));
  return f;
}

test('register appends one JSON line per job and list/get read it back', async () => {
  const jc = await load();
  const file = join(tmp(), 'jobs.jsonl');
  const job = jc.register(
    { pid: 4242, kind: 'codex-app', logFile: join(tmp(), 'a.log'), startedAt: 1700000000000, title: 'refactor', threadId: 'thr-1' },
    { file, probe: alive('fp-A') },
  );
  assert.equal(typeof job.id, 'string');
  assert.equal(job.startFingerprint, 'fp-A');
  const lines = readFileSync(file, 'utf8').trimEnd().split('\n');
  assert.equal(lines.length, 1);
  assert.equal(JSON.parse(lines[0]).pid, 4242);
  assert.equal(jc.get(job.id, { file }).threadId, 'thr-1');
  assert.equal(jc.list({ file }).length, 1);
  assert.equal(jc.get('no-such-id', { file }), undefined);
});

test('register refuses pid 0, pid 1 and non-integer pids', async () => {
  const jc = await load();
  const file = join(tmp(), 'jobs.jsonl');
  for (const pid of [0, 1, -5, 1.5, '4242']) {
    assert.throws(() => jc.register({ pid, kind: 'agy', logFile: 'x', startedAt: 1, title: 't' }, { file, probe: alive('f') }));
  }
  assert.equal(existsSync(file), false);
});

test('two processes appending at once leave every line intact and unique', async () => {
  const jc = await load();
  const file = join(tmp(), 'jobs.jsonl');
  const modSource = pathToFileURL(join(root, 'chat', 'job_control.mjs')).href;
  const writerCode = [
    `const { register } = await import(${JSON.stringify(modSource)});`,
    'const probe = () => ({ alive: true, fingerprint: "fp" });',
    'for (let i = 0; i < 150; i += 1) {',
    `  register({ pid: 4242, kind: 'agy', logFile: 'x.log', startedAt: i, title: 'w' + i }, { file: ${JSON.stringify(file)}, probe });`,
    '}',
  ].join('\n');
  const runWriter = () => new Promise((resolve, reject) => {
    const child = spawn(process.execPath, ['--input-type=module', '-e', writerCode], { stdio: 'ignore', windowsHide: true });
    child.once('error', reject);
    child.once('exit', (code) => resolve(code));
  });
  const codes = await Promise.all([runWriter(), runWriter()]);
  assert.deepEqual(codes, [0, 0]);
  const lines = readFileSync(file, 'utf8').trimEnd().split('\n');
  assert.equal(lines.length, 300);
  const parsed = lines.map((l) => JSON.parse(l));
  assert.equal(new Set(parsed.map((r) => r.id)).size, 300);
  assert.equal(jc.list({ file }).length, 300);
});

test('list skips a torn or malformed line instead of failing', async () => {
  const jc = await load();
  const file = join(tmp(), 'jobs.jsonl');
  jc.register({ pid: 4242, kind: 'agy', logFile: 'x', startedAt: 1, title: 'ok' }, { file, probe: alive('f') });
  appendFileSync(file, '{"type":"job","id":"half');
  appendFileSync(file, '\nnot json at all\n');
  assert.equal(jc.list({ file }).length, 1);
});

test('status: live pid with the recorded start fingerprint is RUNNING', async () => {
  const jc = await load();
  const file = join(tmp(), 'jobs.jsonl');
  const job = jc.register({ pid: 4242, kind: 'agy', logFile: 'x', startedAt: 1, title: 't' }, { file, probe: alive('fp-A') });
  assert.equal(jc.status(job, { probe: alive('fp-A') }), 'RUNNING');
});

test('status: dead pid is EXITED', async () => {
  const jc = await load();
  const file = join(tmp(), 'jobs.jsonl');
  const job = jc.register({ pid: 4242, kind: 'agy', logFile: 'x', startedAt: 1, title: 't' }, { file, probe: alive('fp-A') });
  assert.equal(jc.status(job, { probe: dead }), 'EXITED');
});

test('status: a live pid that is a different process (pid reuse) is UNKNOWN, never RUNNING', async () => {
  const jc = await load();
  const file = join(tmp(), 'jobs.jsonl');
  const job = jc.register({ pid: 4242, kind: 'agy', logFile: 'x', startedAt: 1, title: 't' }, { file, probe: alive('fp-A') });
  assert.equal(jc.status(job, { probe: alive('fp-OTHER') }), 'UNKNOWN');
});

test('status: a probe that cannot answer is UNKNOWN', async () => {
  const jc = await load();
  const file = join(tmp(), 'jobs.jsonl');
  const job = jc.register({ pid: 4242, kind: 'agy', logFile: 'x', startedAt: 1, title: 't' }, { file, probe: alive('fp-A') });
  assert.equal(jc.status(job, { probe: () => ({ alive: null, fingerprint: null }) }), 'UNKNOWN');
});

test('status: a job registered without a fingerprint is UNKNOWN even when its pid is alive', async () => {
  const jc = await load();
  const file = join(tmp(), 'jobs.jsonl');
  const job = jc.register({ pid: 4242, kind: 'agy', logFile: 'x', startedAt: 1, title: 't' }, { file, probe: () => ({ alive: null, fingerprint: null }) });
  assert.equal(job.startFingerprint, null);
  assert.equal(jc.status(job, { probe: alive('anything') }), 'UNKNOWN');
});

test('status with the default probe: own child is RUNNING, then EXITED once it is gone', async () => {
  const jc = await load();
  const file = join(tmp(), 'jobs.jsonl');
  const child = spawnSleeper();
  try {
    const job = jc.register({ pid: child.pid, kind: 'agy', logFile: 'x', startedAt: 1, title: 'sleeper' }, { file });
    assert.equal(jc.status(job), 'RUNNING');
    child.kill();
    await exited(child);
    assert.equal(jc.status(job), 'EXITED');
  } finally {
    if (child.exitCode === null && child.signalCode === null) child.kill();
  }
});

test('watch: a missing log file is an explicit MISSING state, not an empty string', async () => {
  const jc = await load();
  const job = { id: 'j1', pid: 4242, logFile: join(tmp(), 'never-written.log') };
  const r = jc.watch(job, { from: 0 });
  assert.equal(r.state, 'MISSING');
  assert.equal(r.next, 0);
  assert.equal(r.text, undefined);
});

test('watch: returns bytes since the offset and the next offset, so polling advances', async () => {
  const jc = await load();
  const logFile = join(tmp(), 'job.log');
  writeFileSync(logFile, 'first line\n');
  const job = { id: 'j1', pid: 4242, logFile };
  const a = jc.watch(job, { from: 0 });
  assert.deepEqual([a.state, a.text, a.next], ['OK', 'first line\n', 11]);
  appendFileSync(logFile, 'second\n');
  const b = jc.watch(job, { from: a.next });
  assert.deepEqual([b.state, b.text, b.next], ['OK', 'second\n', 18]);
  const c = jc.watch(job, { from: b.next });
  assert.deepEqual([c.state, c.text, c.next], ['OK', '', 18]);
});

test('watch: an offset past the end (file truncated or replaced) restarts at 0 and says so', async () => {
  const jc = await load();
  const logFile = join(tmp(), 'job.log');
  writeFileSync(logFile, 'new\n');
  const r = jc.watch({ id: 'j1', pid: 4242, logFile }, { from: 500 });
  assert.equal(r.reset, true);
  assert.deepEqual([r.text, r.next], ['new\n', 4]);
});

test('watch: never splits a UTF-8 character across two polls', async () => {
  const jc = await load();
  const logFile = join(tmp(), 'job.log');
  writeFileSync(logFile, Buffer.from([0x61, 0xc3, 0xa9]));
  const job = { id: 'j1', pid: 4242, logFile };
  const first = jc.watch(job, { from: 0, maxBytes: 2 });
  assert.deepEqual([first.text, first.next], ['a', 1]);
  const second = jc.watch(job, { from: first.next });
  assert.deepEqual([second.text, second.next], ['é', 3]);
});

test('followUp: codex-app runs codex_send.py with an argv array; tricky text arrives as one literal argument', async () => {
  const jc = await load();
  const stub = writeStub('codex-stub.mjs');
  const tricky = 'say "hi"\nthen `rm -rf x` ; $(whoami) | cat \'q\' && echo é';
  const job = { id: 'j1', pid: 4242, kind: 'codex-app', threadId: 'thr-1' };
  const plan = jc.followUp(job, tricky, { env: { AESOP_PEER_PYTHON: process.execPath, AESOP_PEER_CODEX_SEND: stub } });
  assert.equal(plan.unsupported, undefined);
  assert.equal(plan.command, process.execPath);
  assert.ok(Array.isArray(plan.args));
  const run = spawnSync(plan.command, plan.args, { encoding: 'utf8' });
  assert.equal(run.status, 0);
  const seen = JSON.parse(run.stdout);
  assert.deepEqual(seen.argv, ['--thread', 'thr-1', '--message', tricky]);
});

test('followUp: agy runs console_send.py send <pid> <file>; the message file carries the text exactly', async () => {
  const jc = await load();
  const stub = writeStub('agy-stub.mjs');
  const job = { id: 'j2', pid: 77648, kind: 'agy' };
  const text = 'run tests; then `ls` $(date) | wc';
  const messagePath = join(tmp(), 'msg.txt');
  const plan = jc.followUp(job, text, { env: { AESOP_PEER_PYTHON: process.execPath, AESOP_PEER_CONSOLE_SEND: stub }, messagePath });
  assert.equal(plan.unsupported, undefined);
  assert.equal(plan.refused, undefined);
  assert.deepEqual(plan.args.slice(1), ['send', '77648', messagePath]);
  writeFileSync(plan.message.path, plan.message.content);
  const run = spawnSync(plan.command, plan.args, { encoding: 'utf8' });
  assert.equal(run.status, 0);
  assert.equal(JSON.parse(run.stdout).fileText, text);
});

test('followUp: agy refuses multi-line and non-ASCII text (console_send takes one printable ASCII line)', async () => {
  const jc = await load();
  const job = { id: 'j2', pid: 77648, kind: 'agy' };
  for (const text of ['line one\nline two', 'line one\r\nline two', 'café']) {
    const plan = jc.followUp(job, text, { env: {} });
    assert.equal(plan.refused, true);
    assert.equal(plan.command, undefined);
    assert.match(plan.reason, /one printable ASCII line/);
  }
});

test('followUp: a headless one-shot codex worker has no follow-up channel and says so', async () => {
  const jc = await load();
  const plan = jc.followUp({ id: 'j3', pid: 9, kind: 'codex-exec' }, 'hello', { env: {} });
  assert.equal(plan.unsupported, true);
  assert.equal(plan.command, undefined);
  assert.match(plan.reason, /headless one-shot/);
});

test('followUp: an unknown kind is unsupported, never guessed; empty text is refused', async () => {
  const jc = await load();
  const unknown = jc.followUp({ id: 'j4', pid: 9, kind: 'mystery' }, 'hi', { env: {} });
  assert.equal(unknown.unsupported, true);
  const empty = jc.followUp({ id: 'j5', pid: 9, kind: 'codex-app', threadId: 't' }, '   ', { env: {} });
  assert.equal(empty.refused, true);
});

test('stop refuses a job that is not in the registry and never kills', async () => {
  const jc = await load();
  const file = join(tmp(), 'jobs.jsonl');
  const kills = [];
  const forged = { id: 'not-registered', pid: 4242 };
  const r = jc.stop(forged, { file, probe: alive('fp'), kill: (pid, o) => kills.push([pid, o]) });
  assert.equal(r.stopped, false);
  assert.match(r.reason, /not registered/);
  assert.equal(kills.length, 0);
});

test('stop refuses pid 0, pid 1 and the TUI own pid, and never kills them', async () => {
  const jc = await load();
  const file = join(tmp(), 'jobs.jsonl');
  const kills = [];
  const selfPid = 4242;
  const job = jc.register({ pid: selfPid, kind: 'agy', logFile: 'x', startedAt: 1, title: 'self' }, { file, probe: alive('fp') });
  const r = jc.stop(job, { file, probe: alive('fp'), selfPid, kill: (pid) => kills.push(pid) });
  assert.equal(r.stopped, false);
  assert.match(r.reason, /TUI's own pid/);
  const forgedZero = { id: job.id, pid: 0 };
  const forgedOne = { id: job.id, pid: 1 };
  for (const f of [forgedZero, forgedOne]) {
    const refused = jc.stop(f, { file, probe: alive('fp'), selfPid, kill: (pid) => kills.push(pid) });
    assert.equal(refused.stopped, false);
    assert.match(refused.reason, /does not match the registered pid/);
  }
  assert.equal(kills.length, 0);
});

test('stop refuses a job whose pid now belongs to a different process (pid reuse)', async () => {
  const jc = await load();
  const file = join(tmp(), 'jobs.jsonl');
  const kills = [];
  const job = jc.register({ pid: 4242, kind: 'agy', logFile: 'x', startedAt: 1, title: 't' }, { file, probe: alive('fp-A') });
  const r = jc.stop(job, { file, probe: alive('fp-OTHER'), selfPid: 1234, kill: (pid) => kills.push(pid) });
  assert.equal(r.stopped, false);
  assert.match(r.reason, /UNKNOWN/);
  assert.equal(kills.length, 0);
});

test('stop refuses a job that already EXITED', async () => {
  const jc = await load();
  const file = join(tmp(), 'jobs.jsonl');
  const kills = [];
  const job = jc.register({ pid: 4242, kind: 'agy', logFile: 'x', startedAt: 1, title: 't' }, { file, probe: alive('fp') });
  const r = jc.stop(job, { file, probe: dead, selfPid: 1234, kill: (pid) => kills.push(pid) });
  assert.equal(r.stopped, false);
  assert.match(r.reason, /EXITED/);
  assert.equal(kills.length, 0);
});

test('stop of a RUNNING job calls kill once with the pid and tree, and records the stop', async () => {
  const jc = await load();
  const file = join(tmp(), 'jobs.jsonl');
  const kills = [];
  const job = jc.register({ pid: 4242, kind: 'agy', logFile: 'x', startedAt: 1, title: 't' }, { file, probe: alive('fp') });
  const r = jc.stop(job, { file, probe: alive('fp'), selfPid: 1234, now: () => 999, kill: (pid, o) => kills.push([pid, o]) });
  assert.equal(r.stopped, true);
  assert.deepEqual(kills, [[4242, { tree: true }]]);
  const after = jc.get(job.id, { file });
  assert.equal(after.stoppedAt, 999);
  assert.equal(after.stopOk, true);
});

test('a failing kill is reported and recorded as not stopped', async () => {
  const jc = await load();
  const file = join(tmp(), 'jobs.jsonl');
  const job = jc.register({ pid: 4242, kind: 'agy', logFile: 'x', startedAt: 1, title: 't' }, { file, probe: alive('fp') });
  const r = jc.stop(job, { file, probe: alive('fp'), selfPid: 1234, now: () => 5, kill: () => { throw new Error('access denied'); } });
  assert.equal(r.stopped, false);
  assert.match(r.reason, /access denied/);
  assert.equal(jc.get(job.id, { file }).stopOk, false);
});

test('stop with the default kill stops a child this test spawned, tree included, and records it', async () => {
  const jc = await load();
  const file = join(tmp(), 'jobs.jsonl');
  const child = spawnSleeper();
  try {
    const job = jc.register({ pid: child.pid, kind: 'agy', logFile: 'x', startedAt: 1, title: 'sleeper' }, { file });
    const r = jc.stop(job, { file });
    assert.equal(r.stopped, true);
    await exited(child);
    assert.equal(jc.status(job), 'EXITED');
    assert.equal(jc.get(job.id, { file }).stopOk, true);
  } finally {
    if (child.exitCode === null && child.signalCode === null) child.kill();
  }
});
