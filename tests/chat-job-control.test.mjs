import { test } from 'node:test';
import assert from 'node:assert/strict';
import { spawn, spawnSync } from 'node:child_process';
import { appendFileSync, existsSync, mkdtempSync, readFileSync, renameSync, rmSync, writeFileSync } from 'node:fs';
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

/** Batch probe built from a per-pid answer: probeAll(pids) -> Map(pid -> answer). */
const batch = (fn) => async (pids) => new Map(pids.map((p) => [p, fn(p)]));
const alive = (fingerprint) => () => ({ alive: true, fingerprint });
const dead = () => ({ alive: false, fingerprint: null });
const unknown = () => ({ alive: null, fingerprint: null });
const ALIVE_FP = batch(alive('fp'));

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
    'process.stdout.write(JSON.stringify({ argv, fileText }));',
    '',
  ].join('\n'));
  return f;
}

/** Registers a job under a probe that reports its pid alive with fingerprint 'fp'. */
async function registerRunning(jc, file, extra = {}) {
  return jc.register({ pid: 4242, kind: 'agy', logFile: 'x', startedAt: 1, title: 't', ...extra }, { file, probeAll: ALIVE_FP });
}

test('register appends one JSON line per job and list/get read it back', async () => {
  const jc = await load();
  const file = join(tmp(), 'jobs.jsonl');
  const job = await jc.register(
    { pid: 4242, kind: 'codex-app', logFile: join(tmp(), 'a.log'), startedAt: 1700000000000, title: 'refactor', threadId: 'thr-1' },
    { file, probeAll: batch(alive('fp-A')) },
  );
  assert.equal(typeof job.id, 'string');
  assert.equal(job.startFingerprint, 'fp-A');
  const lines = readFileSync(file, 'utf8').trimEnd().split('\n');
  assert.equal(lines.length, 1);
  assert.equal(JSON.parse(lines[0]).pid, 4242);
  assert.equal(jc.get(job.id, { file }).threadId, 'thr-1');
  assert.equal(jc.list({ file }).jobs.length, 1);
  assert.equal(jc.get('no-such-id', { file }), undefined);
});

test('register refuses pid 0, pid 1 and non-integer pids', async () => {
  const jc = await load();
  const file = join(tmp(), 'jobs.jsonl');
  for (const pid of [0, 1, -5, 1.5, '4242']) {
    await assert.rejects(jc.register({ pid, kind: 'agy', logFile: 'x', startedAt: 1, title: 't' }, { file, probeAll: ALIVE_FP }));
  }
  assert.equal(existsSync(file), false);
});

/** A clock that returns the given values in order (the last one repeats). */
const clock = (values) => {
  let i = 0;
  return () => values[Math.min(i++, values.length - 1)];
};
const T0 = Date.parse('2026-11-29T19:00:00.000Z');
const isoAt = (ms) => new Date(ms).toISOString();
const captureLines = (file) => readFileSync(file, 'utf8').split('\n').filter((l) => l.trim() !== '')
  .map((l) => JSON.parse(l)).filter((r) => r.type === 'capture');

test('register stores the job pending when the probe throws or cannot answer: it never throws and never loses the job', async () => {
  const jc = await load();
  const file = join(tmp(), 'jobs.jsonl');
  const thrown = await jc.register({ pid: 4242, kind: 'agy', logFile: 'x', startedAt: T0, title: 't' },
    { file, probeAll: async () => { throw new Error('boom'); }, now: clock([0, 20000]) });
  assert.equal(thrown.startFingerprint, null);
  assert.equal(thrown.fingerprintPending, true);
  const unk = await jc.register({ pid: 4243, kind: 'agy', logFile: 'x', startedAt: T0, title: 'u' },
    { file, probeAll: batch(unknown), now: clock([0, 20000]) });
  assert.equal(unk.fingerprintPending, true);
  const listed = jc.list({ file });
  assert.deepEqual(listed.jobs.map((j) => j.id), [thrown.id, unk.id], 'both jobs are listed');
  assert.equal(listed.jobs[0].fingerprintPending, true);
  assert.equal(await jc.status(thrown, { file, probeAll: batch(unknown) }), 'UNKNOWN', 'pending is UNKNOWN, never RUNNING or EXITED');
});

test('register retries the probe once inside the total bound when the first answer is unknown', async () => {
  const jc = await load();
  const file = join(tmp(), 'jobs.jsonl');
  const seen = [];
  const probeAll = async (pids, opts) => {
    seen.push(opts?.timeoutMs);
    return seen.length === 1
      ? new Map(pids.map((p) => [p, { alive: null, fingerprint: null }]))
      : new Map(pids.map((p) => [p, { alive: true, fingerprint: isoAt(T0 - 60000) }]));
  };
  const job = await jc.register({ pid: 4242, kind: 'agy', logFile: 'x', startedAt: T0, title: 't' },
    { file, probeAll, now: clock([0, 2000]) });
  assert.deepEqual(seen, [jc.PROBE_TIMEOUT_MS, jc.REGISTER_PROBE_TOTAL_MS - 2000], 'second attempt gets what is left of the total bound');
  assert.equal(job.fingerprintPending, false);
  assert.equal(job.startFingerprint, isoAt(T0 - 60000));
});

