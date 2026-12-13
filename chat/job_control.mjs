// Job control for workers the chat TUI launched: a durable registry, identity, status, log watch, follow-up and stop.
// Node built-ins only (zero dependencies). Every probe, kill, clock and owner handle is injectable.
//
// Identity is decided ONCE, at registration, by the process that was handed the pid by its launcher:
//   registerPending(entry)  synchronous. Appends an identity:"pending" job record and returns it at once.
//   confirm(jobId, opts)    asynchronous. Appends exactly one outcome record: "confirmed" or "unconfirmed".
//                           Idempotent: a later call returns the recorded outcome and does not probe.
//   register(entry, opts)   convenience: pending, then confirm, then the stored record.
// A job is confirmed only when all of these hold, checked in this order:
//   1. the probe gave a decisive answer within the register bound (retried once, see REGISTER_PROBE_TOTAL_MS);
//   2. the pid is alive (a dead pid is "owner-gone");
//   3. its start time is readable and NOT LATER than registration began (the process was already running when
//      it was handed to us: a start time after that is a different process);
//   4. the owner handle still holds the child (stillOwned() is true at the moment the probe returned). While the
//      launcher has not reported the child's exit, the OS cannot reuse its pid, so this is the strongest evidence.
// There is no later capture: an unconfirmed job is UNCONFIRMED for the life of its record. A job that cannot be
// confirmed is never RUNNING and is never stopped or messaged by pid.
//
// Status: RUNNING (confirmed, alive, same start time) | EXITED (dead, or a confirmed pid now runs a process with a
// different start time: the original is gone) | UNKNOWN (confirmed, but the probe could not answer) | PENDING
// (registered, no outcome yet, within the bound) | UNCONFIRMED (unconfirmed, or pending past the bound).
//
// followUp and stop share one guard (guardJob): registered, same pid, not reserved (0, 1), not our own pid,
// status RUNNING.
//
// Unwired: chat/peer_bus.mjs and chat/cli.mjs do not import this module yet. Slash commands (/jobs, /watch,
// /send, /stop) are a later lane, after PR 1496 lands.
// unwired-ok: staged ahead of its caller (chat/peer_bus.mjs and chat/cli.mjs wire it in a later lane, after PR 1496).

