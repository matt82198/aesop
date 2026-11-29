// Job control for workers the chat TUI launched: a durable registry, status, log watch, follow-up and stop.
// Node built-ins only (zero dependencies). Every process probe, kill and sender is injectable so tests use
// fakes; the default probe is one batched query and the default kill touches only the pid it is given.
//
// Status is decided from a start-time fingerprint recorded at registration (pid-reuse guard):
//   RUNNING  pid alive AND its start time equals the recorded fingerprint.
//   EXITED   the probe reported positive evidence that the pid does not exist.
//   UNKNOWN  the probe failed or could not answer, the pid is alive but a different process (fingerprint
//            differs), or no fingerprint was recorded. EXITED is never inferred from a failed probe.
//
// followUp and stop share one guard (guardJob): registered, same pid, not reserved, not our own pid,
// and status RUNNING.
//
// Unwired: chat/peer_bus.mjs and chat/cli.mjs do not import this module yet. Slash commands (/jobs, /watch,
// /send, /stop) are a later lane, after PR 1496 lands.

import { execFile, execFileSync } from 'node:child_process';
import { appendFileSync, closeSync, existsSync, mkdirSync, openSync, readFileSync, readSync, statSync } from 'node:fs';
import { homedir, tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { createHash, randomBytes } from 'node:crypto';

/** Job statuses returned by {@link statusAll} and {@link status}. */
export const STATUS = Object.freeze({ RUNNING: 'RUNNING', EXITED: 'EXITED', UNKNOWN: 'UNKNOWN' });

/** Pids that are never signalled: 0 (process group) and 1 (init). The caller's own pid is checked per call. */
const RESERVED_PIDS = new Set([0, 1]);

const WATCH_DEFAULT_MAX_BYTES = 1024 * 1024;
/** Bytes ending at the watch offset that the content anchor hashes. */
const ANCHOR_BYTES = 64;
const PROBE_TIMEOUT_MS = 10000;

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
function runCommand(cmd, args) {
  return new Promise((resolve) => {
    execFile(cmd, args, { encoding: 'utf8', timeout: PROBE_TIMEOUT_MS, windowsHide: true, maxBuffer: 1 << 20 },
      (err, stdout, stderr) => {
        if (!err) {
          resolve({ code: 0, stdout: stdout || '', stderr: stderr || '' });
          return;
        }
        resolve({ code: typeof err.code === 'number' ? err.code : null, stdout: stdout || '', stderr: stderr || '' });
      });
  });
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
 */
export function runWindowsQuery(ids) {
  return runCommand('powershell.exe', ['-NoProfile', '-NonInteractive', '-Command', windowsProbeScript(ids)]);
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
export function runPosixQuery(ids) {
  return runCommand('ps', ['-o', 'pid=,lstart=', '-p', ids.join(',')]);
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
 * Start-time probe for many pids in ONE process query. Returns Map(pid -> {alive, fingerprint}).
 * alive:true with the start time; alive:false only on positive evidence (the process list was read and the
 * pid is absent); alive:null when the probe failed or that pid's start time could not be read (for example
 * the System process, pid 4). A pid missing from the map is unknown to the caller.
 * Windows: one powershell.exe call over the process list. Elsewhere: one `ps` call.
 * @param {number[]} pids
 * @returns {Promise<Map<number, {alive: boolean|null, fingerprint: string|null}>>}
 */
export async function defaultProbeAll(pids) {
  const ids = [...new Set(pids)].filter((p) => Number.isInteger(p) && p > 0);
  if (ids.length === 0) return new Map();
  if (process.platform === 'win32') return mapWindowsProbe(ids, await runWindowsQuery(ids));
  return mapPosixProbe(ids, await runPosixQuery(ids));
}

/**
 * Stops a process tree. Default: on Windows `taskkill /T /F`; elsewhere SIGTERM to the process group when the
 * pid leads one, else to the pid. Throws when the stop fails.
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

/** Appends one JSON line in a single write. A torn tail (no final newline) is terminated first. */
function appendLine(file, record) {
  mkdirSync(dirname(file), { recursive: true });
  const lead = endsWithoutNewline(file) ? '\n' : '';
  appendFileSync(file, `${lead}${JSON.stringify(record)}\n`);
}

/** Parses the registry. Lines that are not job or stop records are damaged: counted and numbered, never silent. */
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
    if (rec && typeof rec === 'object' && (rec.type === 'job' || rec.type === 'stop')) {
      records.push(rec);
    } else {
      damaged.count += 1;
      damaged.lines.push(index + 1);
    }
  });
  return { records, damaged };
}

/**
 * Lists registered jobs with stop results merged in (stoppedAt, stopOk), and the damaged-line report.
 * @param {{file?: string}} [o]
 * @returns {{jobs: object[], damaged: {count: number, lines: number[]}}}
 */