test('register does not retry when the pid is reported dead (positive evidence)', async () => {
  const jc = await load();
  const file = join(tmp(), 'jobs.jsonl');
  let calls = 0;
  const probeAll = async (pids) => { calls += 1; return new Map(pids.map((p) => [p, { alive: false, fingerprint: null }])); };
  const job = await jc.register({ pid: 4242, kind: 'agy', logFile: 'x', startedAt: T0, title: 't' }, { file, probeAll, now: clock([0]) });
  assert.equal(calls, 1);
  assert.equal(job.fingerprintPending, true);
});

test('capture: an earlier start time (not after registration) makes a pending job RUNNING, recorded once', async () => {
  const jc = await load();
  const file = join(tmp(), 'jobs.jsonl');
  const job = await jc.register({ pid: 4242, kind: 'agy', logFile: 'x', startedAt: T0, title: 't' }, { file, probeAll: batch(unknown) });
  const early = isoAt(T0 - 60000);
  assert.equal(await jc.status(job, { file, probeAll: batch(alive(early)) }), 'RUNNING');
  assert.equal(await jc.status(job, { file, probeAll: batch(alive(early)) }), 'RUNNING');
  assert.equal(await jc.status(job, { file, probeAll: batch(alive(early)) }), 'RUNNING');
  const caps = captureLines(file);
  assert.equal(caps.length, 1, 'the capture is recorded once, not per status call');
  assert.equal(caps[0].verdict, 'captured');
  assert.equal(caps[0].fingerprint, early);
  const listed = jc.get(job.id, { file });
  assert.equal(listed.startFingerprint, early);
  assert.equal(listed.fingerprintPending, false);
});

test('capture: a start time after registration is a permanent EXITED-UNKNOWN verdict, never RUNNING, and stop refuses it', async () => {
  const jc = await load();
  const file = join(tmp(), 'jobs.jsonl');
  const job = await jc.register({ pid: 4242, kind: 'agy', logFile: 'x', startedAt: T0, title: 't' }, { file, probeAll: batch(unknown) });
  assert.equal(await jc.status(job, { file, probeAll: batch(alive(isoAt(T0 + 60000))) }), 'EXITED-UNKNOWN');
  // Later the pid reports an early start time: the verdict is permanent, the job is never captured.
  assert.equal(await jc.status(job, { file, probeAll: batch(alive(isoAt(T0 - 60000))) }), 'EXITED-UNKNOWN');
  assert.equal(captureLines(file)[0].verdict, 'foreign');
  const kills = [];
  const r = await jc.stop(job, { file, probeAll: batch(alive(isoAt(T0 - 60000))), selfPid: 1234, kill: (pid) => kills.push(pid) });
  assert.equal(r.stopped, false);
  assert.match(r.reason, /EXITED-UNKNOWN/);
  assert.equal(kills.length, 0);
});

test('capture: the tolerance boundary is inclusive (startedAt + tolerance accepted, one millisecond later refused)', async () => {
  const jc = await load();
  const file = join(tmp(), 'jobs.jsonl');
  const atEdge = await jc.register({ pid: 4242, kind: 'agy', logFile: 'x', startedAt: T0, title: 'edge' }, { file, probeAll: batch(unknown) });
  const pastEdge = await jc.register({ pid: 4243, kind: 'agy', logFile: 'x', startedAt: T0, title: 'past' }, { file, probeAll: batch(unknown) });
  assert.equal(await jc.status(atEdge, { file, probeAll: batch(alive(isoAt(T0 + jc.CAPTURE_TOLERANCE_MS))) }), 'RUNNING');
  assert.equal(await jc.status(pastEdge, { file, probeAll: batch(alive(isoAt(T0 + jc.CAPTURE_TOLERANCE_MS + 1))) }), 'EXITED-UNKNOWN');
});

test('capture: a pid dead before capture is EXITED, the verdict is recorded, and a later live pid cannot be captured', async () => {
  const jc = await load();
  const file = join(tmp(), 'jobs.jsonl');
  const job = await jc.register({ pid: 4242, kind: 'agy', logFile: 'x', startedAt: T0, title: 't' }, { file, probeAll: batch(unknown) });
  assert.equal(await jc.status(job, { file, probeAll: batch(dead) }), 'EXITED');
  assert.equal(await jc.status(job, { file, probeAll: batch(alive(isoAt(T0 - 60000))) }), 'EXITED');
  assert.equal(captureLines(file)[0].verdict, 'exited');
});

test('a pending job is refused by stop and followUp until its identity is confirmed', async () => {
  const jc = await load();
  const file = join(tmp(), 'jobs.jsonl');
  const job = await jc.register({ pid: 4242, kind: 'agy', logFile: 'x', startedAt: T0, title: 't' }, { file, probeAll: batch(unknown) });
  const kills = [];
  const r = await jc.stop(job, { file, probeAll: batch(unknown), selfPid: 1234, kill: (pid) => kills.push(pid) });
  assert.equal(r.stopped, false);
  assert.match(r.reason, /job identity is not yet confirmed/);
  const f = await jc.followUp(job, 'hello', { file, probeAll: batch(unknown), env: {} });
  assert.equal(f.refused, true);
  assert.match(f.reason, /job identity is not yet confirmed/);
  assert.equal(kills.length, 0);
});

