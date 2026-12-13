import { test } from 'node:test';
import assert from 'node:assert/strict';
import { spawn, spawnSync } from 'node:child_process';
import { appendFileSync, existsSync, mkdtempSync, readdirSync, readFileSync, renameSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

// Job control for workers the chat TUI launched: registry, identity, status, watch, follow-up, stop.
// Identity is confirmed ONLY at registration, by the registering process, for a pid it was handed by the launcher.
// Every process probe, kill, clock and owner handle is injected or pointed at a stub. No test kills a process other
// than a child this file spawned itself. Node built-ins only.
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

const T0 = Date.parse('2026-11-29T19:00:00.000Z');
const isoAt = (ms) => new Date(ms).toISOString();
/** A start time 60 s before registration began: a process that was already running when handed to us. */
const FP = isoAt(T0 - 60000);
/** The registration clock: registration began at T0. */
const NOW = () => T0;
/** An owner handle that still holds the child. */
const owned = () => true;

/** Batch probe built from a per-pid answer: probeAll(pids, opts) -> Map(pid -> answer). */
const batch = (fn) => async (pids) => new Map(pids.map((p) => [p, fn(p)]));
const alive = (fingerprint) => () => ({ alive: true, fingerprint });
const dead = () => ({ alive: false, fingerprint: null });
const unknown = () => ({ alive: null, fingerprint: null });
const ALIVE_FP = batch(alive(FP));

/** A clock that returns the given values in order (the last one repeats). */
const clock = (values) => {
  let i = 0;
  return () => values[Math.min(i++, values.length - 1)];
};
const pause = (ms) => new Promise((resolve) => { setTimeout(resolve, ms); });
const exited = (child) => new Promise((resolve) => child.once('exit', resolve));
const linesOf = (file) => readFileSync(file, 'utf8').split('\n').filter((l) => l.trim() !== '').map((l) => JSON.parse(l));
const outcomesOf = (file) => linesOf(file).filter((r) => r.type === 'outcome');

/** Spawns a long-lived child this test owns. */
function spawnSleeper() {
  return spawn(process.execPath, ['-e', 'setTimeout(() => {}, 60000)'], { stdio: 'ignore', windowsHide: true });
}
const ownedBy = (child) => () => child.exitCode === null && child.signalCode === null;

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

/** Launches a job and confirms it with a probe that reports the pid alive, started before registration, owned. */
async function launched(jc, file, extra = {}, probeAll = ALIVE_FP) {
  return jc.register({ pid: 4242, kind: 'agy', logFile: 'x', startedAt: T0, title: 't', ...extra },
    { file, probeAll, now: NOW, stillOwned: owned });
}

// ---- Registry ----

test('registerPending is synchronous: the pending record is on disk at once, with no probe', async () => {
  const jc = await load();
  const file = join(tmp(), 'jobs.jsonl');
  let probes = 0;
  const job = jc.registerPending({ pid: 4242, kind: 'agy', logFile: 'x', startedAt: T0, title: 't' }, { file, now: NOW });
  assert.equal(typeof job.id, 'string');
  assert.equal(job.identity, 'pending');
  assert.equal(job.registeredAt, T0);
  assert.equal(probes, 0);
  assert.equal(linesOf(file)[0].id, job.id);
  assert.equal(jc.get(job.id, { file }).identity, 'pending');
});

test('registerPending and register refuse pid 0, pid 1, non-integer pids and a non-finite startedAt', async () => {
  const jc = await load();
  const file = join(tmp(), 'jobs.jsonl');
  for (const pid of [0, 1, -5, 1.5, '4242']) {
    assert.throws(() => jc.registerPending({ pid, kind: 'agy', logFile: 'x', startedAt: T0, title: 't' }, { file, now: NOW }));
    await assert.rejects(jc.register({ pid, kind: 'agy', logFile: 'x', startedAt: T0, title: 't' }, { file, probeAll: ALIVE_FP, now: NOW, stillOwned: owned }));
  }
  assert.throws(() => jc.registerPending({ pid: 4242, kind: 'agy', logFile: 'x', startedAt: NaN, title: 't' }, { file, now: NOW }));
  assert.equal(existsSync(file), false);
});

test('register confirms at registration: the job is listed as confirmed with its fingerprint, one outcome recorded', async () => {
  const jc = await load();
  const file = join(tmp(), 'jobs.jsonl');
  const job = await launched(jc, file);
  assert.equal(job.identity, 'confirmed', 'register returns the record as it stands after confirmation');
  const got = jc.get(job.id, { file });
  assert.equal(got.identity, 'confirmed');
  assert.equal(got.startFingerprint, FP);
  assert.equal(outcomesOf(file).length, 1);
  assert.equal(outcomesOf(file)[0].identity, 'confirmed');
});

test('two processes appending pending records at once leave every line intact and unique', async () => {
  const jc = await load();
  const file = join(tmp(), 'jobs.jsonl');
  const modSource = pathToFileURL(join(root, 'chat', 'job_control.mjs')).href;
  const writerCode = [
    `const { registerPending } = await import(${JSON.stringify(modSource)});`,
    'for (let i = 0; i < 150; i += 1) {',
    `  registerPending({ pid: 4242, kind: 'agy', logFile: 'x.log', startedAt: ${T0}, title: 'w' + i }, { file: ${JSON.stringify(file)}, now: () => ${T0} });`,
    '}',
  ].join('\n');
  const runWriter = () => new Promise((resolve, reject) => {
    const child = spawn(process.execPath, ['--input-type=module', '-e', writerCode], { stdio: 'ignore', windowsHide: true });
    child.once('error', reject);
    child.once('exit', (code) => resolve(code));
  });
  const codes = await Promise.all([runWriter(), runWriter()]);
  assert.deepEqual(codes, [0, 0]);
  const parsed = linesOf(file);
  assert.equal(parsed.length, 300);
  assert.equal(new Set(parsed.map((r) => r.id)).size, 300);
  const listed = jc.list({ file });
  assert.equal(listed.jobs.length, 300);
  assert.equal(listed.damaged.count, 0);
});

test('a torn tail with no newline does not swallow the next job: it is stored, listed, and the torn line is counted', async () => {
  const jc = await load();
  const file = join(tmp(), 'jobs.jsonl');
  appendFileSync(file, '{"type":"job","id":"half-written","pid":4242,"kind":"agy"');
  const job = jc.registerPending({ pid: 4242, kind: 'agy', logFile: 'x', startedAt: T0, title: 'after-torn' }, { file, now: NOW });
  const listed = jc.list({ file });
  assert.ok(listed.jobs.some((j) => j.id === job.id), 'the new job must be listed');
  assert.equal(listed.damaged.count, 1);
  assert.deepEqual(listed.damaged.lines, [1]);
});

test('list reports damaged lines by number instead of skipping them silently', async () => {
  const jc = await load();
  const file = join(tmp(), 'jobs.jsonl');
  jc.registerPending({ pid: 4242, kind: 'agy', logFile: 'x', startedAt: T0, title: 't' }, { file, now: NOW });
  appendFileSync(file, '{"type":"job","id":"half"\n');
  appendFileSync(file, 'not json at all\n');
  const listed = jc.list({ file });
  assert.equal(listed.jobs.length, 1);
  assert.equal(listed.damaged.count, 2);
  assert.deepEqual(listed.damaged.lines, [2, 3]);
});

// ---- confirm(): identity is decided once, at registration ----

test('confirm: a live pid started before registration, still owned, is confirmed and recorded once', async () => {
  const jc = await load();
  const file = join(tmp(), 'jobs.jsonl');
  const job = jc.registerPending({ pid: 4242, kind: 'agy', logFile: 'x', startedAt: T0, title: 't' }, { file, now: NOW });
  const outcome = await jc.confirm(job.id, { file, probeAll: ALIVE_FP, now: NOW, stillOwned: owned });
  assert.deepEqual([outcome.identity, outcome.fingerprint], ['confirmed', FP]);
  assert.equal(await jc.status(jc.get(job.id, { file }), { probeAll: ALIVE_FP, now: NOW }), 'RUNNING');
});

test('confirm is idempotent: a second call returns the recorded outcome and does not probe again', async () => {
  const jc = await load();
  const file = join(tmp(), 'jobs.jsonl');
  const job = jc.registerPending({ pid: 4242, kind: 'agy', logFile: 'x', startedAt: T0, title: 't' }, { file, now: NOW });
  let probes = 0;
  const probeAll = async (pids) => { probes += 1; return new Map(pids.map((p) => [p, { alive: true, fingerprint: FP }])); };
  const first = await jc.confirm(job.id, { file, probeAll, now: NOW, stillOwned: owned });
  const second = await jc.confirm(job.id, { file, probeAll, now: NOW, stillOwned: owned });
  assert.deepEqual(second, first);
  assert.equal(probes, 1);
  assert.equal(outcomesOf(file).length, 1);
});

test('confirm called twice at once in one process shares one decision and records one outcome', async () => {
  const jc = await load();
  const file = join(tmp(), 'jobs.jsonl');
  const job = jc.registerPending({ pid: 4242, kind: 'agy', logFile: 'x', startedAt: T0, title: 't' }, { file, now: NOW });
  const opts = { file, probeAll: ALIVE_FP, now: NOW, stillOwned: owned };
  const [a, b] = await Promise.all([jc.confirm(job.id, opts), jc.confirm(job.id, opts)]);
  assert.deepEqual(a, b);
  assert.equal(outcomesOf(file).length, 1);
});

test('confirm retries the probe once inside the register bound, with what is left of it', async () => {
  const jc = await load();
  const file = join(tmp(), 'jobs.jsonl');
  const job = jc.registerPending({ pid: 4242, kind: 'agy', logFile: 'x', startedAt: T0, title: 't' }, { file, now: NOW });
  const seen = [];
  const probeAll = async (pids, opts) => {
    seen.push(opts?.timeoutMs);
    return new Map(pids.map((p) => [p, { alive: null, fingerprint: null }]));
  };
  const outcome = await jc.confirm(job.id, { file, probeAll, now: clock([T0, T0 + 2000]), stillOwned: owned });
  assert.deepEqual(seen, [jc.PROBE_TIMEOUT_MS, jc.REGISTER_PROBE_TOTAL_MS - 2000]);
  assert.deepEqual([outcome.identity, outcome.reason], ['unconfirmed', 'probe-timeout']);
});

test('confirm: a retry that answers confirms the job', async () => {
  const jc = await load();
  const file = join(tmp(), 'jobs.jsonl');
  const job = jc.registerPending({ pid: 4242, kind: 'agy', logFile: 'x', startedAt: T0, title: 't' }, { file, now: NOW });
  let calls = 0;
  const probeAll = async (pids) => {
    calls += 1;
    return new Map(pids.map((p) => [p, calls === 1 ? { alive: null, fingerprint: null } : { alive: true, fingerprint: FP }]));
  };
  const outcome = await jc.confirm(job.id, { file, probeAll, now: clock([T0, T0 + 2000]), stillOwned: owned });
  assert.equal(outcome.identity, 'confirmed');
  assert.equal(calls, 2);
});

test('confirm: a pid reported dead is unconfirmed (owner-gone) and is not retried', async () => {
  const jc = await load();
  const file = join(tmp(), 'jobs.jsonl');
  const job = jc.registerPending({ pid: 4242, kind: 'agy', logFile: 'x', startedAt: T0, title: 't' }, { file, now: NOW });
  let calls = 0;
  const probeAll = async (pids) => { calls += 1; return new Map(pids.map((p) => [p, dead()])); };
  const outcome = await jc.confirm(job.id, { file, probeAll, now: clock([T0]), stillOwned: owned });
  assert.equal(calls, 1);
  assert.deepEqual([outcome.identity, outcome.reason], ['unconfirmed', 'owner-gone']);
});

test('confirm: a start time after registration began is unconfirmed (not the process we were handed)', async () => {
  const jc = await load();
  const file = join(tmp(), 'jobs.jsonl');
  const job = jc.registerPending({ pid: 4242, kind: 'agy', logFile: 'x', startedAt: T0, title: 't' }, { file, now: NOW });
  const outcome = await jc.confirm(job.id, { file, probeAll: batch(alive(isoAt(T0 + 10))), now: NOW, stillOwned: owned });
  assert.deepEqual([outcome.identity, outcome.reason], ['unconfirmed', 'started-after-registration']);
});

test('confirm: a start time equal to registration began is accepted (not later)', async () => {
  const jc = await load();
  const file = join(tmp(), 'jobs.jsonl');
  const job = jc.registerPending({ pid: 4242, kind: 'agy', logFile: 'x', startedAt: T0, title: 't' }, { file, now: NOW });
  const outcome = await jc.confirm(job.id, { file, probeAll: batch(alive(isoAt(T0))), now: NOW, stillOwned: owned });
  assert.equal(outcome.identity, 'confirmed');
});

test('confirm: an unreadable start time is unconfirmed (start-time-unreadable)', async () => {
  const jc = await load();
  const file = join(tmp(), 'jobs.jsonl');
  const job = jc.registerPending({ pid: 4242, kind: 'agy', logFile: 'x', startedAt: T0, title: 't' }, { file, now: NOW });
  const outcome = await jc.confirm(job.id, { file, probeAll: batch(alive('not a time')), now: NOW, stillOwned: owned });
  assert.deepEqual([outcome.identity, outcome.reason], ['unconfirmed', 'start-time-unreadable']);
});

test('confirm: an owner handle that no longer holds the child is unconfirmed (owner-gone)', async () => {
  const jc = await load();
  const file = join(tmp(), 'jobs.jsonl');
  const job = jc.registerPending({ pid: 4242, kind: 'agy', logFile: 'x', startedAt: T0, title: 't' }, { file, now: NOW });
  const outcome = await jc.confirm(job.id, { file, probeAll: ALIVE_FP, now: NOW, stillOwned: () => false });
  assert.deepEqual([outcome.identity, outcome.reason], ['unconfirmed', 'owner-gone']);
});

test('confirm: without an owner handle nothing is confirmed (fail closed: no-owner-handle)', async () => {
  const jc = await load();
  const file = join(tmp(), 'jobs.jsonl');
  const job = jc.registerPending({ pid: 4242, kind: 'agy', logFile: 'x', startedAt: T0, title: 't' }, { file, now: NOW });
  const outcome = await jc.confirm(job.id, { file, probeAll: ALIVE_FP, now: NOW });
  assert.deepEqual([outcome.identity, outcome.reason], ['unconfirmed', 'no-owner-handle']);
});

test('confirm: past the register bound it records unconfirmed without probing', async () => {
  const jc = await load();
  const file = join(tmp(), 'jobs.jsonl');
  const job = jc.registerPending({ pid: 4242, kind: 'agy', logFile: 'x', startedAt: T0, title: 't' }, { file, now: NOW });
  let probes = 0;
  const probeAll = async (pids) => { probes += 1; return new Map(pids.map((p) => [p, alive(FP)()])); };
  const outcome = await jc.confirm(job.id, { file, probeAll, now: clock([T0 + jc.REGISTER_PROBE_TOTAL_MS + 1]), stillOwned: owned });
  assert.equal(probes, 0);
  assert.deepEqual([outcome.identity, outcome.reason], ['unconfirmed', 'register-bound-passed']);
});

// ---- Reviewer's reuse regressions: a reused pid must never read RUNNING, and stop must refuse ----

test('reuse 10 ms after registration: the owner is gone and the pid now runs a newer process: unconfirmed, never RUNNING, stop refuses', async () => {
  const jc = await load();
  const file = join(tmp(), 'jobs.jsonl');
  const job = jc.registerPending({ pid: 4242, kind: 'agy', logFile: 'x', startedAt: T0, title: 'reuse-10ms' }, { file, now: NOW });
  const reused = batch(alive(isoAt(T0 + 10)));
  const outcome = await jc.confirm(job.id, { file, probeAll: reused, now: NOW, stillOwned: () => false });
  assert.equal(outcome.identity, 'unconfirmed');
  const reg = jc.get(job.id, { file });
  assert.equal(await jc.status(reg, { probeAll: ALIVE_FP, now: NOW }), 'UNCONFIRMED', 'stays UNCONFIRMED even if the pid later reports the original start');
  const kills = [];
  const r = await jc.stop(reg, { file, probeAll: ALIVE_FP, now: NOW, selfPid: 1234, kill: (pid) => kills.push(pid) });
  assert.equal(r.stopped, false);
  assert.match(r.reason, /unconfirmed/);
  assert.equal(kills.length, 0);
});

test('reuse several seconds after registration: a confirmed job whose pid now runs a newer process reads EXITED, and stop refuses', async () => {
  const jc = await load();
  const file = join(tmp(), 'jobs.jsonl');
  const job = await launched(jc, file, { title: 'reuse-5s' });
  assert.equal(await jc.status(jc.get(job.id, { file }), { probeAll: ALIVE_FP, now: NOW }), 'RUNNING');
  const reused = batch(alive(isoAt(T0 + 5000)));
  const reg = jc.get(job.id, { file });
  assert.equal(await jc.status(reg, { probeAll: reused, now: NOW }), 'EXITED', 'the original start time is gone: the original process exited');
  const kills = [];
  const r = await jc.stop(reg, { file, probeAll: reused, now: NOW, selfPid: 1234, kill: (pid) => kills.push(pid) });
  assert.equal(r.stopped, false);
  assert.match(r.reason, /EXITED/);
  assert.equal(kills.length, 0);
});

test('unconfirmed is permanent: a later confirm returns the recorded outcome and status stays UNCONFIRMED', async () => {
  const jc = await load();
  const file = join(tmp(), 'jobs.jsonl');
  const job = jc.registerPending({ pid: 4242, kind: 'agy', logFile: 'x', startedAt: T0, title: 't' }, { file, now: NOW });
  await jc.confirm(job.id, { file, probeAll: batch(dead), now: NOW, stillOwned: owned });
  let probes = 0;
  const probeAll = async (pids) => { probes += 1; return new Map(pids.map((p) => [p, alive(FP)()])); };
  const again = await jc.confirm(job.id, { file, probeAll, now: NOW, stillOwned: owned });
  assert.equal(again.identity, 'unconfirmed');
  assert.equal(probes, 0);
  assert.equal(await jc.status(jc.get(job.id, { file }), { probeAll, now: NOW }), 'UNCONFIRMED');
});

test('a pending job reads PENDING within the register bound and UNCONFIRMED after it', async () => {
  const jc = await load();
  const file = join(tmp(), 'jobs.jsonl');
  const job = jc.registerPending({ pid: 4242, kind: 'agy', logFile: 'x', startedAt: T0, title: 't' }, { file, now: NOW });
  const within = jc.get(job.id, { file });
  assert.equal(await jc.status(within, { probeAll: ALIVE_FP, now: () => T0 + 1000 }), 'PENDING');
  assert.equal(await jc.status(within, { probeAll: ALIVE_FP, now: () => T0 + jc.REGISTER_PROBE_TOTAL_MS + 1 }), 'UNCONFIRMED');
});

// ---- Status ----

test('status: confirmed, live, same start time is RUNNING; dead is EXITED; a probe that cannot answer is UNKNOWN', async () => {
  const jc = await load();
  const file = join(tmp(), 'jobs.jsonl');
  const job = await launched(jc, file);
  const reg = jc.get(job.id, { file });
  assert.equal(await jc.status(reg, { probeAll: ALIVE_FP, now: NOW }), 'RUNNING');
  assert.equal(await jc.status(reg, { probeAll: batch(dead), now: NOW }), 'EXITED');
  assert.equal(await jc.status(reg, { probeAll: batch(unknown), now: NOW }), 'UNKNOWN');
  assert.equal(await jc.status(reg, { probeAll: async () => { throw new Error('probe broke'); }, now: NOW }), 'UNKNOWN');
  assert.equal(await jc.status(reg, { probeAll: async () => new Map(), now: NOW }), 'UNKNOWN', 'a pid missing from the answer is not evidence of death');
});

test('status: a job object without an identity record and without a fingerprint is UNKNOWN even when alive', async () => {
  const jc = await load();
  const job = { id: 'j-nofp', pid: 4242, kind: 'agy', logFile: 'x', startedAt: T0, title: 't', startFingerprint: null };
  assert.equal(await jc.status(job, { probeAll: ALIVE_FP, now: NOW }), 'UNKNOWN');
});

test('statusAll: 20 confirmed jobs cost exactly one batched probe call that asks for all 20 pids', async () => {
  const jc = await load();
  const file = join(tmp(), 'jobs.jsonl');
  const jobs = [];
  for (let i = 0; i < 20; i += 1) {
    jobs.push(await launched(jc, file, { pid: 1000 + i, title: 'j' + i }));
  }
  let calls = 0;
  let asked = [];
  const probeAll = async (pids) => {
    calls += 1;
    asked = pids;
    return new Map(pids.map((p) => [p, { alive: true, fingerprint: FP }]));
  };
  const statuses = await jc.statusAll(jobs.map((j) => jc.get(j.id, { file })), { probeAll, now: NOW });
  assert.equal(calls, 1);
  assert.equal(asked.length, 20);
  assert.deepEqual(statuses, new Array(20).fill('RUNNING'));
});

test('status: two confirmed jobs on the same pid with different fingerprints give [RUNNING, EXITED]', async () => {
  const jc = await load();
  const jobA = { id: 'job-a', pid: 4242, kind: 'agy', logFile: 'x', startedAt: T0, identity: 'confirmed', startFingerprint: FP };
  const jobB = { id: 'job-b', pid: 4242, kind: 'agy', logFile: 'x', startedAt: T0, identity: 'confirmed', startFingerprint: isoAt(T0 - 1000) };
  const s = await jc.statusAll([jobA, jobB], { probeAll: ALIVE_FP, now: NOW });
  assert.deepEqual(s, ['RUNNING', 'EXITED']);
});

// ---- Watch ----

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
  const after = jc.watch(job, { from: first.next, id: first.id, anchor: first.anchor });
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

// ---- Follow-up ----

test('followUp: codex-app runs codex_send.py with an argv array; tricky text arrives as one literal argument', async () => {
  const jc = await load();
  const file = join(tmp(), 'jobs.jsonl');
  const stub = writeStub('codex-stub.mjs');
  await launched(jc, file, { kind: 'codex-app', threadId: 'thr-1' });
  const job = jc.list({ file }).jobs[0];
  const tricky = 'say "hi"\nthen `rm -rf x` ; $(whoami) | cat \'q\' && echo é';
  const plan = await jc.followUp(job, tricky, {
    file, probeAll: ALIVE_FP, now: NOW, env: { AESOP_PEER_PYTHON: process.execPath, AESOP_PEER_CODEX_SEND: stub },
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
  await launched(jc, file, { kind: 'codex-app', threadId: 'thr-1' });
  const job = jc.list({ file }).jobs[0];
  const env = { AESOP_PEER_PYTHON: process.execPath, AESOP_PEER_CODEX_SEND: stub };
  for (const text of ['-rf', '--help']) {
    const plan = await jc.followUp(job, text, { file, probeAll: ALIVE_FP, now: NOW, env });
    const run = spawnSync(plan.command, plan.args, { encoding: 'utf8' });
    assert.equal(run.status, 0);
    assert.deepEqual(JSON.parse(run.stdout).argv, ['--thread', 'thr-1', `--message=${text}`]);
  }
});

test('followUp: agy runs console_send.py send <pid> <file>; the message file carries the text exactly', async () => {
  const jc = await load();
  const file = join(tmp(), 'jobs.jsonl');
  const stub = writeStub('agy-stub.mjs');
  await launched(jc, file, { pid: 77648, kind: 'agy', title: 'agy' });
  const job = jc.list({ file }).jobs[0];
  const text = 'run tests; then `ls` $(date) | wc';
  const messagePath = join(tmp(), 'msg.txt');
  const plan = await jc.followUp(job, text, {
    file, probeAll: ALIVE_FP, now: NOW, env: { AESOP_PEER_PYTHON: process.execPath, AESOP_PEER_CONSOLE_SEND: stub }, messagePath,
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
  await launched(jc, file, { pid: 77648, kind: 'agy', title: 'agy' });
  const job = jc.list({ file }).jobs[0];
  for (const text of ['line one\nline two', 'line one\r\nline two', 'café']) {
    const plan = await jc.followUp(job, text, { file, probeAll: ALIVE_FP, now: NOW, env: {} });
    assert.equal(plan.refused, true);
    assert.equal(plan.command, undefined);
    assert.match(plan.reason, /one printable ASCII line/);
  }
});

test('followUp: a headless one-shot codex worker has no follow-up channel and says so', async () => {
  const jc = await load();
  const file = join(tmp(), 'jobs.jsonl');
  await launched(jc, file, { pid: 9, kind: 'codex-exec', title: 'once' });
  const job = jc.list({ file }).jobs[0];
  const plan = await jc.followUp(job, 'hello', { file, probeAll: ALIVE_FP, now: NOW, env: {} });
  assert.equal(plan.unsupported, true);
  assert.equal(plan.command, undefined);
  assert.match(plan.reason, /headless one-shot/);
});

test('followUp: an unknown kind is unsupported, never guessed', async () => {
  const jc = await load();
  const file = join(tmp(), 'jobs.jsonl');
  await launched(jc, file, { pid: 9, kind: 'mystery', title: 'm' });
  const job = jc.list({ file }).jobs[0];
  const plan = await jc.followUp(job, 'hi', { file, probeAll: ALIVE_FP, now: NOW, env: {} });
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
    const reason = await call(jc, { id: 'not-registered', pid: 4242 }, { file, probeAll: ALIVE_FP, now: NOW, selfPid: 1234, kills });
    assert.match(reason, /not registered/);
    assert.equal(kills.length, 0);
  });

  test(`${verb} refuses a job whose pid does not match the registered pid`, async () => {
    const jc = await load();
    const file = join(tmp(), 'jobs.jsonl');
    const kills = [];
    const job = await launched(jc, file);
    const reason = await call(jc, { id: job.id, pid: 999999 }, { file, probeAll: ALIVE_FP, now: NOW, selfPid: 1234, kills });
    assert.match(reason, /does not match the registered pid/);
    assert.equal(kills.length, 0);
  });

  test(`${verb} refuses a confirmed job whose pid is now reported dead (EXITED)`, async () => {
    const jc = await load();
    const file = join(tmp(), 'jobs.jsonl');
    const kills = [];
    const job = await launched(jc, file);
    const reason = await call(jc, jc.get(job.id, { file }), { file, probeAll: batch(dead), now: NOW, selfPid: 1234, kills });
    assert.match(reason, /EXITED/);
    assert.equal(kills.length, 0);
  });

  test(`${verb} refuses a reserved pid 1 found in the registry (the reserved guard is reached)`, async () => {
    const jc = await load();
    const file = join(tmp(), 'jobs.jsonl');
    const kills = [];
    appendFileSync(file, `${JSON.stringify({ type: 'job', id: 'job-pid1', pid: 1, kind: 'agy', logFile: 'x', startedAt: T0, title: 'init', identity: 'confirmed', startFingerprint: FP })}\n`);
    const reason = await call(jc, { id: 'job-pid1', pid: 1 }, { file, probeAll: ALIVE_FP, now: NOW, selfPid: 1234, kills });
    assert.match(reason, /reserved/);
    assert.equal(kills.length, 0);
  });

  test(`${verb} refuses a reserved pid 0 found in the registry (the reserved guard is reached)`, async () => {
    const jc = await load();
    const file = join(tmp(), 'jobs.jsonl');
    const kills = [];
    appendFileSync(file, `${JSON.stringify({ type: 'job', id: 'job-pid0', pid: 0, kind: 'agy', logFile: 'x', startedAt: T0, title: 'zero', identity: 'confirmed', startFingerprint: FP })}\n`);
    const reason = await call(jc, { id: 'job-pid0', pid: 0 }, { file, probeAll: ALIVE_FP, now: NOW, selfPid: 1234, kills });
    assert.match(reason, /reserved/);
    assert.equal(kills.length, 0);
  });

  test(`${verb} refuses the TUI's own pid`, async () => {
    const jc = await load();
    const file = join(tmp(), 'jobs.jsonl');
    const kills = [];
    const job = await launched(jc, file);
    const reason = await call(jc, job, { file, probeAll: ALIVE_FP, now: NOW, selfPid: 4242, kills });
    assert.match(reason, /own pid/);
    assert.equal(kills.length, 0);
  });

  test(`${verb} refuses a confirmed job whose pid now runs a different process (EXITED, the original is gone)`, async () => {
    const jc = await load();
    const file = join(tmp(), 'jobs.jsonl');
    const kills = [];
    const job = await launched(jc, file);
    const reason = await call(jc, jc.get(job.id, { file }), { file, probeAll: batch(alive(isoAt(T0 + 5000))), now: NOW, selfPid: 1234, kills });
    assert.match(reason, /EXITED/);
    assert.equal(kills.length, 0);
  });

  test(`${verb} refuses a confirmed job when the probe throws (UNKNOWN, fail closed)`, async () => {
    const jc = await load();
    const file = join(tmp(), 'jobs.jsonl');
    const kills = [];
    const job = await launched(jc, file);
    const reason = await call(jc, jc.get(job.id, { file }), { file, probeAll: async () => { throw new Error('probe broke'); }, now: NOW, selfPid: 1234, kills });
    assert.match(reason, /UNKNOWN/);
    assert.equal(kills.length, 0);
  });

  test(`${verb} refuses an unconfirmed job with the reason that its identity is unconfirmed`, async () => {
    const jc = await load();
    const file = join(tmp(), 'jobs.jsonl');
    const kills = [];
    const job = jc.registerPending({ pid: 4242, kind: 'agy', logFile: 'x', startedAt: T0, title: 't' }, { file, now: NOW });
    await jc.confirm(job.id, { file, probeAll: batch(unknown), now: NOW, stillOwned: owned });
    const reason = await call(jc, jc.get(job.id, { file }), { file, probeAll: ALIVE_FP, now: NOW, selfPid: 1234, kills });
    assert.match(reason, /identity is unconfirmed/);
    assert.equal(kills.length, 0);
  });

  test(`${verb} refuses a pending job with the reason that its identity is pending`, async () => {
    const jc = await load();
    const file = join(tmp(), 'jobs.jsonl');
    const kills = [];
    const job = jc.registerPending({ pid: 4242, kind: 'agy', logFile: 'x', startedAt: T0, title: 't' }, { file, now: NOW });
    const reason = await call(jc, job, { file, probeAll: ALIVE_FP, now: () => T0 + 1000, selfPid: 1234, kills });
    assert.match(reason, /identity is pending/);
    assert.equal(kills.length, 0);
  });
}

// ---- Stop ----

test('stop of a RUNNING job calls kill once with the pid and tree, and records the stop', async () => {
  const jc = await load();
  const file = join(tmp(), 'jobs.jsonl');
  const kills = [];
  const job = await launched(jc, file);
  const r = await jc.stop(jc.get(job.id, { file }), { file, probeAll: ALIVE_FP, now: () => 999, selfPid: 1234, kill: (pid, o) => { kills.push([pid, o]); return 'tree'; } });
  assert.equal(r.stopped, true);
  assert.equal(kills.length, 1);
  assert.equal(kills[0][0], 4242);
  assert.equal(kills[0][1].tree, true);
  const after = jc.get(job.id, { file });
  assert.equal(after.stoppedAt, 999);
  assert.equal(after.stopOk, true);
});

test('stop passes the recorded process group to kill and reports the group scope', async () => {
  const jc = await load();
  const file = join(tmp(), 'jobs.jsonl');
  const kills = [];
  const job = jc.registerPending({ pid: 4242, pgid: 4242, kind: 'agy', logFile: 'x', startedAt: T0, title: 'g' }, { file, now: NOW });
  await jc.confirm(job.id, { file, probeAll: ALIVE_FP, now: NOW, stillOwned: owned });
  const r = await jc.stop(jc.get(job.id, { file }), { file, probeAll: ALIVE_FP, now: NOW, selfPid: 1234, kill: (pid, o) => { kills.push(o); return 'group'; } });
  assert.equal(r.stopped, true);
  assert.equal(r.scope, 'group');
  assert.equal(r.note, undefined);
  assert.equal(kills[0].pgid, 4242);
});

test('stop with no recorded process group reports the pid scope and says children may survive', async () => {
  const jc = await load();
  const file = join(tmp(), 'jobs.jsonl');
  const job = await launched(jc, file);
  const r = await jc.stop(jc.get(job.id, { file }), { file, probeAll: ALIVE_FP, now: NOW, selfPid: 1234, kill: () => 'pid' });
  assert.equal(r.stopped, true);
  assert.equal(r.scope, 'pid');
  assert.match(r.note, /children may survive/);
});

test('a failing kill is reported and recorded as not stopped', async () => {
  const jc = await load();
  const file = join(tmp(), 'jobs.jsonl');
  const job = await launched(jc, file);
  const r = await jc.stop(jc.get(job.id, { file }), { file, probeAll: ALIVE_FP, now: NOW, selfPid: 1234, kill: () => { throw new Error('access denied'); } });
  assert.equal(r.stopped, false);
  assert.match(r.reason, /access denied/);
  assert.equal(jc.get(job.id, { file }).stopOk, false);
});

test('stop with the default kill stops a child this test spawned and records it (probe injected)', async () => {
  const jc = await load();
  const file = join(tmp(), 'jobs.jsonl');
  const child = spawnSleeper();
  try {
    const job = await jc.register({ pid: child.pid, kind: 'agy', logFile: 'x', startedAt: T0, title: 'sleeper' },
      { file, probeAll: ALIVE_FP, now: NOW, stillOwned: ownedBy(child) });
    const r = await jc.stop(jc.get(job.id, { file }), { file, probeAll: ALIVE_FP, now: NOW, selfPid: 1234 });
    assert.equal(r.stopped, true);
    assert.equal(r.scope, process.platform === 'win32' ? 'tree' : 'pid');
    await exited(child);
    assert.equal(jc.get(job.id, { file }).stopOk, true);
  } finally {
    if (child.exitCode === null && child.signalCode === null) child.kill();
  }
});

// Real process group, real grandchild. POSIX only: Windows stops the tree with taskkill /T (covered by the test above).
test('POSIX group stop kills the worker and its grandchild (real processes)', { skip: process.platform === 'win32' ? 'process-group semantics are POSIX-only; Windows uses taskkill /T' : false }, async () => {
  const jc = await load();
  const file = join(tmp(), 'jobs.jsonl');
  const code = [
    "const { spawn } = require('node:child_process');",
    "const gc = spawn(process.execPath, ['-e', 'setTimeout(() => {}, 60000)'], { stdio: 'ignore' });",
    "process.stdout.write(String(gc.pid) + '\\n');",
    'setTimeout(() => {}, 60000);',
  ].join('\n');
  const child = spawn(process.execPath, ['-e', code], { detached: true, stdio: ['ignore', 'pipe', 'ignore'] });
  try {
    const grandchildPid = await new Promise((resolve, reject) => {
      child.stdout.once('data', (d) => resolve(Number(String(d).trim())));
      child.once('error', reject);
    });
    const isAlive = (pid) => {
      try { process.kill(pid, 0); return true; } catch (err) { return err.code === 'EPERM'; }
    };
    assert.equal(isAlive(grandchildPid), true);
    const job = jc.registerPending({ pid: child.pid, pgid: child.pid, kind: 'agy', logFile: 'x', startedAt: T0, title: 'group' }, { file, now: NOW });
    const outcome = await jc.confirm(job.id, { file, probeAll: ALIVE_FP, now: NOW, stillOwned: ownedBy(child) });
    assert.equal(outcome.identity, 'confirmed');
    const r = await jc.stop(jc.get(job.id, { file }), { file, probeAll: ALIVE_FP, now: NOW, selfPid: process.pid });
    assert.equal(r.stopped, true);
    assert.equal(r.scope, 'group');
    await exited(child);
    const until = Date.now() + 15000;
    while (isAlive(grandchildPid) && Date.now() < until) await pause(100);
    assert.equal(isAlive(grandchildPid), false, 'the grandchild must not survive a group stop');
  } finally {
    if (child.exitCode === null && child.signalCode === null) child.kill();
  }
});

// ---- The one real-probe test ----

const REAL_PROBE_BOUND_MS = 90000;
test('real probe: a live own child is confirmed and RUNNING; EXITED once gone', async () => {
  const jc = await load();
  const file = join(tmp(), 'jobs.jsonl');
  const child = spawnSleeper();
  try {
    const job = jc.registerPending({ pid: child.pid, kind: 'agy', logFile: 'x', startedAt: Date.now(), title: 'sleeper' }, { file });
    const began = Date.now();
    const outcome = await jc.confirm(job.id, { file, stillOwned: ownedBy(child) });
    const took = Date.now() - began;
    assert.ok(took <= jc.REGISTER_PROBE_TOTAL_MS + 2000, `confirm took ${took} ms, over the register bound`);
    // Unknown is a failure, never a pass: an unknown answer means the real probe did not answer for a live own child.
    assert.equal(outcome.identity, 'confirmed', `a live own child must confirm through the real probe; got ${outcome.identity} (${outcome.reason})`);
    const until = Date.now() + REAL_PROBE_BOUND_MS;
    let s = await jc.status(jc.get(job.id, { file }), { file });
    while (s !== 'RUNNING' && Date.now() < until) {
      await pause(250);
      s = await jc.status(jc.get(job.id, { file }), { file });
    }
    assert.equal(s, 'RUNNING', `a confirmed live child must read RUNNING, got ${s}`);
    child.kill();
    await exited(child);
    const gone = Date.now() + REAL_PROBE_BOUND_MS;
    let after = await jc.status(jc.get(job.id, { file }), { file });
    while (after !== 'EXITED' && Date.now() < gone) {
      await pause(250);
      after = await jc.status(jc.get(job.id, { file }), { file });
    }
    assert.equal(after, 'EXITED');
  } finally {
    if (child.exitCode === null && child.signalCode === null) child.kill();
  }
});

// ---- Probe mappers: captured Windows output and format-derived POSIX output ----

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

// ---- Mutant target: decideIdentity must consult stillOwned() before it confirms ----
test('a probe that says alive and early is NOT enough on its own: the owner handle must still hold the child', async () => {
  const jc = await load();
  const file = join(tmp(), 'jobs.jsonl');
  const job = jc.registerPending({ pid: 4242, kind: 'agy', logFile: 'x', startedAt: T0, title: 't' }, { file, now: NOW });
  const outcome = await jc.confirm(job.id, { file, probeAll: ALIVE_FP, now: NOW, stillOwned: () => false });
  assert.equal(outcome.identity, 'unconfirmed');
  assert.equal(outcome.reason, 'owner-gone');
});

test('Windows coarse Date.now lagging behind precise GetProcessTimes within one 15.625ms tick still confirms live own child', async () => {
  const jc = await load();
  assert.equal(typeof jc.preciseWallNow, 'function', 'preciseWallNow helper must be exported');
  assert.equal(jc.preciseWallNow({ coarseNow: () => T0, preciseNow: () => T0 + 14.2, platform: 'win32' }), T0 + 14);
  assert.equal(jc.preciseWallNow({ coarseNow: () => T0, preciseNow: () => T0 + 5000, platform: 'win32' }), T0);
  assert.equal(jc.preciseWallNow({ coarseNow: () => T0, preciseNow: () => T0 + 14.2, platform: 'linux' }), T0);

  const file = join(tmp(), 'jobs.jsonl');
  const job = jc.registerPending(
    { pid: 4242, kind: 'agy', logFile: 'x', startedAt: T0, title: 'skew-ok' },
    { file, now: () => jc.preciseWallNow({ coarseNow: () => T0, preciseNow: () => T0 + 14.2, platform: 'win32' }) },
  );
  const withinQuantum = await jc.confirm(job.id, { file, probeAll: batch(alive(isoAt(T0 + 12))), now: NOW, stillOwned: owned });
  assert.equal(withinQuantum.identity, 'confirmed');

  const file2 = join(tmp(), 'jobs2.jsonl');
  const job2 = jc.registerPending(
    { pid: 4243, kind: 'agy', logFile: 'x', startedAt: T0, title: 'skew-too-far' },
    { file: file2, now: () => jc.preciseWallNow({ coarseNow: () => T0, preciseNow: () => T0 + 14.2, platform: 'win32' }) },
  );
  const beyondQuantum = await jc.confirm(job2.id, { file: file2, probeAll: batch(alive(isoAt(T0 + 50))), now: NOW, stillOwned: owned });
  assert.deepEqual([beyondQuantum.identity, beyondQuantum.reason], ['unconfirmed', 'started-after-registration']);
});

test('Windows real-probe clockSkewMs confirms owned child within skew and rejects beyond skew or owner-gone', async () => {
  const jc = await load();
  assert.equal(typeof jc.WINDOWS_CLOCK_SKEW_MS, 'number');
  assert.equal(jc.resolveConfirmClockSkewMs({ probeAll: jc.defaultProbeAll, platform: 'win32' }), jc.WINDOWS_CLOCK_SKEW_MS);
  assert.equal(jc.resolveConfirmClockSkewMs({ probeAll: () => {}, platform: 'win32' }), 0);

  const ok = jc.decideIdentity(alive(isoAt(T0 + 12))(), { began: T0, owned, clockSkewMs: jc.WINDOWS_CLOCK_SKEW_MS });
  assert.equal(ok.identity, 'confirmed');
  const tooLate = jc.decideIdentity(alive(isoAt(T0 + jc.WINDOWS_CLOCK_SKEW_MS + 1))(), { began: T0, owned, clockSkewMs: jc.WINDOWS_CLOCK_SKEW_MS });
  assert.deepEqual([tooLate.identity, tooLate.reason], ['unconfirmed', 'started-after-registration']);
  const reused = jc.decideIdentity(alive(isoAt(T0 + 12))(), { began: T0, owned: () => false, clockSkewMs: jc.WINDOWS_CLOCK_SKEW_MS });
  assert.deepEqual([reused.identity, reused.reason], ['unconfirmed', 'owner-gone']);
});

test('Windows single clock allowance: precise registration applies zero extra skew while coarse fallback gets one allowance', async () => {
  const jc = await load();
  assert.equal(typeof jc.preciseWallSample, 'function', 'preciseWallSample helper must be exported');
  assert.deepEqual(
    jc.preciseWallSample({ coarseNow: () => T0, preciseNow: () => T0 + 14.2, platform: 'win32' }),
    { time: T0 + 14, precise: true },
  );
  // P1 (:107): an integer mtime equal to coarseNow() (coarse volume) must NOT claim precision; retain skew fallback.
  for (const coarseMtime of [T0, T0 + 10]) {
    const coarseVol = jc.preciseWallSample({ coarseNow: () => T0, preciseNow: () => coarseMtime, platform: 'win32' });
    assert.deepEqual(coarseVol, { time: T0, precise: false });
    const volSkew = jc.resolveConfirmClockSkewMs({ probeAll: jc.defaultProbeAll, platform: 'win32', registeredAtPrecise: coarseVol.precise });
    assert.equal(volSkew, jc.WINDOWS_CLOCK_SKEW_MS);
    assert.equal(jc.decideIdentity(alive(isoAt(T0 + 8))(), { began: coarseVol.time, owned, clockSkewMs: volSkew }).identity, 'confirmed');
  }
  assert.deepEqual(
    jc.preciseWallSample({ coarseNow: () => T0, preciseNow: () => T0 + 5000, platform: 'win32' }),
    { time: T0, precise: false },
  );
  assert.deepEqual(
    jc.preciseWallSample({ coarseNow: () => T0, preciseNow: () => Number.NaN, platform: 'win32' }),
    { time: T0, precise: false },
  );

  // Single-allowance rule: precise registration must NOT receive another WINDOWS_CLOCK_SKEW_MS on top,
  // even when an explicit clockSkewMs override is passed to confirm().
  assert.equal(
    jc.resolveConfirmClockSkewMs({ probeAll: jc.defaultProbeAll, platform: 'win32', registeredAtPrecise: true }),
    0,
  );
  assert.equal(
    jc.resolveConfirmClockSkewMs({ probeAll: jc.defaultProbeAll, platform: 'win32', registeredAtPrecise: true, clockSkewMs: 20 }),
    0,
  );
  assert.equal(
    jc.resolveConfirmClockSkewMs({ probeAll: jc.defaultProbeAll, platform: 'win32', registeredAtPrecise: false }),
    jc.WINDOWS_CLOCK_SKEW_MS,
  );

  // Explicit clockSkewMs override on a precise registration must NOT double the allowance in confirm().
  const explicitFile = join(tmp(), 'jobs-precise-explicit.jsonl');
  const seededPrecise = {
    type: 'job',
    id: 'job-precise-explicit',
    pid: 4246,
    kind: 'agy',
    logFile: 'x',
    startedAt: T0,
    title: 'explicit-skew-override',
    registeredAt: T0 + 15,
    registeredAtPrecise: true,
    identity: 'pending',
  };
  appendFileSync(explicitFile, `${JSON.stringify(seededPrecise)}\n`);
  const explicitOutcome = await jc.confirm(seededPrecise.id, {
    file: explicitFile,
    probeAll: batch(alive(isoAt(T0 + 30))),
    now: NOW,
    stillOwned: owned,
    clockSkewMs: 20,
  });
  assert.deepEqual([explicitOutcome.identity, explicitOutcome.reason], ['unconfirmed', 'started-after-registration']);

  // Backward wall-clock adjustment proof: stale performance.timeOrigin + performance.now()
  // ahead of current wall time MUST be ignored; preciseWallSample uses live kernel wall time
  // (sampleWindowsKernelWallMs) and leaves no probe files behind.
  assert.equal(typeof jc.sampleWindowsKernelWallMs, 'function', 'sampleWindowsKernelWallMs helper must be exported');
  const probeDir = tmp();
  const kernelMs = jc.sampleWindowsKernelWallMs(probeDir);
  assert.equal(Number.isFinite(kernelMs), true);
  assert.equal(readdirSync(probeDir).filter((n) => n.startsWith('.aesop-clk-')).length, 0);

  const file = join(tmp(), 'jobs-precise.jsonl');
  const originalNow = globalThis.performance.now;
  const originalOrigin = globalThis.performance.timeOrigin;
  const restorePerf = () => {
    Object.defineProperty(globalThis.performance, 'now', { value: originalNow, configurable: true });
    Object.defineProperty(globalThis.performance, 'timeOrigin', { value: originalOrigin, configurable: true });
  };
  const realDateNow = Date.now;
  try {
    // Simulate a 10ms backward wall-clock step: Date.now() moved to T0 while startup-anchored
    // performance.timeOrigin + performance.now() stayed 14.2ms ahead (T0 + 14.2).
    // Real kernel wall time does NOT agree with performance.now(), so registerPending must
    // NOT adopt T0 + 15 from performance.timeOrigin + performance.now().
    Date.now = () => T0;
    Object.defineProperty(globalThis.performance, 'timeOrigin', { value: T0, configurable: true });
    Object.defineProperty(globalThis.performance, 'now', { value: () => 14.2, configurable: true });
    const job = jc.registerPending(
      { pid: 4244, kind: 'agy', logFile: 'x', startedAt: T0, title: 'no-perf-drift' },
      { file },
    );
    assert.equal(job.registeredAt, T0);
    if (process.platform === 'win32') {
      assert.notEqual(job.registeredAtPrecise, true);
    }

    // P2 (:105): floor sub-ms sample to Date.parse() ms precision so T0 + 0.2 -> T0 and rejects a T0 + 1 start.
    const afterStep = jc.preciseWallSample({ coarseNow: () => T0, preciseNow: () => T0 + 0.2, platform: 'win32' });
    assert.deepEqual(afterStep, { time: T0, precise: true });
    const afterStepDecision = jc.decideIdentity(alive(isoAt(T0 + 1))(), {
      began: afterStep.time,
      owned,
      clockSkewMs: jc.resolveConfirmClockSkewMs({
        probeAll: jc.defaultProbeAll,
        platform: 'win32',
        registeredAtPrecise: afterStep.precise,
      }),
    });
    assert.deepEqual([afterStepDecision.identity, afterStepDecision.reason], ['unconfirmed', 'started-after-registration']);

    // P2 (:519): register() must forward clockSkewMs to confirm() identically to registerPending() + confirm().
    const regSkewFile = join(tmp(), 'jobs-register-skew.jsonl');
    const regWithSkew = await jc.register(
      { pid: 4247, kind: 'agy', logFile: 'x', startedAt: T0, title: 'register-skew-forward' },
      { file: regSkewFile, probeAll: batch(alive(isoAt(T0 + 8))), now: () => T0, stillOwned: owned, clockSkewMs: 10 },
    );
    assert.equal(regWithSkew.identity, 'confirmed');
    const regZeroSkew = await jc.register(
      { pid: 4248, kind: 'agy', logFile: 'x', startedAt: T0, title: 'register-skew-zero' },
      { file: regSkewFile, probeAll: batch(alive(isoAt(T0 + 5))), now: () => T0, stillOwned: owned, clockSkewMs: 0 },
    );
    assert.deepEqual([regZeroSkew.identity, regZeroSkew.identityReason], ['unconfirmed', 'started-after-registration']);

    // Custom coarse now fallback gets one allowance (WINDOWS_CLOCK_SKEW_MS = 20), not double.
    const coarseFile = join(tmp(), 'jobs-coarse.jsonl');
    const coarseJob = jc.registerPending(
      { pid: 4245, kind: 'agy', logFile: 'x', startedAt: T0, title: 'coarse-fallback' },
      { file: coarseFile, now: () => T0 },
    );
    assert.notEqual(coarseJob.registeredAtPrecise, true);
    const coarseSkew = jc.resolveConfirmClockSkewMs({
      probeAll: jc.defaultProbeAll,
      platform: 'win32',
      registeredAtPrecise: coarseJob.registeredAtPrecise === true,
    });
    assert.equal(coarseSkew, jc.WINDOWS_CLOCK_SKEW_MS);
    const withinSingle = jc.decideIdentity(alive(isoAt(T0 + 12))(), {
      began: coarseJob.registeredAt,
      owned,
      clockSkewMs: coarseSkew,
    });
    assert.equal(withinSingle.identity, 'confirmed');
    const pastSingle = jc.decideIdentity(alive(isoAt(T0 + 21))(), {
      began: coarseJob.registeredAt,
      owned,
      clockSkewMs: coarseSkew,
    });
    assert.deepEqual([pastSingle.identity, pastSingle.reason], ['unconfirmed', 'started-after-registration']);
  } finally {
    Date.now = realDateNow;
    restorePerf();
  }
});
