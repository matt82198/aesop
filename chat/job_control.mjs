// Job control for workers the chat TUI launched: a durable registry, status, log watch, follow-up and stop.
// Node built-ins only (zero dependencies). Every process probe, kill and sender is injectable so tests use
// fakes; the default probe and kill touch only the pid they are given.
//
// Pid-reuse guard: each job records the process start time at registration. A live pid whose start time
// differs is a different process, so its status is UNKNOWN and it is never stopped. A job whose pid is gone
// is EXITED. A probe that cannot answer is UNKNOWN (fail closed).
//
// Unwired: chat/peer_bus.mjs and chat/cli.mjs do not import this module yet. Slash commands (/jobs, /watch,
// /send, /stop) are a later lane, after PR 1496 lands.

import { execFileSync } from 'node:child_process';
import { appendFileSync, existsSync, mkdirSync, openSync, closeSync, readFileSync, readSync, statSync } from 'node:fs';
import { homedir, tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { randomBytes } from 'node:crypto';

/** Job statuses returned by {@link status}. */
export const STATUS = Object.freeze({ RUNNING: 'RUNNING', EXITED: 'EXITED', UNKNOWN: 'UNKNOWN' });

/** Pids that are never stopped: 0 (process group), 1 (init), and the caller's own pid (checked at stop time). */
const RESERVED_PIDS = new Set([0, 1]);

const WATCH_DEFAULT_MAX_BYTES = 1024 * 1024;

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

/**
 * Reads the start-time fingerprint of a pid. Returns alive:false when the pid is gone, alive:null when the
 * question could not be answered (fail closed). Only the integer pid reaches the command line.
 * @param {number} pid
 * @returns {{alive: boolean|null, fingerprint: string|null}}
 */
export function defaultProbe(pid) {
  if (!Number.isInteger(pid) || pid <= 0) return { alive: false, fingerprint: null };
  const opts = { encoding: 'utf8', timeout: 8000, windowsHide: true, stdio: ['ignore', 'pipe', 'ignore'] };
  try {
    const out = process.platform === 'win32'
      ? execFileSync('powershell.exe', ['-NoProfile', '-NonInteractive', '-Command',
        `(Get-Process -Id ${pid} -ErrorAction Stop).StartTime.ToUniversalTime().ToString('o')`], opts)
      : execFileSync('ps', ['-o', 'lstart=', '-p', String(pid)], opts);
    const fingerprint = out.trim();
    return fingerprint === '' ? { alive: false, fingerprint: null } : { alive: true, fingerprint };
  } catch (err) {
    // A command that ran and returned non-zero means no such process. Anything else (spawn failure, timeout)
    // is unknown, never "dead".
    if (typeof err.status === 'number') return { alive: false, fingerprint: null };
    return { alive: null, fingerprint: null };
  }
}

/**
 * Stops a process. Default: on Windows `taskkill /T /F` (whole tree); elsewhere SIGTERM to the process group
 * when the pid leads one, else to the pid. Throws when the stop fails.
 * @param {number} pid
 * @param {{tree: boolean}} o
 */
export function defaultKill(pid, { tree }) {
  if (process.platform === 'win32' && tree) {
    execFileSync('taskkill', ['/PID', String(pid), '/T', '/F'], { windowsHide: true, stdio: 'ignore', timeout: 15000 });
    return;
  }
  if (tree) {
    try {
      process.kill(-pid, 'SIGTERM');
      return;
    } catch (err) {
      if (err.code !== 'ESRCH') throw err;
    }
  }
  process.kill(pid, 'SIGTERM');
}

/** Appends one JSON line in a single write. Each line is far below the atomic append size. */
function appendLine(file, record) {
  mkdirSync(dirname(file), { recursive: true });
  appendFileSync(file, `${JSON.stringify(record)}\n`);
}

/** Parses the registry into job and stop records; malformed or torn lines are skipped. */
function readRecords(file) {
  if (!existsSync(file)) return [];
  const out = [];
  for (const line of readFileSync(file, 'utf8').split('\n')) {
    if (line.trim() === '') continue;
    try {
      const rec = JSON.parse(line);
      if (rec && typeof rec === 'object' && (rec.type === 'job' || rec.type === 'stop')) out.push(rec);
    } catch { /* torn or foreign line: skip */ }
  }
  return out;
}

/**
 * Lists every registered job, with stop results merged in (stoppedAt, stopOk).
 * @param {{file?: string}} [o]
 * @returns {object[]}
 */
export function list({ file = jobsPath() } = {}) {
  const jobs = new Map();
  for (const rec of readRecords(file)) {
    if (rec.type === 'job') jobs.set(rec.id, { ...rec });
  }
  for (const rec of readRecords(file)) {
    if (rec.type === 'stop' && jobs.has(rec.id)) {
      const job = jobs.get(rec.id);
      job.stoppedAt = rec.at;
      job.stopOk = rec.ok;
    }
  }
  return [...jobs.values()];
}

/**
 * Returns one job by id, or undefined.
 * @param {string} id
 * @param {{file?: string}} [o]
 */
export function get(id, o = {}) {
  return list(o).find((j) => j.id === id);
}

/**
 * Registers a launched job. Records the process start-time fingerprint now, for the pid-reuse guard.
 * @param {{pid: number, kind: string, logFile: string, startedAt: number, title: string, threadId?: string}} entry
 * @param {{file?: string, probe?: Function}} [o]
 * @returns {object} the stored job record
 */
export function register(entry, { file = jobsPath(), probe = defaultProbe } = {}) {
  const { pid, kind, logFile, startedAt, title, threadId } = entry;
  if (!Number.isInteger(pid) || pid <= 0 || RESERVED_PIDS.has(pid)) {
    throw new Error(`register: pid must be a positive integer other than 1, got ${String(pid)}`);
  }
  if (typeof kind !== 'string' || kind === '') throw new Error('register: kind must be a non-empty string');
  if (typeof logFile !== 'string' || logFile === '') throw new Error('register: logFile must be a non-empty string');
  const probed = probe(pid);
  const job = {
    type: 'job',
    id: `job-${Date.now().toString(36)}-${randomBytes(3).toString('hex')}`,
    pid,
    kind,
    logFile,
    startedAt,
    title,
    startFingerprint: probed.alive === true && typeof probed.fingerprint === 'string' ? probed.fingerprint : null,
    ...(threadId === undefined ? {} : { threadId }),
  };
  appendLine(file, job);
  return job;
}

/**
 * Status of a job from its pid and the start fingerprint recorded at registration.
 * RUNNING: pid alive and its start time matches. EXITED: pid gone. UNKNOWN: pid alive but a different process
 * (or no fingerprint recorded), or the probe could not answer.
 * @param {{pid: number, startFingerprint: string|null}} job
 * @param {{probe?: Function}} [o]
 * @returns {string}
 */
export function status(job, { probe = defaultProbe } = {}) {
  const p = probe(job.pid);
  if (p.alive === null || p.alive === undefined) return STATUS.UNKNOWN;
  if (p.alive === false) return STATUS.EXITED;
  if (typeof job.startFingerprint !== 'string' || job.startFingerprint === '') return STATUS.UNKNOWN;
  if (p.fingerprint !== job.startFingerprint) return STATUS.UNKNOWN;
  return STATUS.RUNNING;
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

/**
 * Returns new log bytes since an offset. A missing log is state MISSING (text undefined, next unchanged).
 * An offset past the end (truncated or replaced file) restarts at 0 with reset:true. Partial UTF-8 characters
 * at the end are left for the next poll.
 * @param {{logFile: string}} job
 * @param {{from?: number, maxBytes?: number}} [o]
 * @returns {{state: 'OK'|'MISSING', text?: string, next: number, reset?: boolean}}
 */
export function watch(job, { from = 0, maxBytes = WATCH_DEFAULT_MAX_BYTES } = {}) {
  const file = job.logFile;
  if (typeof file !== 'string' || !existsSync(file)) return { state: 'MISSING', next: from };
  const size = statSync(file).size;
  let start = from;
  let reset = false;
  if (start > size) {
    start = 0;
    reset = true;
  }
  const want = Math.min(size - start, maxBytes);
  const buf = Buffer.alloc(want);
  if (want > 0) {
    const fd = openSync(file, 'r');
    try {
      readSync(fd, buf, 0, want, start);
    } finally {
      closeSync(fd);
    }
  }
  const keep = completeUtf8Length(buf);
  const result = { state: 'OK', text: buf.subarray(0, keep).toString('utf8'), next: start + keep };
  if (reset) result.reset = true;
  return result;
}

const PRINTABLE_ASCII = /^[\x20-\x7e]+$/;

/**
 * Plan for sending a follow-up message to a job. Pure: it returns the command and an argv array. The caller
 * runs it with no shell. For agy the text goes to a file (console_send.py takes a file), returned as
 * `message: {path, content}`; the caller writes it before running and deletes it after.
 *
 * Kinds: codex-app (codex_send.py --thread <threadId> --message <text>); agy (console_send.py send <pid>
 * <file>, one printable ASCII line, multi-line or non-ASCII is REFUSED, not split). codex-exec (headless
 * one-shot) and any unknown kind return {unsupported: true, reason}.
 *
 * @param {{id: string, pid: number, kind: string, threadId?: string}} job
 * @param {string} text
 * @param {{env?: object, messagePath?: string}} [o]
 * @returns {{command?: string, args?: string[], unsupported?: true, refused?: true, reason?: string,
 *   message?: {path: string, content: string}}}
 */
export function followUp(job, text, { env = process.env, messagePath } = {}) {
  if (typeof text !== 'string' || text.trim() === '') return { refused: true, reason: 'message is empty; nothing sent' };
  const py = env.AESOP_PEER_PYTHON || 'python';
  const scriptFor = (key, name) => env[key] || join(homedir(), 'scripts', name);
  if (job.kind === 'codex-app') {
    if (!job.threadId) return { refused: true, reason: 'codex-app job has no threadId recorded; nothing sent' };
    return {
      command: py,
      args: [scriptFor('AESOP_PEER_CODEX_SEND', 'codex_send.py'), '--thread', job.threadId, '--message', text],
    };
  }
  if (job.kind === 'agy') {
    if (/[\r\n]/.test(text)) {
      return { refused: true, reason: 'agy takes one printable ASCII line (no newlines); nothing sent' };
    }
    if (!PRINTABLE_ASCII.test(text)) {
      return { refused: true, reason: 'agy takes one printable ASCII line (no non-ASCII); nothing sent' };
    }
    const path = messagePath || join(tmpdir(), `aesop-job-msg-${job.id}.txt`);
    return {
      command: py,
      args: [scriptFor('AESOP_PEER_CONSOLE_SEND', 'console_send.py'), 'send', String(job.pid), path],
      message: { path, content: text },
    };
  }
  if (job.kind === 'codex-exec') {
    return { unsupported: true, reason: 'codex-exec is a headless one-shot worker with no follow-up channel' };
  }
  return { unsupported: true, reason: `kind ${String(job.kind)} has no follow-up channel` };
}

/**
 * Stops a job this registry started. Refuses (never kills) when: the job is not registered; its pid differs
 * from the registered pid; the pid is 0, 1 or the TUI's own pid; or its status is not RUNNING (UNKNOWN covers
 * pid reuse). Records the stop in the registry.
 * @param {{id: string, pid: number}} job
 * @param {{file?: string, probe?: Function, kill?: Function, selfPid?: number, now?: Function}} [o]
 * @returns {{stopped: boolean, reason?: string}}
 */
export function stop(job, {
  file = jobsPath(),
  probe = defaultProbe,
  kill = defaultKill,
  selfPid = process.pid,
  now = Date.now,
} = {}) {
  const reg = get(job?.id, { file });
  if (!reg) return { stopped: false, reason: 'job is not registered in this registry; nothing stopped' };
  if (job.pid !== reg.pid) return { stopped: false, reason: 'job pid does not match the registered pid; nothing stopped' };
  if (RESERVED_PIDS.has(reg.pid)) return { stopped: false, reason: `pid ${reg.pid} is reserved; nothing stopped` };
  if (reg.pid === selfPid) return { stopped: false, reason: "pid is the TUI's own pid; nothing stopped" };
  const st = status(reg, { probe });
  if (st !== STATUS.RUNNING) return { stopped: false, reason: `status is ${st}, not RUNNING; nothing stopped` };
  let ok = true;
  let reason;
  try {
    kill(reg.pid, { tree: true });
  } catch (err) {
    ok = false;
    reason = `kill failed: ${err.message}`;
  }
  appendLine(file, { type: 'stop', id: reg.id, pid: reg.pid, at: now(), ok });
  return ok ? { stopped: true } : { stopped: false, reason };
}