test('two processes racing to capture leave one capture record, a valid registry, and a consistent status', async () => {
  const jc = await load();
  const file = join(tmp(), 'jobs.jsonl');
  const job = await jc.register({ pid: 4242, kind: 'agy', logFile: 'x', startedAt: T0, title: 'race' }, { file, probeAll: batch(unknown) });
  const modSource = pathToFileURL(join(root, 'chat', 'job_control.mjs')).href;
  const code = [
    `const jc = await import(${JSON.stringify(modSource)});`,
    `const job = jc.get(${JSON.stringify(job.id)}, { file: ${JSON.stringify(file)} });`,
    `const probeAll = async (pids) => new Map(pids.map((p) => [p, { alive: true, fingerprint: ${JSON.stringify(isoAt(T0 - 60000))} }]));`,
    `const [s] = await jc.statusAll([job], { file: ${JSON.stringify(file)}, probeAll });`,
    'process.stdout.write(s);',
  ].join('\n');
  const run = () => new Promise((resolve, reject) => {
    const c = spawn(process.execPath, ['--input-type=module', '-e', code], { stdio: ['ignore', 'pipe', 'ignore'], windowsHide: true });
    let out = '';
    c.stdout.on('data', (d) => { out += d; });
    c.once('error', reject);
    c.once('exit', (exitCode) => resolve({ exitCode, out }));
  });
  const results = await Promise.all([run(), run()]);
  assert.deepEqual(results.map((r) => r.exitCode), [0, 0]);
  for (const r of results) assert.ok(['RUNNING', 'UNKNOWN'].includes(r.out), `racer saw ${r.out}`);
  const listed = jc.list({ file });
  assert.equal(listed.damaged.count, 0, 'no damaged lines');
  assert.equal(captureLines(file).length, 1, 'exactly one capture record');
  assert.equal(listed.jobs[0].startFingerprint, isoAt(T0 - 60000));
  assert.equal(await jc.status(job, { file, probeAll: batch(alive(isoAt(T0 - 60000))) }), 'RUNNING');
});

test('register with a probe that cannot answer and a pid that is not running are both stored, never thrown', async () => {
  const jc = await load();
  const file = join(tmp(), 'jobs.jsonl');
  const job = await jc.register({ pid: 4242, kind: 'agy', logFile: 'x', startedAt: T0, title: 't' }, { file, probeAll: batch(unknown) });
  assert.equal(job.fingerprintPending, true);
  assert.equal(existsSync(file), true);
});

test('two processes appending at once leave every line intact and unique', async () => {
  const jc = await load();
  const file = join(tmp(), 'jobs.jsonl');
  const modSource = pathToFileURL(join(root, 'chat', 'job_control.mjs')).href;
  const writerCode = [
    `const { register } = await import(${JSON.stringify(modSource)});`,
    'const probeAll = async (pids) => new Map(pids.map((p) => [p, { alive: true, fingerprint: "fp" }]));',
    'for (let i = 0; i < 150; i += 1) {',
    `  await register({ pid: 4242, kind: 'agy', logFile: 'x.log', startedAt: i, title: 'w' + i }, { file: ${JSON.stringify(file)}, probeAll });`,
    '}',
  ].join('\n');
  const runWriter = () => new Promise((resolve, reject) => {
    const child = spawn(process.execPath, ['--input-type=module', '-e', writerCode], { stdio: 'ignore', windowsHide: true });
    child.once('error', reject);
    child.once('exit', (code) => resolve(code));
  });
  const codes = await Promise.all([runWriter(), runWriter()]);
  assert.deepEqual(codes, [0, 0]);
  // A writer that checks the torn tail while another writer is mid-append may add one blank line. That line is
  // harmless (the reader skips it and does not count it as damage), so records are counted, not raw lines.
  const lines = readFileSync(file, 'utf8').split('\n').filter((l) => l.trim() !== '');
  assert.equal(lines.length, 300);
  const parsed = lines.map((l) => JSON.parse(l));
  assert.equal(new Set(parsed.map((r) => r.id)).size, 300);
  const listed = jc.list({ file });
  assert.equal(listed.jobs.length, 300);
  assert.equal(listed.damaged.count, 0);
});

test('a torn tail with no newline does not swallow the next job: it is stored, listed, and the torn line is counted', async () => {
  const jc = await load();
  const file = join(tmp(), 'jobs.jsonl');
  appendFileSync(file, '{"type":"job","id":"half-written","pid":4242,"kind":"agy"');
  const after = await registerRunning(jc, file, { title: 'after-torn' });
  const listed = jc.list({ file });
  assert.ok(listed.jobs.some((j) => j.id === after.id), 'the new job must be listed');
  assert.equal(listed.jobs.find((j) => j.id === after.id).title, 'after-torn');
  assert.equal(listed.damaged.count, 1);
  assert.deepEqual(listed.damaged.lines, [1]);
  assert.equal(jc.get(after.id, { file }).title, 'after-torn');
});

test('list reports damaged lines by number instead of skipping them silently', async () => {
  const jc = await load();
  const file = join(tmp(), 'jobs.jsonl');
  await registerRunning(jc, file);
  appendFileSync(file, '{"type":"job","id":"half"\n');
  appendFileSync(file, 'not json at all\n');
  const listed = jc.list({ file });
  assert.equal(listed.jobs.length, 1);
  assert.equal(listed.damaged.count, 2);
  assert.deepEqual(listed.damaged.lines, [2, 3]);
});