import { execFile, execFileSync } from 'node:child_process';
import { appendFileSync, closeSync, existsSync, fstatSync, mkdirSync, openSync, readFileSync, readSync, statSync, unlinkSync } from 'node:fs';
import { homedir, tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { createHash, randomBytes } from 'node:crypto';

/** Job statuses returned by {@link statusAll} and {@link status}. */
export const STATUS = Object.freeze({
  RUNNING: 'RUNNING',
  EXITED: 'EXITED',
  UNKNOWN: 'UNKNOWN',
  PENDING: 'PENDING',
  UNCONFIRMED: 'UNCONFIRMED',
});

/** Pids that are never signalled: 0 (process group) and 1 (init). The caller's own pid is checked per call. */
const RESERVED_PIDS = new Set([0, 1]);

const WATCH_DEFAULT_MAX_BYTES = 1024 * 1024;
/** Bytes ending at the watch offset that the content anchor hashes. */
const ANCHOR_BYTES = 64;

/**
 * Time limit for one probe call (one powershell.exe or one ps run). The process is killed when it expires and the
 * answer is unknown. Cold PowerShell starts on a loaded Windows runner have exceeded this in CI.
 */
export const PROBE_TIMEOUT_MS = 10000;
/**
 * Bound on the whole registration: one attempt at PROBE_TIMEOUT_MS, then one retry with what is left. Measured from
 * registeredAt. It bounds how long the start-time question can stay open; past it the job is UNCONFIRMED.
 */
export const REGISTER_PROBE_TOTAL_MS = 15000;

/**
 * Windows GetProcessTimes uses KeQuerySystemTimePrecise (100ns QPC wall clock) whereas V8 Date.now() reads
 * coarse GetSystemTimeAsFileTime (15.625ms quantum at default 64 Hz). A child spawned and registered in the
 * same interrupt tick can legitimately carry StartTime slightly ahead of coarse Date.now().
 */
export const WINDOWS_CLOCK_SKEW_MS = 20;

/**
 * Samples live Windows kernel wall time (`KeQuerySystemTimePrecise`) via an ephemeral local file stamp.
 * Unlike `performance.timeOrigin + performance.now()`, this tracks OS wall-clock adjustments immediately and
 * shares the same kernel clock domain as `GetProcessTimes`.
 */
export function sampleWindowsKernelWallMs(dir = tmpdir()) {
  const probe = join(dir, `.aesop-clk-${process.pid}-${randomBytes(4).toString('hex')}`);
  let fd;
  try {
    fd = openSync(probe, 'wx');
    return fstatSync(fd).mtimeMs;
  } catch {
    return Number.NaN;
  } finally {
    if (fd !== undefined) {
      try { closeSync(fd); } catch { /* best effort */ }
      try { unlinkSync(probe); } catch { /* best effort */ }
    }
  }
}

/**
 * Samples wall-clock ms aligned with high-resolution kernel process creation times on Windows
 * when live kernel wall time agrees with coarse Date.now() within one interrupt tick; falls back to coarse Date.now()
 * with `precise: false` on unavailable/divergent readings or to coarse Date.now() on non-Windows.
 */
export function preciseWallSample({
  coarseNow = Date.now,
  preciseNow = sampleWindowsKernelWallMs,
  platform = process.platform,
} = {}) {
  const coarse = coarseNow();
  if (platform !== 'win32') return { time: coarse, precise: true };
  const rawPrecise = preciseNow();
  if (!Number.isFinite(rawPrecise) || Number.isInteger(rawPrecise)) return { time: coarse, precise: false };
  const precise = Math.max(coarse, Math.floor(rawPrecise));
  const ahead = precise - coarse;
  return rawPrecise >= coarse - 1 && ahead <= WINDOWS_CLOCK_SKEW_MS
    ? { time: precise, precise: true }
    : { time: coarse, precise: false };
}

/**
 * Returns a wall-clock ms timestamp aligned with high-resolution kernel process creation times on Windows
 * when live kernel wall time agrees with coarse Date.now() within one interrupt tick; falls back to coarse Date.now()
 * on non-Windows or when the precise sample is unavailable or divergent.
 */
export function preciseWallNow(opts = {}) {
  return preciseWallSample(opts).time;
}

/** Resolves clock-skew tolerance once: 0 when registeredAt already used precise time; otherwise WINDOWS_CLOCK_SKEW_MS for real Windows probes. */
export function resolveConfirmClockSkewMs({
  probeAll,
  platform = process.platform,
  clockSkewMs,
  registeredAtPrecise = false,
} = {}) {
  if (registeredAtPrecise === true) return 0;
  if (typeof clockSkewMs === 'number' && Number.isFinite(clockSkewMs) && clockSkewMs >= 0) return clockSkewMs;
  if (probeAll === defaultProbeAll && platform === 'win32') return WINDOWS_CLOCK_SKEW_MS;
  return 0;
}

/**
 * Registry path: AESOP_JOBS_FILE, else <HOME || USERPROFILE || homedir()>/.aesop/state/chat/jobs.jsonl.
 * Same state directory as the chat activity feed (chat/activity_feed.mjs feedPath). Created lazily by the writer.
 * @param {object} [env]
 * @returns {string}
 */
export function jobsPath(env = process.env) {
  if (env.AESOP_JOBS_FILE) return env.AESOP_JOBS_FILE;
  const home = env.HOME || env.USERPROFILE || homedir();
  return join(home, '.aesop', 'state', 'chat', 'jobs.jsonl');
}

/** Runs a command without a shell. Resolves {code, stdout, stderr}; code is null when it never ran to an exit. */
function runCommand(cmd, args, timeoutMs = PROBE_TIMEOUT_MS) {
  return new Promise((resolve) => {
    execFile(cmd, args, { encoding: 'utf8', timeout: timeoutMs, windowsHide: true, maxBuffer: 1 << 20 },
      (err, stdout, stderr) => {
        if (!err) {
          resolve({ code: 0, stdout: stdout || '', stderr: stderr || '' });
          return;
        }
        resolve({ code: typeof err.code === 'number' ? err.code : null, stdout: stdout || '', stderr: stderr || '' });
      });
  });
}

/**
 * Start-time probe for many pids in ONE process query. Returns Map(pid -> {alive, fingerprint}).
 * alive:true with the start time; alive:false only on positive evidence (the process list was read and the pid is
 * absent); alive:null when the probe failed or that pid's start time could not be read.
 * Windows: one powershell.exe call over the process list. Elsewhere: one `ps` call.
 * @param {number[]} pids
 * @param {{timeoutMs?: number}} [o] time limit for the one query (default PROBE_TIMEOUT_MS)
 * @returns {Promise<Map<number, {alive: boolean|null, fingerprint: string|null}>>}
 */
export async function defaultProbeAll(pids, { timeoutMs = PROBE_TIMEOUT_MS } = {}) {
  const ids = [...new Set(pids)].filter((p) => Number.isInteger(p) && p > 0);
  if (ids.length === 0) return new Map();
  if (process.platform === 'win32') return mapWindowsProbe(ids, await runWindowsQuery(ids, timeoutMs));
  return mapPosixProbe(ids, await runPosixQuery(ids, timeoutMs));
}

/** The Windows probe script: one PowerShell pass over the process list, one output line per pid. */
export function windowsProbeScript(ids) {
  return [
    `$ids = @(${ids.join(',')})`,
    '$all = Get-Process -ErrorAction SilentlyContinue',
    'if (-not $all) { exit 3 }',
    'foreach ($id in $ids) { $p = $all | Where-Object { $_.Id -eq $id } | Select-Object -First 1; if ($null -eq $p) { "$id|GONE" } else { try { "$id|" + $p.StartTime.ToUniversalTime().ToString("o") } catch { "$id|ERR" } } }',
  ].join('; ');
}

/**
 * Runs the Windows query (one powershell.exe call). Returns the raw {code, stdout, stderr}; no interpretation.
 * @param {number[]} ids positive integers
 * @param {number} [timeoutMs]
 */
export function runWindowsQuery(ids, timeoutMs = PROBE_TIMEOUT_MS) {
  return runCommand('powershell.exe', ['-NoProfile', '-NonInteractive', '-Command', windowsProbeScript(ids)], timeoutMs);
}

/**
 * PURE. Maps the Windows query's exit status and stdout to Map(pid -> {alive, fingerprint}) for EVERY requested pid.
 * - non-zero exit, or no output at all: every pid is alive:null (unknown).
 * - "<pid>|GONE": alive:false (positive evidence: the list was read and the pid is absent).
 * - "<pid>|ERR" (start time could not be read, e.g. the System process): alive:null, never false.
 * - "<pid>|<ISO time>": alive:true with that fingerprint.
 * - a requested pid with no valid line (missing or malformed): alive:null.
 * @param {number[]} ids
 * @param {{code: number|null, stdout: string}} r
 * @returns {Map<number, {alive: boolean|null, fingerprint: string|null}>}
 */
export function mapWindowsProbe(ids, { code, stdout }) {
  const table = new Map();
  const unknown = { alive: null, fingerprint: null };
  if (code !== 0) {
    for (const id of ids) table.set(id, unknown);
    return table;
  }
  for (const line of stdout.split(/\r?\n/)) {
    const m = /^(\d+)\|(.*)$/.exec(line.trim());
    if (!m) continue;
    const id = Number(m[1]);
    const v = m[2];
    if (v === 'GONE') table.set(id, { alive: false, fingerprint: null });
    else if (v === 'ERR' || v === '') table.set(id, unknown);
    else table.set(id, { alive: true, fingerprint: v });
  }
  for (const id of ids) {
    if (!table.has(id)) table.set(id, unknown);
  }
  return table;
}

/** Runs the POSIX query (one `ps` call). Returns the raw {code, stdout, stderr}; no interpretation. */
export function runPosixQuery(ids, timeoutMs = PROBE_TIMEOUT_MS) {
  return runCommand('ps', ['-o', 'pid=,lstart=', '-p', ids.join(',')], timeoutMs);
}

/**
 * PURE. Maps `ps -o pid=,lstart= -p ...` exit status and stdout to Map(pid -> {alive, fingerprint}).
 * - exit 1 with empty stdout and stderr means none of the pids exist: every pid is alive:false.
 * - any other non-zero exit: every pid is alive:null (unknown).
 * - a line that does not parse makes the whole answer unknown (fail closed: it could hide a live pid).
 * - a listed pid is alive:true with its start time; an absent pid under a successful ps is alive:false.
 * @param {number[]} ids
 * @param {{code: number|null, stdout: string, stderr: string}} r
 * @returns {Map<number, {alive: boolean|null, fingerprint: string|null}>}
 */
export function mapPosixProbe(ids, { code, stdout, stderr }) {
  const table = new Map();
  const unknown = { alive: null, fingerprint: null };
  const noneListed = code === 1 && stderr.trim() === '' && stdout.trim() === '';
  if (code !== 0 && !noneListed) {
    for (const id of ids) table.set(id, unknown);
    return table;
  }
  for (const line of stdout.split(/\r?\n/)) {
    if (line.trim() === '') continue;
    const m = /^\s*(\d+)\s+(\S.*)$/.exec(line);
    if (!m) {
      for (const id of ids) table.set(id, unknown);
      return table;
    }
    table.set(Number(m[1]), { alive: true, fingerprint: m[2].trim() });
  }
  for (const id of ids) {
    if (!table.has(id)) table.set(id, { alive: false, fingerprint: null });
  }
  return table;
}

/**
 * Stops a process or its tree. Returns the scope it reached:
 * - 'tree': Windows, taskkill /T /F (the whole tree).
 * - 'group': POSIX, SIGTERM to the process group, only when the job was launched as its group leader (pgid === pid).
 * - 'pid': only the pid. Children in the group may survive; the caller is told.
 * Throws when the signal fails.
 * @param {number} pid
 * @param {{tree: boolean, pgid?: number}} o
 * @returns {'tree'|'group'|'pid'}
 */
export function defaultKill(pid, { tree, pgid }) {
  if (process.platform === 'win32') {
    if (tree) {
      execFileSync('taskkill', ['/PID', String(pid), '/T', '/F'], { windowsHide: true, stdio: 'ignore', timeout: 15000 });
      return 'tree';
    }
    process.kill(pid, 'SIGTERM');
    return 'pid';
  }
  if (tree && pgid === pid) {
    process.kill(-pid, 'SIGTERM');
    return 'group';
  }
  process.kill(pid, 'SIGTERM');
  return 'pid';
}

/** True when the file exists, is non-empty, and its last byte is not a newline. */
function endsWithoutNewline(file) {
  if (!existsSync(file)) return false;
  const size = statSync(file).size;
  if (size === 0) return false;
  const fd = openSync(file, 'r');
  try {
    const b = Buffer.alloc(1);
    readSync(fd, b, 0, 1, size - 1);
    return b[0] !== 0x0a;
  } finally {
    closeSync(fd);
  }
}

/**
 * Appends one JSON line in a single write. A torn tail (no final newline) is terminated first. A racing writer can
 * add one blank line this way; readers skip blank lines and do not count them as damage.
 */
function appendLine(file, record) {
  mkdirSync(dirname(file), { recursive: true });
  const lead = endsWithoutNewline(file) ? '\n' : '';
  appendFileSync(file, `${lead}${JSON.stringify(record)}\n`);
}

/** Parses the registry. Lines that are not job, outcome or stop records are damaged: counted and numbered. */
function readRegistry(file) {
  const damaged = { count: 0, lines: [] };
  if (!existsSync(file)) return { records: [], damaged };
  const records = [];
  readFileSync(file, 'utf8').split('\n').forEach((line, index) => {
    if (line.trim() === '') return;
    let rec = null;
    try {
      rec = JSON.parse(line);
    } catch { /* not JSON */ }
    if (rec && typeof rec === 'object' && (rec.type === 'job' || rec.type === 'outcome' || rec.type === 'stop')) {
      records.push(rec);
    } else {
      damaged.count += 1;
      damaged.lines.push(index + 1);
    }
  });
  return { records, damaged };
}

/**
 * Lists registered jobs. The first outcome per job is applied: 'confirmed' sets startFingerprint; 'unconfirmed'
 * sets identityReason. Stop results are merged in (stoppedAt, stopOk).
 * @param {{file?: string}} [o]
 * @returns {{jobs: object[], damaged: {count: number, lines: number[]}}}
 */
export function list({ file = jobsPath() } = {}) {
  const { records, damaged } = readRegistry(file);
  const jobs = new Map();
  for (const r of records) {
    if (r.type === 'job') jobs.set(r.id, { ...r });
  }
  const decided = new Set();
  for (const r of records) {
    if (r.type !== 'outcome' || !jobs.has(r.id) || decided.has(r.id)) continue;
    decided.add(r.id);
    const job = jobs.get(r.id);
    job.identity = r.identity;
    if (r.identity === 'confirmed') job.startFingerprint = r.fingerprint;
    else job.identityReason = r.reason;
  }
  for (const r of records) {
    if (r.type === 'stop' && jobs.has(r.id)) {
      const job = jobs.get(r.id);
      job.stoppedAt = r.at;
      job.stopOk = r.ok;
    }
  }
  return { jobs: [...jobs.values()], damaged };
}

/**
 * Returns one job by id, or undefined.
 * @param {string} id
 * @param {{file?: string}} [o]
 */
export function get(id, o = {}) {
  return list(o).jobs.find((j) => j.id === id);
}

const isPositiveInt = (v) => Number.isInteger(v) && v > 0;

/** Rejects a registration the module cannot make sense of. Throws with a message; never writes. */
function validateEntry(entry) {
  const { pid, kind, logFile, startedAt, pgid, spawnedAt } = entry;
  if (!isPositiveInt(pid) || RESERVED_PIDS.has(pid)) {
    throw new Error(`register: pid must be a positive integer other than 1, got ${String(pid)}`);
  }
  if (typeof kind !== 'string' || kind === '') throw new Error('register: kind must be a non-empty string');
  if (typeof logFile !== 'string' || logFile === '') throw new Error('register: logFile must be a non-empty string');
  if (!Number.isFinite(startedAt)) throw new Error('register: startedAt must be a finite epoch-millisecond number');
  if (pgid !== undefined && !isPositiveInt(pgid)) throw new Error(`register: pgid must be a positive integer, got ${String(pgid)}`);
  if (spawnedAt !== undefined && !Number.isFinite(spawnedAt)) throw new Error('register: spawnedAt must be a finite epoch-millisecond number');
}

/**
 * Appends the pending job record and returns it at once. Synchronous: the TUI can show the job before any probe runs.
 * @param {{pid: number, kind: string, logFile: string, startedAt: number, title: string, threadId?: string,
 *   pgid?: number, spawnedAt?: number}} entry
 *   pgid: the process group the launcher started the worker in (the worker leads it). spawnedAt: when the launcher
 *   spawned it (recorded for audit; the decision does not use it).
 * @param {{file?: string, now?: Function}} [o] now() is the registration clock (default preciseWallNow)
 * @returns {object} the pending job record, with id and registeredAt
 */
export function registerPending(entry, { file = jobsPath(), now = preciseWallNow } = {}) {
  validateEntry(entry);
  const { pid, kind, logFile, startedAt, title, threadId, pgid, spawnedAt } = entry;
  const sample = now === preciseWallNow ? preciseWallSample() : { time: now(), precise: false };
  const job = {
    type: 'job',
    id: `job-${Date.now().toString(36)}-${randomBytes(3).toString('hex')}`,
    pid,
    kind,
    logFile,
    startedAt,
    title,
    registeredAt: sample.time,
    identity: 'pending',
    ...(sample.precise ? { registeredAtPrecise: true } : {}),
    ...(threadId === undefined ? {} : { threadId }),
    ...(pgid === undefined ? {} : { pgid }),
    ...(spawnedAt === undefined ? {} : { spawnedAt }),
  };
  appendLine(file, job);
  return job;
}

/** One probe call with a time limit. A throw or a missing pid is undefined (unknown). */
async function probeOnce(probeAll, pid, timeoutMs) {
  try {
    return (await probeAll([pid], { timeoutMs })).get(pid);
  } catch {
    return undefined;
  }
}

/** True when the answer is decisive: the pid is known to be alive or known to be gone. */
const decisive = (answer) => !!answer && (answer.alive === true || answer.alive === false);

/**
 * PURE. The identity decision for one probe answer. Checks run in this order; the first failure decides.
 * @param {object|undefined} answer the probe's answer for the job's pid
 * @param {{began: number, owned?: Function, clockSkewMs?: number}} o began: registeredAt; owned: the owner handle's stillOwned()
 * @returns {{identity: 'confirmed', fingerprint: string} | {identity: 'unconfirmed', reason: string}}
 */
export function decideIdentity(answer, { began, owned, clockSkewMs = 0 }) {
  if (!decisive(answer)) return { identity: 'unconfirmed', reason: 'probe-timeout' };
  if (answer.alive === false) return { identity: 'unconfirmed', reason: 'owner-gone' };
  const started = Date.parse(answer.fingerprint);
  if (Number.isNaN(started)) return { identity: 'unconfirmed', reason: 'start-time-unreadable' };
  if (started > began + clockSkewMs) return { identity: 'unconfirmed', reason: 'started-after-registration' };
  if (typeof owned !== 'function') return { identity: 'unconfirmed', reason: 'no-owner-handle' };
  if (owned() !== true) return { identity: 'unconfirmed', reason: 'owner-gone' };
  return { identity: 'confirmed', fingerprint: answer.fingerprint };
}

/** Calls in flight in this process, keyed by registry file and job id, so concurrent calls share one decision. */
const inFlight = new Map();

/**
 * Decides a pending job's identity once and records exactly one outcome. Idempotent: when an outcome is already
 * recorded it is returned and nothing is probed or appended. Concurrent calls in one process share one decision.
 * Only the registering process calls this, so there is no cross-process race to arbitrate.
 * @param {string} jobId
 * @param {{file?: string, probeAll?: Function, now?: Function, stillOwned?: Function, clockSkewMs?: number}} [o]
 *   stillOwned: the owner handle's check that the launcher has not reported the child's exit.
 * @returns {Promise<{identity: 'confirmed', fingerprint: string} | {identity: 'unconfirmed', reason: string}>}
 */
export async function confirm(jobId, {
  file = jobsPath(),
  probeAll = defaultProbeAll,
  now = preciseWallNow,
  stillOwned,
  clockSkewMs,
} = {}) {
  const key = `${file}\n${jobId}`;
  if (inFlight.has(key)) return inFlight.get(key);
  const run = (async () => {
    const job = get(jobId, { file });
    if (!job) throw new Error(`confirm: no job ${jobId} in the registry`);
    if (job.identity !== 'pending') {
      return job.identity === 'confirmed'
        ? { identity: 'confirmed', fingerprint: job.startFingerprint }
        : { identity: 'unconfirmed', reason: job.identityReason };
    }
    const deadline = job.registeredAt + REGISTER_PROBE_TOTAL_MS;
    let decision;
    if (now() >= deadline) {
      decision = { identity: 'unconfirmed', reason: 'register-bound-passed' };
    } else {
      let answer = await probeOnce(probeAll, job.pid, PROBE_TIMEOUT_MS);
      if (!decisive(answer)) {
        const left = deadline - now();
        if (left > 0) answer = await probeOnce(probeAll, job.pid, left);
      }
      const skewMs = resolveConfirmClockSkewMs({
        probeAll,
        clockSkewMs,
        registeredAtPrecise: job.registeredAtPrecise === true,
      });
      decision = decideIdentity(answer, { began: job.registeredAt, owned: stillOwned, clockSkewMs: skewMs });
    }
    appendLine(file, { type: 'outcome', id: jobId, ...decision, at: now() });
    return decision;
  })();
  inFlight.set(key, run);
  try {
    return await run;
  } finally {
    inFlight.delete(key);
  }
}

/**
 * Convenience: registerPending, then confirm, then the stored record (identity 'confirmed' or 'unconfirmed').
 * Never throws for a probe failure: an undecidable start time is recorded as unconfirmed.
 * @returns {Promise<object>}
 */
export async function register(entry, { file = jobsPath(), probeAll = defaultProbeAll, now = preciseWallNow, stillOwned, clockSkewMs } = {}) {
  const job = registerPending(entry, { file, now });
  await confirm(job.id, { file, probeAll, now, stillOwned, clockSkewMs });
  return get(job.id, { file });
}

/**
 * PURE. Status of one job from its registry state and its pid's probe answer. Identity decides first.
 * @param {object} job
 * @param {object|undefined} p the probe answer for job.pid
 * @param {number} nowMs the status clock
 * @returns {{status: string, confirmed: boolean}}
 */
function statusOf(job, p, nowMs) {
  if (job.identity === 'unconfirmed') return { status: STATUS.UNCONFIRMED, confirmed: false };
  if (job.identity === 'pending') {
    const pastBound = nowMs - job.registeredAt > REGISTER_PROBE_TOTAL_MS;
    return { status: pastBound ? STATUS.UNCONFIRMED : STATUS.PENDING, confirmed: false };
  }
  const fp = job.startFingerprint;
  if (typeof fp !== 'string' || fp === '') return { status: STATUS.UNKNOWN, confirmed: false };
  if (!p || p.alive === null || p.alive === undefined) return { status: STATUS.UNKNOWN, confirmed: true };
  if (p.alive === false) return { status: STATUS.EXITED, confirmed: true };
  // A live pid with a different start time is a different process: the confirmed original has exited.
  return { status: p.fingerprint === fp ? STATUS.RUNNING : STATUS.EXITED, confirmed: true };
}

/**
 * Statuses for many jobs from ONE batched probe call. A probe that throws, or a pid missing from its answer, is
 * UNKNOWN for a confirmed job (never EXITED).
 * @param {object[]} jobs
 * @param {{probeAll?: Function, now?: Function}} [o]
 * @returns {Promise<string[]>} one status per job, in order
 */
export async function statusAll(jobs, { probeAll = defaultProbeAll, now = Date.now } = {}) {
  let table;
  try {
    table = await probeAll([...new Set(jobs.map((j) => j.pid))]);
  } catch {
    table = new Map();
  }
  return jobs.map((job) => statusOf(job, table.get(job.pid), now()).status);
}

/**
 * Status of one job. Thin wrapper over {@link statusAll} (one batched probe).
 * @param {object} job
 * @param {{probeAll?: Function, now?: Function}} [o]
 * @returns {Promise<string>}
 */
export async function status(job, o = {}) {
  const [s] = await statusAll([job], o);
  return s;
}

/**
 * The single guard for every action that touches a registered process (followUp and stop both call it).
 * Refuses unless: the job is registered; the job's pid is the registered pid; the pid is not reserved (0, 1); the
 * pid is not this process's own pid; and the status is RUNNING, which needs a confirmed identity.
 * @param {{id: string, pid: number}} job
 * @param {{file: string, probeAll: Function, selfPid: number, now?: Function}} o
 * @returns {Promise<{ok: true, reg: object} | {ok: false, reason: string}>}
 */
export async function guardJob(job, { file, probeAll, selfPid, now = Date.now }) {
  const reg = get(job?.id, { file });
  if (!reg) return { ok: false, reason: 'job is not registered in this registry' };
  if (job.pid !== reg.pid) return { ok: false, reason: 'job pid does not match the registered pid' };
  if (RESERVED_PIDS.has(reg.pid)) return { ok: false, reason: `pid ${reg.pid} is reserved` };
  if (reg.pid === selfPid) return { ok: false, reason: "pid is the TUI's own pid" };
  const [st] = await statusAll([reg], { probeAll, now });
  if (st === STATUS.RUNNING) return { ok: true, reg };
  if (st === STATUS.UNCONFIRMED) {
    return { ok: false, reason: 'job identity is unconfirmed: it was launched but could not be confirmed; watch its log and stop it from its own window' };
  }
  if (st === STATUS.PENDING) return { ok: false, reason: 'job identity is pending: confirmation has not finished' };
  return { ok: false, reason: `status is ${st}, not RUNNING` };
}

/** Identity of a file for replacement detection: device, inode (file index on Windows) and birth time. */
export function identityOf(st) {
  return `${st.dev}:${st.ino}:${st.birthtimeMs}`;
}

/** Keeps only whole UTF-8 sequences: returns the byte length that ends on a character boundary. */
function completeUtf8Length(buf) {
  for (let k = 1; k <= Math.min(4, buf.length); k += 1) {
    const b = buf[buf.length - k];
    if ((b & 0xc0) === 0x80) continue;
    const need = b >= 0xf0 ? 4 : b >= 0xe0 ? 3 : b >= 0xc0 ? 2 : 1;
    return need > k ? buf.length - k : buf.length;
  }
  return buf.length;
}

/** SHA-256 hex of a byte run. */
function digest(bytes) {
  return createHash('sha256').update(bytes).digest('hex');
}

/**
 * One read that covers the data to return AND up to ANCHOR_BYTES before the offset, so the content check costs
 * no extra syscall. Returns {lead, buf}: buf[0..lead) are the bytes before the offset, buf[lead..) is the data.
 */
function readWindow(file, start, size, maxBytes) {
  const lead = Math.min(ANCHOR_BYTES, start);
  const want = Math.min(Math.max(0, size - start), maxBytes);
  const len = lead + want;
  const buf = Buffer.alloc(len);
  let got = 0;
  if (len > 0) {
    const fd = openSync(file, 'r');
    try {
      got = readSync(fd, buf, 0, len, start - lead);
    } finally {
      closeSync(fd);
    }
  }
  return { lead, buf: buf.subarray(0, got) };
}

/** True when the bytes just before the offset still hash to the anchor the caller stored. */
function anchorHolds(win, start, anchor) {
  const len = anchor?.len;
  if (!Number.isInteger(len) || len < 0 || len > start || len > win.lead || typeof anchor.hash !== 'string') return false;
  const prefix = win.buf.subarray(win.lead - len, win.lead);
  return prefix.length === len && digest(prefix) === anchor.hash;
}

/**
 * Returns new log bytes since an offset plus the cursor to pass back next time: {next, id, anchor}.
 * Three checks decide whether the bytes under the cursor are still the bytes the caller read:
 *  - identity: the caller's `id` (device, inode or Windows file index, birth time) differs from the file's; a
 *    rename-over or a replaced file restarts at 0 with reset:true.
 *  - size: the offset is past the end (shrunk); restarts at 0 with reset:true.
 *  - content anchor: `anchor` is {len, hash} of up to 64 bytes ending at the offset, stored by the previous call.
 *    If those bytes no longer hash the same (a file truncated and rewritten in place, then grown past the old
 *    offset), restarts at 0 with reset:true. Costs no extra syscall: the same read is widened by up to 64 bytes.
 * An offset of 0 has no anchor to check. A missing log is state MISSING. Partial UTF-8 characters at the end
 * are left for the next poll.
 * @param {{logFile: string}} job
 * @param {{from?: number, id?: string, anchor?: {len: number, hash: string}, maxBytes?: number}} [o]
 * @returns {{state: 'OK'|'MISSING', text?: string, next: number, id?: string, anchor?: object, reset?: true}}
 */
export function watch(job, { from = 0, id, anchor, maxBytes = WATCH_DEFAULT_MAX_BYTES } = {}) {
  const file = job.logFile;
  if (typeof file !== 'string' || !existsSync(file)) return { state: 'MISSING', next: from };
  const st = statSync(file);
  const current = identityOf(st);
  let start = from;
  let reset = false;
  if ((id !== undefined && id !== current) || start > st.size) {
    start = 0;
    reset = true;
  }
  let win = readWindow(file, start, st.size, maxBytes);
  if (!reset && start > 0 && anchor !== undefined && !anchorHolds(win, start, anchor)) {
    start = 0;
    reset = true;
    win = readWindow(file, start, st.size, maxBytes);
  }
  const data = win.buf.subarray(win.lead);
  const keep = completeUtf8Length(data);
  const end = win.lead + keep;
  const anchorStart = Math.max(0, end - ANCHOR_BYTES);
  const next = start + keep;
  const result = {
    state: 'OK',
    text: data.subarray(0, keep).toString('utf8'),
    next,
    id: current,
    anchor: { len: end - anchorStart, hash: digest(win.buf.subarray(anchorStart, end)) },
  };
  if (reset) result.reset = true;
  return result;
}

const PRINTABLE_ASCII = /^[\x20-\x7e]+$/;

/**
 * Plan for sending a follow-up message to a registered, RUNNING job. Runs the shared guard first. Returns a
 * command and an argv array for the caller to run with no shell.
 * codex-app: codex_send.py --thread <threadId> --message=<text> (the `=` form keeps text that starts with "-"
 * from being parsed as a flag).
 * agy: console_send.py send <pid> <file>. console_send takes a file, so the plan returns
 * `message: {path, content}`; the caller writes it before running and deletes it after. Multi-line and non-ASCII
 * text is REFUSED, not split.
 * codex-exec (headless one-shot) and unknown kinds return {unsupported: true, reason}.
 * @param {{id: string, pid: number}} job
 * @param {string} text
 * @param {{file?: string, probeAll?: Function, selfPid?: number, now?: Function, env?: object, messagePath?: string}} [o]
 * @returns {Promise<{command?: string, args?: string[], unsupported?: true, refused?: true, reason?: string,
 *   message?: {path: string, content: string}}>}
 */
export async function followUp(job, text, {
  file = jobsPath(),
  probeAll = defaultProbeAll,
  selfPid = process.pid,
  now = Date.now,
  env = process.env,
  messagePath,
} = {}) {
  if (typeof text !== 'string' || text.trim() === '') return { refused: true, reason: 'message is empty; nothing sent' };
  const g = await guardJob(job, { file, probeAll, selfPid, now });
  if (!g.ok) return { refused: true, reason: `${g.reason}; nothing sent` };
  const reg = g.reg;
  const py = env.AESOP_PEER_PYTHON || 'python';
  const scriptFor = (key, name) => env[key] || join(homedir(), 'scripts', name);
  if (reg.kind === 'codex-app') {
    if (!reg.threadId) return { refused: true, reason: 'codex-app job has no threadId recorded; nothing sent' };
    return {
      command: py,
      args: [scriptFor('AESOP_PEER_CODEX_SEND', 'codex_send.py'), '--thread', reg.threadId, `--message=${text}`],
    };
  }
  if (reg.kind === 'agy') {
    if (/[\r\n]/.test(text)) {
      return { refused: true, reason: 'agy takes one printable ASCII line (no newlines); nothing sent' };
    }
    if (!PRINTABLE_ASCII.test(text)) {
      return { refused: true, reason: 'agy takes one printable ASCII line (no non-ASCII); nothing sent' };
    }
    const path = messagePath || join(tmpdir(), `aesop-job-msg-${reg.id}.txt`);
    return {
      command: py,
      args: [scriptFor('AESOP_PEER_CONSOLE_SEND', 'console_send.py'), 'send', String(reg.pid), path],
      message: { path, content: text },
    };
  }
  if (reg.kind === 'codex-exec') {
    return { unsupported: true, reason: 'codex-exec is a headless one-shot worker with no follow-up channel' };
  }
  return { unsupported: true, reason: `kind ${String(reg.kind)} has no follow-up channel` };
}

/**
 * Stops a job this registry started, through the shared guard. On POSIX the process group is signalled when the job
 * was launched as its group leader (pgid recorded and equal to pid); otherwise only the pid, and the result says that
 * children may survive. Records the stop in the registry.
 * @param {{id: string, pid: number}} job
 * @param {{file?: string, probeAll?: Function, kill?: Function, selfPid?: number, now?: Function}} [o]
 * @returns {Promise<{stopped: boolean, scope?: string, note?: string, reason?: string}>}
 */
export async function stop(job, {
  file = jobsPath(),
  probeAll = defaultProbeAll,
  kill = defaultKill,
  selfPid = process.pid,
  now = Date.now,
} = {}) {
  const g = await guardJob(job, { file, probeAll, selfPid, now });
  if (!g.ok) return { stopped: false, reason: `${g.reason}; nothing stopped` };
  const { reg } = g;
  const opts = reg.pgid === undefined ? { tree: true } : { tree: true, pgid: reg.pgid };
  let scope;
  try {
    scope = kill(reg.pid, opts);
  } catch (err) {
    appendLine(file, { type: 'stop', id: reg.id, pid: reg.pid, at: now(), ok: false });
    return { stopped: false, reason: `kill failed: ${err.message}` };
  }
  appendLine(file, { type: 'stop', id: reg.id, pid: reg.pid, at: now(), ok: true });
  const result = { stopped: true, scope };
  if (scope === 'pid') result.note = 'no process group was recorded for this job: children may survive';
  return result;
}