export function list({ file = jobsPath() } = {}) {
  const { records, damaged } = readRegistry(file);
  const jobs = new Map();
  for (const r of records) {
    if (r.type === 'job') jobs.set(r.id, { ...r });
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

/**
 * Registers a launched job and records its start-time fingerprint for the pid-reuse guard.
 * Choice on a failed probe: register THROWS and stores nothing. A job that cannot be fingerprinted is never
 * stored, so it cannot be stranded as UNKNOWN. A pid the probe reports as not running is stored (EXITED).
 * @param {{pid: number, kind: string, logFile: string, startedAt: number, title: string, threadId?: string}} entry
 * @param {{file?: string, probeAll?: Function}} [o]
 * @returns {Promise<object>} the stored job record
 */
export async function register(entry, { file = jobsPath(), probeAll = defaultProbeAll } = {}) {
  const { pid, kind, logFile, startedAt, title, threadId } = entry;
  if (!Number.isInteger(pid) || pid <= 0 || RESERVED_PIDS.has(pid)) {
    throw new Error(`register: pid must be a positive integer other than 1, got ${String(pid)}`);
  }
  if (typeof kind !== 'string' || kind === '') throw new Error('register: kind must be a non-empty string');
  if (typeof logFile !== 'string' || logFile === '') throw new Error('register: logFile must be a non-empty string');
  let answer;
  try {
    answer = (await probeAll([pid])).get(pid);
  } catch {
    answer = undefined;
  }
  let startFingerprint;
  if (answer && answer.alive === false) {
    startFingerprint = null;
  } else if (answer && answer.alive === true && typeof answer.fingerprint === 'string' && answer.fingerprint !== '') {
    startFingerprint = answer.fingerprint;
  } else {
    throw new Error(`register: could not read the start time of pid ${pid}; job not stored (retry when the probe answers)`);
  }
  const job = {
    type: 'job',
    id: `job-${Date.now().toString(36)}-${randomBytes(3).toString('hex')}`,
    pid,
    kind,
    logFile,
    startedAt,
    title,
    startFingerprint,
    ...(threadId === undefined ? {} : { threadId }),
  };
  appendLine(file, job);
  return job;
}

/**
 * Status for many jobs from ONE batched probe call. A probe that throws, or a pid missing from its answer,
 * is UNKNOWN for that job (never EXITED).
 * @param {object[]} jobs
 * @param {{probeAll?: Function}} [o]
 * @returns {Promise<string[]>} one status per job, in order
 */
export async function statusAll(jobs, { probeAll = defaultProbeAll } = {}) {
  let table;
  try {
    table = await probeAll([...new Set(jobs.map((j) => j.pid))]);
  } catch {
    table = new Map();
  }
  return jobs.map((job) => {
    const p = table.get(job.pid);
    if (!p || p.alive === null || p.alive === undefined) return STATUS.UNKNOWN;
    if (p.alive === false) return STATUS.EXITED;
    if (typeof job.startFingerprint !== 'string' || job.startFingerprint === '') return STATUS.UNKNOWN;
    return p.fingerprint === job.startFingerprint ? STATUS.RUNNING : STATUS.UNKNOWN;
  });
}

/**
 * Status of one job. Thin wrapper over {@link statusAll} (one batched probe).
 * @param {object} job
 * @param {{probeAll?: Function}} [o]
 * @returns {Promise<string>}
 */
export async function status(job, o = {}) {
  const [s] = await statusAll([job], o);
  return s;
}

/**
 * The single guard for every action that touches a registered process (followUp and stop both call it).
 * Refuses unless: the job is registered; the job's pid is the registered pid; the pid is not reserved (0, 1);
 * the pid is not this process's own pid; and the status is RUNNING for that same process.
 * @param {{id: string, pid: number}} job
 * @param {{file: string, probeAll: Function, selfPid: number}} o
 * @returns {Promise<{ok: true, reg: object} | {ok: false, reason: string}>}
 */
export async function guardJob(job, { file, probeAll, selfPid }) {
  const reg = get(job?.id, { file });
  if (!reg) return { ok: false, reason: 'job is not registered in this registry' };
  if (job.pid !== reg.pid) return { ok: false, reason: 'job pid does not match the registered pid' };
  if (RESERVED_PIDS.has(reg.pid)) return { ok: false, reason: `pid ${reg.pid} is reserved` };
  if (reg.pid === selfPid) return { ok: false, reason: "pid is the TUI's own pid" };
  const [st] = await statusAll([reg], { probeAll });
  if (st !== STATUS.RUNNING) return { ok: false, reason: `status is ${st}, not RUNNING` };
  return { ok: true, reg };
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
 * @param {{file?: string, probeAll?: Function, selfPid?: number, env?: object, messagePath?: string}} [o]
 * @returns {Promise<{command?: string, args?: string[], unsupported?: true, refused?: true, reason?: string,
 *   message?: {path: string, content: string}}>}
 */
export async function followUp(job, text, {
  file = jobsPath(),
  probeAll = defaultProbeAll,
  selfPid = process.pid,
  env = process.env,
  messagePath,
} = {}) {
  if (typeof text !== 'string' || text.trim() === '') return { refused: true, reason: 'message is empty; nothing sent' };
  const g = await guardJob(job, { file, probeAll, selfPid });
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
 * Stops a job this registry started, through the shared guard. Records the stop in the registry.
 * @param {{id: string, pid: number}} job
 * @param {{file?: string, probeAll?: Function, kill?: Function, selfPid?: number, now?: Function}} [o]
 * @returns {Promise<{stopped: boolean, reason?: string}>}
 */
export async function stop(job, {
  file = jobsPath(),
  probeAll = defaultProbeAll,
  kill = defaultKill,
  selfPid = process.pid,
  now = Date.now,
} = {}) {
  const g = await guardJob(job, { file, probeAll, selfPid });
  if (!g.ok) return { stopped: false, reason: `${g.reason}; nothing stopped` };
  const { reg } = g;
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