test('status: live pid with the recorded start fingerprint is RUNNING', async () => {
  const jc = await load();
  const file = join(tmp(), 'jobs.jsonl');
  const job = await registerRunning(jc, file);
  assert.equal(await jc.status(job, { probeAll: batch(alive('fp')) }), 'RUNNING');
});

test('status: dead pid (positive evidence) is EXITED', async () => {
  const jc = await load();
  const file = join(tmp(), 'jobs.jsonl');
  const job = await registerRunning(jc, file);
  assert.equal(await jc.status(job, { probeAll: batch(dead) }), 'EXITED');
});

test('status: a live pid that is a different process (pid reuse) is UNKNOWN, never RUNNING', async () => {
  const jc = await load();
  const file = join(tmp(), 'jobs.jsonl');
  const job = await registerRunning(jc, file);
  assert.equal(await jc.status(job, { probeAll: batch(alive('fp-OTHER')) }), 'UNKNOWN');
});

test('status: a failed or unreadable probe is UNKNOWN, never EXITED (System pid 4 case)', async () => {
  const jc = await load();
  const file = join(tmp(), 'jobs.jsonl');
  const job = await registerRunning(jc, file);
  assert.equal(await jc.status(job, { probeAll: batch(unknown) }), 'UNKNOWN');
  assert.equal(await jc.status(job, { probeAll: async () => { throw new Error('powershell exited 1'); } }), 'UNKNOWN');
  assert.equal(await jc.status(job, { probeAll: async () => new Map() }), 'UNKNOWN', 'a pid missing from the answer is not evidence of death');
});

test('status: a job registered without a fingerprint is UNKNOWN even when its pid is alive', async () => {
  const jc = await load();
  const job = { id: 'j-nofp', pid: 4242, kind: 'agy', logFile: 'x', startedAt: 1, title: 't', startFingerprint: null };
  assert.equal(await jc.status(job, { probeAll: batch(alive('anything')) }), 'UNKNOWN');
});

test('statusAll: 20 jobs cost exactly one batched probe call that asks for all 20 pids', async () => {
  const jc = await load();
  const file = join(tmp(), 'jobs.jsonl');
  const jobs = [];
  for (let i = 0; i < 20; i += 1) {
    jobs.push(await jc.register({ pid: 1000 + i, kind: 'agy', logFile: 'x', startedAt: i, title: 'j' + i }, { file, probeAll: ALIVE_FP }));
  }
  let calls = 0;
  let asked = [];
  const probeAll = async (pids) => {
    calls += 1;
    asked = pids;
    return new Map(pids.map((p) => [p, { alive: true, fingerprint: 'fp' }]));
  };
  const statuses = await jc.statusAll(jobs, { probeAll });
  assert.equal(calls, 1);
  assert.equal(asked.length, 20);
  assert.deepEqual(statuses, new Array(20).fill('RUNNING'));
});

// The ONLY test that runs the real probe (PowerShell or ps). It asserts invariants, not timings: while the child is
// alive the answer is RUNNING or UNKNOWN (never EXITED); once the child is gone the answer becomes EXITED. The
// bound is generous on purpose, because a cold PowerShell start on a loaded runner can exceed one probe timeout.
const REAL_PROBE_BOUND_MS = 90000;
const pause = (ms) => new Promise((resolve) => { setTimeout(resolve, ms); });
test('real probe: own child is RUNNING or UNKNOWN while alive (never EXITED), and EXITED once it is gone', async () => {
  const jc = await load();
  const file = join(tmp(), 'jobs.jsonl');
  const child = spawnSleeper();
  try {
    const job = await jc.register({ pid: child.pid, kind: 'agy', logFile: 'x', startedAt: Date.now(), title: 'sleeper' }, { file });
    const until = Date.now() + REAL_PROBE_BOUND_MS;
    let s = await jc.status(job, { file });
    while (s !== 'RUNNING' && Date.now() < until) {
      await pause(250);
      s = await jc.status(job, { file });
    }
    assert.ok(s === 'RUNNING' || s === 'UNKNOWN', `a live child must never read as ${s}`);
    child.kill();
    await exited(child);
    const gone = Date.now() + REAL_PROBE_BOUND_MS;
    let after = await jc.status(job, { file });
    while (after !== 'EXITED' && Date.now() < gone) {
      await pause(250);
      after = await jc.status(job, { file });
    }
    assert.equal(after, 'EXITED');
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
  const b = jc.watch(job, { from: a.next, id: a.id });
  assert.deepEqual([b.state, b.text, b.next], ['OK', 'second\n', 18]);
  const c = jc.watch(job, { from: b.next, id: a.id });
  assert.deepEqual([c.state, c.text, c.next], ['OK', '', 18]);
  assert.equal(c.reset, undefined);
});

test('watch: an offset past the end (file shrunk) restarts at 0 and says so', async () => {
  const jc = await load();
  const logFile = join(tmp(), 'job.log');
  writeFileSync(logFile, 'new\n');
  const r = jc.watch({ id: 'j1', pid: 4242, logFile }, { from: 500 });
  assert.equal(r.reset, true);
  assert.deepEqual([r.text, r.next], ['new\n', 4]);
});

test('watch: a log replaced by a longer file (grown past the old offset) restarts at 0 with reset, not mid-file', async () => {
  const jc = await load();
  const logFile = join(tmp(), 'job.log');
  writeFileSync(logFile, 'first line\n');
  const job = { id: 'j1', pid: 4242, logFile };
  const first = jc.watch(job, { from: 0 });
  assert.equal(first.next, 11);
  const replacement = `${logFile}.new`;
  const newText = 'replacement file is much longer than the first one was, so it grew past offset 11\n';
  writeFileSync(replacement, newText);
  renameSync(replacement, logFile);
  const after = jc.watch(job, { from: first.next, id: first.id });
  assert.equal(after.reset, true);
  assert.equal(after.text, newText);
  assert.equal(after.next, Buffer.byteLength(newText));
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
  const file = join(tmp(), 'jobs.jsonl');
  const stub = writeStub('codex-stub.mjs');
  await registerRunning(jc, file, { kind: 'codex-app', threadId: 'thr-1' });
  const job = jc.list({ file }).jobs[0];
  const tricky = 'say "hi"\nthen `rm -rf x` ; $(whoami) | cat \'q\' && echo é';
  const plan = await jc.followUp(job, tricky, {
    file, probeAll: ALIVE_FP, env: { AESOP_PEER_PYTHON: process.execPath, AESOP_PEER_CODEX_SEND: stub },
  });
  assert.equal(plan.refused, undefined);
  assert.equal(plan.unsupported, undefined);
  assert.equal(plan.command, process.execPath);
  assert.ok(Array.isArray(plan.args));
  const run = spawnSync(plan.command, plan.args, { encoding: 'utf8' });
  assert.equal(run.status, 0);
  assert.deepEqual(JSON.parse(run.stdout).argv, ['--thread', 'thr-1', `--message=${tricky}`]);
});

test('followUp: text starting with "-" (-rf, --help) is passed as --message=<text>, never parsed as a flag', async () => {
  const jc = await load();
  const file = join(tmp(), 'jobs.jsonl');
  const stub = writeStub('codex-dash-stub.mjs');
  await registerRunning(jc, file, { kind: 'codex-app', threadId: 'thr-1' });
  const job = jc.list({ file }).jobs[0];
  const env = { AESOP_PEER_PYTHON: process.execPath, AESOP_PEER_CODEX_SEND: stub };
  for (const text of ['-rf', '--help']) {
    const plan = await jc.followUp(job, text, { file, probeAll: ALIVE_FP, env });
    const run = spawnSync(plan.command, plan.args, { encoding: 'utf8' });
    assert.equal(run.status, 0);
    assert.deepEqual(JSON.parse(run.stdout).argv, ['--thread', 'thr-1', `--message=${text}`]);
  }
});

test('followUp: agy runs console_send.py send <pid> <file>; the message file carries the text exactly', async () => {
  const jc = await load();
  const file = join(tmp(), 'jobs.jsonl');
  const stub = writeStub('agy-stub.mjs');
  await jc.register({ pid: 77648, kind: 'agy', logFile: 'x', startedAt: 1, title: 'agy' }, { file, probeAll: ALIVE_FP });
  const job = jc.list({ file }).jobs[0];
  const text = 'run tests; then `ls` $(date) | wc';
  const messagePath = join(tmp(), 'msg.txt');
  const plan = await jc.followUp(job, text, {
    file, probeAll: ALIVE_FP, env: { AESOP_PEER_PYTHON: process.execPath, AESOP_PEER_CONSOLE_SEND: stub }, messagePath,
  });
  assert.equal(plan.refused, undefined);
  assert.equal(plan.unsupported, undefined);
  assert.deepEqual(plan.args.slice(1), ['send', '77648', messagePath]);
  writeFileSync(plan.message.path, plan.message.content);
  const run = spawnSync(plan.command, plan.args, { encoding: 'utf8' });
  assert.equal(run.status, 0);
  assert.equal(JSON.parse(run.stdout).fileText, text);
});

test('followUp: agy refuses multi-line and non-ASCII text (console_send takes one printable ASCII line)', async () => {
  const jc = await load();
  const file = join(tmp(), 'jobs.jsonl');
  await jc.register({ pid: 77648, kind: 'agy', logFile: 'x', startedAt: 1, title: 'agy' }, { file, probeAll: ALIVE_FP });
  const job = jc.list({ file }).jobs[0];
  for (const text of ['line one\nline two', 'line one\r\nline two', 'café']) {
    const plan = await jc.followUp(job, text, { file, probeAll: ALIVE_FP, env: {} });
    assert.equal(plan.refused, true);
    assert.equal(plan.command, undefined);
    assert.match(plan.reason, /one printable ASCII line/);
  }
});

test('followUp: a headless one-shot codex worker has no follow-up channel and says so', async () => {
  const jc = await load();
  const file = join(tmp(), 'jobs.jsonl');
  await jc.register({ pid: 9, kind: 'codex-exec', logFile: 'x', startedAt: 1, title: 'once' }, { file, probeAll: ALIVE_FP });
  const job = jc.list({ file }).jobs[0];
  const plan = await jc.followUp(job, 'hello', { file, probeAll: ALIVE_FP, env: {} });
  assert.equal(plan.unsupported, true);
  assert.equal(plan.command, undefined);
  assert.match(plan.reason, /headless one-shot/);
});

test('followUp: an unknown kind is unsupported, never guessed', async () => {
  const jc = await load();
  const file = join(tmp(), 'jobs.jsonl');
  await jc.register({ pid: 9, kind: 'mystery', logFile: 'x', startedAt: 1, title: 'm' }, { file, probeAll: ALIVE_FP });
  const job = jc.list({ file }).jobs[0];
  const plan = await jc.followUp(job, 'hi', { file, probeAll: ALIVE_FP, env: {} });
  assert.equal(plan.unsupported, true);
  assert.match(plan.reason, /no follow-up channel/);
});

test('followUp: empty text is refused before any probe', async () => {
  const jc = await load();
  const plan = await jc.followUp({ id: 'j5', pid: 9, kind: 'codex-app', threadId: 't' }, '   ', {
    file: join(tmp(), 'none.jsonl'), probeAll: async () => { throw new Error('must not probe'); }, env: {},
  });
  assert.equal(plan.refused, true);
});

// ---- Refusal matrix: every guard case, for both verbs (stop and followUp share one guard). ----

/** Runs one verb and returns its refusal reason, or null when it was not refused. */
const VERBS = {
  stop: async (jc, job, o) => {
    const kills = o.kills;
    const r = await jc.stop(job, { ...o, kill: (pid) => kills.push(pid) });
    return r.stopped ? null : r.reason;
  },
  followUp: async (jc, job, o) => {
    const r = await jc.followUp(job, 'hello', { ...o, env: { AESOP_PEER_PYTHON: 'python' } });
    return r.refused || r.unsupported ? r.reason : null;
  },
};

for (const [verb, call] of Object.entries(VERBS)) {
  test(`${verb} refuses a job that is not in the registry`, async () => {
    const jc = await load();
    const file = join(tmp(), 'jobs.jsonl');
    const kills = [];
    const reason = await call(jc, { id: 'not-registered', pid: 4242 }, { file, probeAll: ALIVE_FP, selfPid: 1234, kills });
    assert.match(reason, /not registered/);
    assert.equal(kills.length, 0);
  });

  test(`${verb} refuses a job whose pid does not match the registered pid`, async () => {
    const jc = await load();
    const file = join(tmp(), 'jobs.jsonl');
    const kills = [];
    const job = await registerRunning(jc, file);
    const reason = await call(jc, { id: job.id, pid: 999999 }, { file, probeAll: ALIVE_FP, selfPid: 1234, kills });
    assert.match(reason, /does not match the registered pid/);
    assert.equal(kills.length, 0);
  });

  test(`${verb} refuses a registered pid that is not running (999999 is EXITED)`, async () => {
    const jc = await load();
    const file = join(tmp(), 'jobs.jsonl');
    const kills = [];
    const job = await jc.register({ pid: 999999, kind: 'agy', logFile: 'x', startedAt: 1, title: 'gone' }, { file, probeAll: batch(dead) });
    const reason = await call(jc, job, { file, probeAll: batch(dead), selfPid: 1234, kills });
    assert.match(reason, /EXITED/);
    assert.equal(kills.length, 0);
  });

  test(`${verb} refuses a reserved pid 1 found in the registry (the reserved guard is reached)`, async () => {
    const jc = await load();
    const file = join(tmp(), 'jobs.jsonl');
    const kills = [];
    appendFileSync(file, `${JSON.stringify({ type: 'job', id: 'job-pid1', pid: 1, kind: 'agy', logFile: 'x', startedAt: 1, title: 'init', startFingerprint: 'fp' })}\n`);
    const reason = await call(jc, { id: 'job-pid1', pid: 1 }, { file, probeAll: ALIVE_FP, selfPid: 1234, kills });
    assert.match(reason, /reserved/);
    assert.equal(kills.length, 0);
  });

  test(`${verb} refuses a reserved pid 0 found in the registry (the reserved guard is reached)`, async () => {
    const jc = await load();
    const file = join(tmp(), 'jobs.jsonl');
    const kills = [];
    appendFileSync(file, `${JSON.stringify({ type: 'job', id: 'job-pid0', pid: 0, kind: 'agy', logFile: 'x', startedAt: 1, title: 'zero', startFingerprint: 'fp' })}\n`);
    const reason = await call(jc, { id: 'job-pid0', pid: 0 }, { file, probeAll: ALIVE_FP, selfPid: 1234, kills });
    assert.match(reason, /reserved/);
    assert.equal(kills.length, 0);
  });

  test(`${verb} refuses the TUI's own pid`, async () => {
    const jc = await load();
    const file = join(tmp(), 'jobs.jsonl');
    const kills = [];
    const job = await registerRunning(jc, file);
    const reason = await call(jc, job, { file, probeAll: ALIVE_FP, selfPid: 4242, kills });
    assert.match(reason, /own pid/);
    assert.equal(kills.length, 0);
  });

  test(`${verb} refuses a job whose pid now belongs to a different process (UNKNOWN)`, async () => {
    const jc = await load();
    const file = join(tmp(), 'jobs.jsonl');
    const kills = [];
    const job = await registerRunning(jc, file);
    const reason = await call(jc, job, { file, probeAll: batch(alive('fp-OTHER')), selfPid: 1234, kills });
    assert.match(reason, /UNKNOWN/);
    assert.equal(kills.length, 0);
  });

  test(`${verb} refuses when the probe throws (fail closed, UNKNOWN)`, async () => {
    const jc = await load();
    const file = join(tmp(), 'jobs.jsonl');
    const kills = [];
    const job = await registerRunning(jc, file);
    const reason = await call(jc, job, { file, probeAll: async () => { throw new Error('probe broke'); }, selfPid: 1234, kills });
    assert.match(reason, /UNKNOWN/);
    assert.equal(kills.length, 0);
  });
}

test('stop of a RUNNING job calls kill once with the pid and tree, and records the stop', async () => {
  const jc = await load();
  const file = join(tmp(), 'jobs.jsonl');
  const kills = [];
  const job = await registerRunning(jc, file);
  const r = await jc.stop(job, { file, probeAll: ALIVE_FP, selfPid: 1234, now: () => 999, kill: (pid, o) => kills.push([pid, o]) });
  assert.equal(r.stopped, true);
  assert.deepEqual(kills, [[4242, { tree: true }]]);
  const after = jc.get(job.id, { file });
  assert.equal(after.stoppedAt, 999);
  assert.equal(after.stopOk, true);
});

test('a failing kill is reported and recorded as not stopped', async () => {
  const jc = await load();
  const file = join(tmp(), 'jobs.jsonl');
  const job = await registerRunning(jc, file);
  const r = await jc.stop(job, { file, probeAll: ALIVE_FP, selfPid: 1234, now: () => 5, kill: () => { throw new Error('access denied'); } });
  assert.equal(r.stopped, false);
  assert.match(r.reason, /access denied/);
  assert.equal(jc.get(job.id, { file }).stopOk, false);
});

// Captured 2026-11-29 on this Windows host through the module's runWindowsQuery([61204, 4, 999999]):
// 61204 is a live process, 4 is the System process (start time unreadable: access denied), 999999 does not exist.
const WIN_CAPTURED_IDS = [61204, 4, 999999];
const WIN_CAPTURED_STDOUT = '61204|2026-11-29T19:08:23.0138713Z\r\n4|ERR\r\n999999|GONE\r\n';

test('captured Windows output maps per pid: found process alive, System pid 4 unknown (never EXITED), missing pid EXITED', async () => {
  const jc = await load();
  const table = jc.mapWindowsProbe(WIN_CAPTURED_IDS, { code: 0, stdout: WIN_CAPTURED_STDOUT });
  assert.deepEqual(table.get(61204), { alive: true, fingerprint: '2026-11-29T19:08:23.0138713Z' });
  assert.deepEqual(table.get(4), { alive: null, fingerprint: null });
  assert.deepEqual(table.get(999999), { alive: false, fingerprint: null });
});

test('Windows mapper: an access-denied start time (ERR) for a live pid is alive:null, never alive:false', async () => {
  const jc = await load();
  assert.deepEqual(jc.mapWindowsProbe([4], { code: 0, stdout: '4|ERR\r\n' }).get(4), { alive: null, fingerprint: null });
});

test('Windows mapper: a non-zero query exit makes every pid unknown', async () => {
  const jc = await load();
  const table = jc.mapWindowsProbe(WIN_CAPTURED_IDS, { code: 1, stdout: WIN_CAPTURED_STDOUT });
  for (const id of WIN_CAPTURED_IDS) assert.equal(table.get(id).alive, null);
});

test('Windows mapper: an empty result (exit 0, no lines) makes every pid unknown', async () => {
  const jc = await load();
  const table = jc.mapWindowsProbe([61204, 999999], { code: 0, stdout: '' });
  assert.equal(table.get(61204).alive, null);
  assert.equal(table.get(999999).alive, null);
});

test('Windows mapper: malformed lines are ignored; a pid with only malformed output is unknown', async () => {
  const jc = await load();
  const table = jc.mapWindowsProbe([61204, 77], { code: 0, stdout: 'not a line\r\n61204|2026-11-29T19:08:23.0Z\r\n77|\r\n' });
  assert.deepEqual(table.get(61204), { alive: true, fingerprint: '2026-11-29T19:08:23.0Z' });
  assert.equal(table.get(77).alive, null);
});

test('Windows mapper: a batch with some pids missing from the output: missing pids are unknown, GONE pids are EXITED', async () => {
  const jc = await load();
  const table = jc.mapWindowsProbe([61204, 555, 999999], { code: 0, stdout: '61204|2026-11-29T19:08:23.0Z\r\n999999|GONE\r\n' });
  assert.equal(table.get(61204).alive, true);
  assert.equal(table.get(555).alive, null, 'a pid with no line at all is not evidence of death');
  assert.equal(table.get(999999).alive, false);
});

// POSIX fixtures are FORMAT-DERIVED: written from the documented `ps -o pid=,lstart= -p` output format.
// They were not captured on this host, because the host runs Windows.
test('POSIX mapper (FORMAT-DERIVED): listed pid alive, absent pid EXITED under a successful ps', async () => {
  const jc = await load();
  const table = jc.mapPosixProbe([4242, 999999], { code: 0, stdout: '  4242 Sat Nov 29 19:08:23 2026\n', stderr: '' });
  assert.deepEqual(table.get(4242), { alive: true, fingerprint: 'Sat Nov 29 19:08:23 2026' });
  assert.deepEqual(table.get(999999), { alive: false, fingerprint: null });
});

test('POSIX mapper (FORMAT-DERIVED): exit 1 with no output means none listed (EXITED); other failures are unknown', async () => {
  const jc = await load();
  const none = jc.mapPosixProbe([5, 6], { code: 1, stdout: '', stderr: '' });
  assert.equal(none.get(5).alive, false);
  assert.equal(none.get(6).alive, false);
  const broken = jc.mapPosixProbe([5, 6], { code: 2, stdout: '', stderr: 'ps: bad option' });
  assert.equal(broken.get(5).alive, null);
  assert.equal(broken.get(6).alive, null);
  const spawnFailed = jc.mapPosixProbe([5], { code: null, stdout: '', stderr: '' });
  assert.equal(spawnFailed.get(5).alive, null);
});

test('POSIX mapper (FORMAT-DERIVED): one unparseable line makes the whole answer unknown (fail closed)', async () => {
  const jc = await load();
  const table = jc.mapPosixProbe([4242, 999999], { code: 0, stdout: '4242 Sat Nov 29 19:08:23 2026\nwhat is this\n', stderr: '' });
  assert.equal(table.get(4242).alive, null);
  assert.equal(table.get(999999).alive, null);
});

test('two jobs on the same pid with different fingerprints: statusAll gives [RUNNING, UNKNOWN]', async () => {
  const jc = await load();
  const jobA = { id: 'job-a', pid: 4242, kind: 'agy', logFile: 'x', startFingerprint: 'fpA' };
  const jobB = { id: 'job-b', pid: 4242, kind: 'agy', logFile: 'x', startFingerprint: 'fpB' };
  const s = await jc.statusAll([jobA, jobB], { probeAll: batch(alive('fpA')) });
  assert.deepEqual(s, ['RUNNING', 'UNKNOWN']);
});

test('watch: a log rewritten in place (same file, truncated, grown past the old offset) restarts at 0 with reset', async () => {
  const jc = await load();
  const logFile = join(tmp(), 'job.log');
  writeFileSync(logFile, 'first line\n');
  const job = { id: 'j1', pid: 4242, logFile };
  const first = jc.watch(job, { from: 0 });
  const rewritten = `${'Z'.repeat(40)}\n`;
  writeFileSync(logFile, rewritten);
  const after = jc.watch(job, { from: first.next, id: first.id, anchor: first.anchor });
  assert.equal(after.id, first.id, 'identity is unchanged here: only the content check can see this');
  assert.equal(after.reset, true);
  assert.equal(after.text, rewritten);
  assert.equal(after.next, Buffer.byteLength(rewritten));
});

test('watch: a log truncated to a shorter file restarts at 0 with reset', async () => {
  const jc = await load();
  const logFile = join(tmp(), 'job.log');
  writeFileSync(logFile, 'first line\n');
  const job = { id: 'j1', pid: 4242, logFile };
  const first = jc.watch(job, { from: 0 });
  writeFileSync(logFile, 'x\n');
  const after = jc.watch(job, { from: first.next, id: first.id, anchor: first.anchor });
  assert.equal(after.reset, true);
  assert.equal(after.text, 'x\n');
});

test('watch: a plain append with the anchor passed does not reset', async () => {
  const jc = await load();
  const logFile = join(tmp(), 'job.log');
  writeFileSync(logFile, 'first line\n');
  const job = { id: 'j1', pid: 4242, logFile };
  const first = jc.watch(job, { from: 0 });
  appendFileSync(logFile, 'second\n');
  const after = jc.watch(job, { from: first.next, id: first.id, anchor: first.anchor });
  assert.equal(after.reset, undefined);
  assert.equal(after.text, 'second\n');
});

test('watch: an empty file reads as OK with empty text and a zero-length anchor; growth after that does not reset', async () => {
  const jc = await load();
  const logFile = join(tmp(), 'job.log');
  writeFileSync(logFile, '');
  const job = { id: 'j1', pid: 4242, logFile };
  const first = jc.watch(job, { from: 0 });
  assert.deepEqual([first.state, first.text, first.next], ['OK', '', 0]);
  assert.equal(first.anchor.len, 0);
  appendFileSync(logFile, 'abc');
  const after = jc.watch(job, { from: first.next, id: first.id, anchor: first.anchor });
  assert.equal(after.reset, undefined);
  assert.equal(after.text, 'abc');
});

test('watch: an offset of 0 never triggers the content check and returns the whole file', async () => {
  const jc = await load();
  const logFile = join(tmp(), 'job.log');
  writeFileSync(logFile, 'whole file\n');
  const job = { id: 'j1', pid: 4242, logFile };
  const first = jc.watch(job, { from: 0 });
  const again = jc.watch(job, { from: 0, id: first.id, anchor: first.anchor });
  assert.equal(again.reset, undefined);
  assert.equal(again.text, 'whole file\n');
});

test('stop with the default kill stops a child this test spawned, tree included, and records it (probe injected)', async () => {
  const jc = await load();
  const file = join(tmp(), 'jobs.jsonl');
  const child = spawnSleeper();
  try {
    const job = await jc.register({ pid: child.pid, kind: 'agy', logFile: 'x', startedAt: 1, title: 'sleeper' }, { file, probeAll: ALIVE_FP });
    const r = await jc.stop(job, { file, probeAll: ALIVE_FP, selfPid: 1234 });
    assert.equal(r.stopped, true);
    await exited(child);
    assert.equal(jc.get(job.id, { file }).stopOk, true);
  } finally {
    if (child.exitCode === null && child.signalCode === null) child.kill();
  }
});
