// Peer bus (v3): the TUI dispatches work to Codex CLI (a visible launch window running codex exec),
// the Codex app (codex_send.py to an explicit thread) and the agy CLI (console_send.py to a pid).
// Every dispatch writes kind:'peer' start/end events to the activity feed, which the TUI tails and draws.
// Peer stdout is captured and discarded: it is never written to the feed, the transcript or the screen.
// Sender command paths are env-overridable (AESOP_PEER_PYTHON, AESOP_PEER_CODEX_SEND, AESOP_PEER_CONSOLE_SEND,
// AESOP_PEER_LAUNCH_TUI) so tests drive the real code path against stubs. Stdlib only.
import { spawn } from 'node:child_process';
import { appendFileSync, createReadStream, existsSync, lstatSync, mkdirSync, mkdtempSync, readFileSync, realpathSync, rmSync, statSync, watch, writeFileSync } from 'node:fs';
import { homedir, tmpdir } from 'node:os';
import { dirname, join, resolve as absolute, relative } from 'node:path';
import { fileURLToPath } from 'node:url';
import { createHash, randomBytes } from 'node:crypto';
import { feedFrames, feedPath, validFeedEvent } from './activity_feed.mjs';
import { peerOutcome } from './peer_format.mjs';

/** Slash commands owned by the peer bus. */
export const PEER_COMMANDS = new Set(['codex', 'codex-app', 'agy', 'peers', 'use']);

/** Defaults written on first use of ~/.aesop/peers.json (or AESOP_PEERS). */
export const DEFAULT_PEERS = Object.freeze({
  codex_app_thread: '01a200cd-7eb3-7281-8bcd-47b29dbe4f39',
  agy_pid: 77648,
  codex_handoff_dir: 'C:/Users/Mattt/Desktop/aesop-tui-handoff/codex-handoffs',
});

const CODEX_TIMEOUT_MS = 6 * 60 * 60 * 1000;

/** A bad peers config: the message names the file. */
export class PeersConfigError extends Error {}
/** A dispatch that is refused before anything is sent; the message starts with "refused:". */
export class PeerRefused extends Error {}
/** A missing, unreadable, or empty worker roster file; the message starts with "ROSTER-MISSING:". */
export class RosterError extends Error {}
/** The roster file exists and was read, but none of its rows is a valid kind; the message names the path and the skipped rows. */
export class RosterEmptyError extends RosterError {}
/** The roster file is over MAX_ROSTER_BYTES and was not parsed; the message names the path and the limit. */
export class RosterTooLargeError extends RosterError {}
/** Largest worker roster file read, in bytes. Larger files are refused before parsing. */
export const MAX_ROSTER_BYTES = 256 * 1024;
/** Roster kinds printed by /peers and `aesop peers` (text and --json) unless `--all` asks for every row. */
export const MAX_PRINTED_KINDS = 50;
/** True when the task has a character a reader can see: after sanitising, something other than whitespace and joiners. */
export function isVisibleTask(text) {
  return /[^\s‌‍]/.test(sanitizeText(text));
}

const homeOf = (env = process.env) => env.HOME || env.USERPROFILE || homedir();
export const peersConfigPath = (env = process.env) => env.AESOP_PEERS || join(homeOf(env), '.aesop', 'peers.json');
export const rosterPath = (env = process.env) => env.WORKER_ROSTER_FILE || join(env.AESOP_HOME || join(homeOf(env), '.claude'), 'docs', 'worker-roster.md');
export const slugifyKind = (kind) => String(kind).trim().toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, '');

/**
 * Removes terminal-hostile characters from text that came from a file: every line-breaking character
 * (CR, LF, VT, FF, NEL, U+2028, U+2029) and tab become a space; other C0/C1 controls (ESC, BEL, ...) are dropped.
 * @param {string} text
 * @returns {string}
 */
export function sanitizeText(text) {
  return String(text)
    .replace(ANSI_SEQUENCE, '')
    .replace(BIDI_AND_ZERO_WIDTH, '')
    .replace(/[\r\n\v\f\u0085\u2028\u2029\t]/g, ' ')
    .replace(/[\x00-\x08\x0e-\x1f\x7f-\x9f]/g, '');
}

/** A whole ANSI escape sequence: CSI, OSC (to BEL or ST), or a two-byte Fe/Fp escape. */
const ANSI_SEQUENCE = /\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-Z\\-_]/g;
// Two rules for invisible characters, stated once for the constants below:
// - Task text keeps U+200C and U+200D (zero-width non-joiner and joiner), because people write with them
//   (family and other ZWJ emoji, Persian spelling). Bidi controls, U+200B, U+2060 and U+FEFF are removed from task text.
// - Identifiers (roster kinds and sender names) allow no invisible characters at all: a roster cell that has one
//   is a malformed row, skipped and reported, never cleaned into a kind.
/** Task-text removals: bidi controls (ALM, LRM/RLM, embeddings, overrides, isolates), U+200B, U+2060, U+FEFF. Joiners are kept. */
const BIDI_AND_ZERO_WIDTH = /[\u061c\u200b\u200e\u200f\u202a-\u202e\u2060\u2066-\u2069\ufeff]/g;
/** Identifier rule: any bidi or zero-width character, joiners included. A roster cell that matches is malformed. */
const INVISIBLE_IDENTIFIER = /[\u061c\u200b-\u200f\u202a-\u202e\u2060\u2066-\u2069\ufeff]/;
/** Any control or escape character: a roster cell that contains one is a malformed row. */
const CONTROL_CHAR = /[\x00-\x1f\x7f-\x9f\u2028\u2029]/;

/**
 * Splits one markdown table row on unescaped pipes; `\|` is a literal pipe inside a cell.
 * @param {string} trimmed a line already trimmed and starting with a pipe
 * @returns {string[]} the trimmed cells
 */
function splitRowCells(trimmed) {
  let s = trimmed.slice(1);
  if (s.endsWith('|') && !s.endsWith('\\|')) s = s.slice(0, -1);
  const cells = [];
  let cur = '';
  for (let i = 0; i < s.length; i += 1) {
    if (s[i] === '\\' && s[i + 1] === '|') { cur += '|'; i += 1; } else if (s[i] === '|') { cells.push(cur.trim()); cur = ''; } else cur += s[i];
  }
  cells.push(cur.trim());
  return cells;
}

/**
 * Parses the worker roster table. Rows that cannot be parsed are not dropped silently: each one is
 * returned in `skipped` with its 1-based physical line number and the reason.
 * @param {string} text
 * @returns {{direction: string|null, rows: Array<{id: string, kind: string, invoke: string, when: string}>, skipped: Array<{line: number, reason: string}>}}
 */
export function parseWorkerRoster(text) {
  let direction = null;
  const rows = [];
  const skipped = [];
  const physical = String(text).split(/\r?\n/);
  for (let n = 0; n < physical.length; n += 1) {
    const line = physical[n];
    const dirMatch = /^\s*direction:\s*(.+?)\s*$/i.exec(line);
    if (dirMatch && direction === null) direction = sanitizeText(dirMatch[1]);
    const trimmed = line.trim();
    if (!trimmed.startsWith('|')) continue;
    const cells = splitRowCells(trimmed);
    if (cells.every((c) => /^:?-{2,}:?$/.test(c))) continue;
    // A control or escape character anywhere in the row makes the whole row malformed: it is reported, never repaired.
    if (cells.some((c) => CONTROL_CHAR.test(c) || INVISIBLE_IDENTIFIER.test(c))) { skipped.push({ line: n + 1, reason: 'a cell has a control, escape, bidi or zero-width character (whole row malformed)' }); continue; }
    const [rawKind, rawInvoke, rawWhen] = cells.map((c) => sanitizeText(c).trim());
    if (rawKind.toLowerCase() === 'kind' && rawInvoke.toLowerCase() === 'invoke') continue;
    if (cells.length !== 3) { skipped.push({ line: n + 1, reason: `${cells.length} cells, expected 3 (write a literal pipe as \\|)` }); continue; }
    const id = slugifyKind(rawKind);
    if (!id || !rawInvoke || !rawWhen) { skipped.push({ line: n + 1, reason: 'empty kind, invoke or when cell' }); continue; }
    rows.push({ id, kind: rawKind, invoke: rawInvoke, when: rawWhen });
  }
  return { direction, rows, skipped };
}

export function loadWorkerRoster(env = process.env) {
  const file = rosterPath(env);
  let size;
  try { size = statSync(file).size; } catch { throw new RosterError(`ROSTER-MISSING: cannot read worker roster at ${file}`); }
  // Refused before any parsing: a roster this large is a mistake, and printing it would flood the screen.
  if (size > MAX_ROSTER_BYTES) throw new RosterTooLargeError(`ROSTER-TOO-LARGE: worker roster at ${file} is ${size} bytes; the limit is ${MAX_ROSTER_BYTES} bytes; not parsed`);
  let text;
  try { text = readFileSync(file, 'utf8'); } catch { throw new RosterError(`ROSTER-MISSING: cannot read worker roster at ${file}`); }
  const { direction, rows, skipped } = parseWorkerRoster(text);
  if (rows.length === 0) throw new RosterEmptyError(`ROSTER-EMPTY: worker roster at ${file} has no valid kind rows; ${skippedSummary(skipped)}`);
  return { file, direction, rows, skipped };
}

/** "N rows skipped (lines a, b)" for a roster whose rows are all malformed or absent. */
function skippedSummary(skipped) {
  const n = skipped.length;
  return `${n} ${n === 1 ? 'row' : 'rows'} skipped${n > 0 ? ` (lines ${skipped.map((s) => s.line).join(', ')})` : ''}`;
}

/** The skipped-row report line, or null when every row parsed. */
function skippedLine(skipped) {
  if (skipped.length === 0) return null;
  return `skipped roster rows: ${skipped.length} (lines ${skipped.map((s) => s.line).join(', ')})`;
}

/**
 * Resolves a /use kind. An exact match (slug or kind text) wins; otherwise a unique `<slug>-` prefix.
 * A query that matches more than one row is refused with the candidate list, never resolved to the first.
 * @param {Array<{id: string, kind: string}>} rows
 * @param {string} rawQuery
 * @returns {{id: string, kind: string}|null} the row, or null when nothing matches
 * @throws {PeerRefused} when the query is ambiguous
 */
export function resolveRosterKind(rows, rawQuery) {
  const q = String(rawQuery ?? '').trim().toLowerCase();
  const qSlug = slugifyKind(q);
  if (!qSlug) return null;
  const candidates = (list) => list.map((r) => `${r.kind} (${r.id})`).join(', ');
  const exact = rows.filter((r) => r.id === qSlug || r.kind.toLowerCase() === q);
  if (exact.length === 1) return exact[0];
  if (exact.length > 1) throw new PeerRefused(`refused: ambiguous worker kind "${rawQuery}" matches ${exact.length} roster rows (${candidates(exact)}); nothing sent`);
  const prefixed = rows.filter((r) => r.id.startsWith(`${qSlug}-`));
  if (prefixed.length === 1) return prefixed[0];
  if (prefixed.length > 1) throw new PeerRefused(`refused: ambiguous worker kind "${rawQuery}" matches ${prefixed.length} roster rows (${candidates(prefixed)}); nothing sent`);
  return null;
}

/** Longest task /use or `aesop post --to orchestrator` accepts, in UTF-8 bytes. Longer input is refused, never truncated. */
export const MAX_TASK_BYTES = 8192;

/** @throws {PeerRefused} when the task is over MAX_TASK_BYTES */
export function assertTaskLength(task) {
  const bytes = Buffer.byteLength(task);
  if (bytes > MAX_TASK_BYTES) throw new PeerRefused(`refused: task is ${bytes} bytes; the limit is ${MAX_TASK_BYTES} bytes (no truncation); nothing sent`);
}

function parseUseArg(arg) {
  const t = String(arg ?? '').trim();
  if (!t) return null;
  if (t[0] === '"' || t[0] === "'") {
    const close = t.indexOf(t[0], 1);
    const [kind, task] = close > 1 ? [t.slice(1, close).trim(), t.slice(close + 1).trim()] : ['', ''];
    return kind && isVisibleTask(task) ? { kind, task } : null;
  }
  const sp = t.search(/\s/);
  const [kind, task] = sp === -1 ? ['', ''] : [t.slice(0, sp).trim(), t.slice(sp + 1).trim()];
  return kind && isVisibleTask(task) ? { kind, task } : null;
}

/**
 * Reads the peers config, creating it with DEFAULT_PEERS on first use. A bad file throws PeersConfigError.
 * @param {object} [env]
 * @returns {{codex_app_thread: string, agy_pid: number, codex_handoff_dir: string}}
 */
export function loadPeersConfig(env = process.env, { createIfMissing = true } = {}) {
  const file = peersConfigPath(env);
  if (!existsSync(file)) {
    if (!createIfMissing) return { ...DEFAULT_PEERS };
    mkdirSync(dirname(file), { recursive: true });
    writeFileSync(file, `${JSON.stringify(DEFAULT_PEERS, null, 2)}\n`);
    return { ...DEFAULT_PEERS };
  }
  let raw;
  try {
    raw = JSON.parse(readFileSync(file, 'utf8'));
  } catch (err) {
    throw new PeersConfigError(`bad peers config ${file}: ${err.message}`);
  }
  const problems = [];
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) {
    problems.push('not a JSON object');
  } else {
    if (typeof raw.codex_app_thread !== 'string') problems.push('codex_app_thread must be a string');
    if (!Number.isInteger(raw.agy_pid) || raw.agy_pid <= 0) problems.push('agy_pid must be a positive integer');
    if (typeof raw.codex_handoff_dir !== 'string' || raw.codex_handoff_dir === '') problems.push('codex_handoff_dir must be a non-empty string');
  }
  if (problems.length > 0) throw new PeersConfigError(`bad peers config ${file}: ${problems.join('; ')}`);
  return { codex_app_thread: raw.codex_app_thread, agy_pid: raw.agy_pid, codex_handoff_dir: raw.codex_handoff_dir };
}

/** Why a /agy message cannot be sent, or null when it is one printable ASCII line. */
function agyRefusal(body) {
  if (/[\r\n]/.test(body)) return 'takes one line (no newlines)';
  if (!/^[\x20-\x7e]+$/.test(body)) return 'takes printable ASCII only';
  if (body.trim() === '') return 'message is empty';
  return null;
}

function assertDispatchable(peer, body, cfg, env) {
  if (!['codex', 'codex-app', 'agy'].includes(peer)) throw new PeerRefused('refused: unknown peer');
  if (typeof body !== 'string' || !body.trim()) throw new PeerRefused('refused: empty peer message');
  if (peer === 'codex-app' && !cfg.codex_app_thread) {
    throw new PeerRefused(`refused: /codex-app has no codex_app_thread in ${peersConfigPath(env)}; nothing sent`);
  }
  if (peer === 'agy') {
    const why = agyRefusal(body);
    if (why) throw new PeerRefused(`refused: /agy ${why}; nothing sent`);
  }
}

/** Forward-slash form for paths written into bash scripts. */
const posix = (p) => p.replace(/\\/g, '/');
const pyCmd = (env) => env.AESOP_PEER_PYTHON || 'python';
const scriptFor = (env, key, name) => env[key] || join(homedir(), 'scripts', name);

function newJobId(peer) {
  return `${peer}-${Date.now().toString(36)}-${randomBytes(2).toString('hex')}`;
}

/** Appends one feed line. A feed failure never propagates; it reports false. */
function writeFeed(env, ev) {
  try {
    if (!validFeedEvent(ev)) return false;
    const file = feedPath(env);
    mkdirSync(dirname(file), { recursive: true });
    appendFileSync(file, `${JSON.stringify(ev)}\n`);
    return true;
  } catch {
    return false;
  }
}

// Approval-only installations also import this module. Load each contract at its consumer.
const contracts = new Map();
function transferContract(name) {
  if (!contracts.has(name)) {
    const url = new URL('../templates/transfer-v1/' + name + '.json', import.meta.url);
    contracts.set(name, JSON.parse(readFileSync(url, 'utf8')));
  }
  return contracts.get(name);
}

function senderReceipt(peer, stdout, stderr, cfg, body) {
  const contract = transferContract('native-return.template');
  const queueRow = new RegExp(contract.queue);
  const sent = stdout.split(/\r?\n/).filter(line => line.startsWith('SENT '));
  if (sent.length !== 1) return null;
  if (peer === 'agy') {
    const console = new RegExp(contract.console).exec(sent[0]);
    return console && console[1] === String(cfg.agy_pid) && console[2] === String(body.trim().length)
      ? 'pid=' + console[1] : null;
  }
  const app = new RegExp(contract.app).exec(sent[0]);
  const queued = [...stdout.split(/\r?\n/), ...stderr.split(/\r?\n/)].filter(line => line.startsWith('Queued message '));
  if (!app || !queued.length) return null;
  return queued.every(line => {
    const row = queueRow.exec(line);
    return row && row[1] === app[1] && row[2] === cfg.codex_app_thread;
  }) ? app[1] : null;
}

/** Capture bounded receipt metadata. Diagnostics stay out of the activity feed. */
function spawnCapture(cmd, args, env, extra) {
  return new Promise((resolve) => {
    const out = [], err = [];
    let size = 0;
    let child;
    try {
      child = spawn(cmd, args, { env: { ...env, ...extra }, windowsHide: true, stdio: ['ignore', 'pipe', 'pipe'] });
    } catch {
      resolve({ code: null, error: 'spawn error' });
      return;
    }
    function collect(chunks, chunk) {
      size += chunk.length;
      if (size <= 65536) chunks.push(chunk);
    }
    child.stdout.on('data', chunk => collect(out, chunk));
    child.stderr.on('data', chunk => collect(err, chunk));
    child.once('error', () => resolve({ code: null, error: 'spawn error' }));
    child.once('close', code => resolve({ code, stdout: Buffer.concat(out).toString('utf8'),
      stderr: Buffer.concat(err).toString('utf8'), overflow: size > 65536 }));
  });
}

/**
 * Resolves with the codex exit code once launch.sh writes <dir>/<job>.exit. Driven by fs.watch on the
 * handoff directory; the existence check runs once after the watch starts, so a file that landed first
 * still completes. The timeout bounds a window that was closed before codex finished.
 */
function waitForExitFile(dir, job, timeoutMs) {
  const exitRow = new RegExp(transferContract('native-return.template').exit);
  const name = `${job}.exit`;
  const file = join(dir, name);
  return new Promise((resolve) => {
    let watcher = null;
    let settled = false;
    const timer = setTimeout(() => settle({ exit: null, reason: 'timeout' }), timeoutMs);
    const settle = (value) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      try { watcher?.close(); } catch { /* ignore */ }
      resolve(value);
    };
    const check = () => {
      let text;
      try {
        const st = lstatSync(file);
        if (!st.isFile() || st.size > 5) return settle({ exit: null, reason: 'bad exit file' });
        text = readFileSync(file, 'utf8').replace(/\r?\n$/, '');
      } catch { return; }
      const code = Number(text);
      settle(exitRow.test(text) && code <= 255 ? { exit: code } : { exit: null, reason: 'bad exit file' });
    };
    try {
      watcher = watch(dir, (_event, changed) => { if (!changed || changed === name) check(); });
      watcher.on('error', () => {});
    } catch { /* the timeout still bounds the wait */ }
    check();
  });
}

function finish(env, { peer, job, started, now, status, exit, sent, reason, output_ptr }) {
  const ev = { job, type: 'end', kind: 'peer', to: peer, status, exit, elapsed_ms: Math.max(0, now() - started) };
  if (output_ptr) ev.output_ptr = output_ptr;
  if (sent) ev.sent = sent;
  if (reason) ev.reason = reason;
  writeFeed(env, ev);
  return { job, peer, status, exit, elapsedMs: ev.elapsed_ms, sent, reason, ...(output_ptr ? { output_ptr } : {}) };
}

async function runSenderJob(ctx, cfg) {
  const { peer, body, env } = ctx;
  let args;
  let extra = {};
  let cleanup = () => {};
  if (peer === 'codex-app') {
    args = [scriptFor(env, 'AESOP_PEER_CODEX_SEND', 'codex_send.py'), '--thread', cfg.codex_app_thread, ...(body.startsWith('-') ? ['--message=' + body] : ['--message', body])];
  } else {
    const dir = mkdtempSync(join(tmpdir(), 'aesop-agy-'));
    const msg = join(dir, 'msg.txt');
    writeFileSync(msg, body);
    args = [scriptFor(env, 'AESOP_PEER_CONSOLE_SEND', 'console_send.py'), 'send', String(cfg.agy_pid), msg];
    extra = { PYTHONIOENCODING: 'utf-8' };
    cleanup = () => { try { rmSync(dir, { recursive: true, force: true }); } catch { /* best effort */ } };
  }
  const res = await spawnCapture(pyCmd(env), args, env, extra);
  cleanup();
  const sent = res.code === 0 && !res.overflow ? senderReceipt(peer, res.stdout, res.stderr, cfg, body) : null;
  const ok = Boolean(sent);
  return finish(env, {
    ...ctx, status: ok ? 'ok' : 'failed', exit: res.code === 0 && !ok ? 1 : res.code, sent: sent || undefined,
    reason: res.error || (res.code === 0 && !ok ? 'unconfirmed sender receipt' : undefined),
  });
}

async function runCodex(ctx, cfg) {
  const { job, body, env } = ctx;
  const dir = cfg.codex_handoff_dir;
  mkdirSync(dir, { recursive: true });
  // Written before the first await: the handoff exists as soon as the call returns.
  const md = join(dir, `${job}.md`);
  const run = join(dir, `run-${job}.sh`);
  const resultPath = join(dir, job + '.result.md');
  if ([resultPath, join(dir, job + '.exit')].some(path => existsSync(path))) {
    return finish(env, { ...ctx, status: 'failed', exit: 1, reason: 'handoff job already exists' });
  }
  writeFileSync(md, body, { flag: 'wx' });
  const shellPath = path => "'" + posix(path).replace(/'/g, "'\\''") + "'";
  const fields = { launcher: shellPath(join(dir, 'launch.sh')), brief: shellPath(md) };
  const nativeReturn = transferContract('native-return.template');
  writeFileSync(run, nativeReturn.launcher.replace(/\{(\w+)\}/g, (_, name) => fields[name]), { flag: 'wx' });
  const topic = body.split('\n')[0].replace(/["\r]/g, '').slice(0, 40);
  const launcher = scriptFor(env, 'AESOP_PEER_LAUNCH_TUI', 'launch_tui.py');
  const launched = await spawnCapture(pyCmd(env), [launcher, '--script', run, '--title', `codex: ${topic}`], env, {});
  if (launched.code !== 0) {
    return finish(env, { ...ctx, status: 'failed', exit: launched.code, reason: launched.code === null ? 'spawn error' : undefined });
  }
  const timeoutMs = Number(env.AESOP_PEER_CODEX_TIMEOUT_MS) > 0 ? Number(env.AESOP_PEER_CODEX_TIMEOUT_MS) : CODEX_TIMEOUT_MS;
  const done = await waitForExitFile(dir, job, timeoutMs);
  if (done.exit !== 0) return finish(env, { ...ctx, status: 'failed', ...done });
  try {
    if (!lstatSync(resultPath).isFile()) throw new Error();
    const raw = readFileSync(resultPath);
    const answer = new TextDecoder('utf-8', { fatal: true }).decode(raw);
    if (!answer.trim() || !readFileSync(md).equals(Buffer.from(body, 'utf8'))) throw new Error();
    const ptr = { path: resultPath, sha256: createHash('sha256').update(raw).digest('hex'), bytes: raw.length,
      lines: answer.split('\n').length - Number(answer.endsWith('\n')) };
    return finish(env, { ...ctx, status: 'ok', exit: 0, output_ptr: ptr });
  } catch {
    return finish(env, { ...ctx, status: 'failed', exit: 1, reason: 'invalid final answer or changed handoff' });
  }
}

/**
 * Dispatches one peer job and resolves when it ends. The start event is written before any sender runs.
 * Throws PeersConfigError or PeerRefused before anything is written.
 * @param {{peer: 'codex'|'codex-app'|'agy', body: string, env?: object, now?: () => number}} o
 */
export async function runPeer({ peer, body, env = process.env, now = Date.now }) {
  const cfg = loadPeersConfig(env);
  assertDispatchable(peer, body, cfg, env);
  if (peer === 'agy') body = body.trim(); // The native console sender strips surrounding spaces.
  const job = newJobId(peer);
  const started = now();
  writeFeed(env, {
    job, type: 'start', kind: 'peer', dir: 'out', from: 'tui', to: peer, ts: started,
    model: '', prompt: body, prompt_bytes: Buffer.byteLength(body), stdin_preview: '', stdin_bytes: 0,
  });
  const ctx = { peer, job, body, started, now, env };
  try {
    return await (peer === 'codex' ? runCodex(ctx, cfg) : runSenderJob(ctx, cfg));
  } catch {
    return finish(env, { ...ctx, status: 'failed', exit: 1, reason: 'peer handoff could not be prepared' });
  }
}

/** The human sender label: the TUI's /use and the default for `aesop post --to orchestrator`. */
export const HUMAN_SENDER = 'matt';

/**
 * The orchestrator inbox this bus writes to: AESOP_ORCHESTRATOR_INBOX, else <conductor3>/state/ui-inbox.md.
 * The path is always returned, so a refusal can name it; a write happens only when the file already exists.
 * @returns {{file: string}}
 */
export function orchestratorInboxPath(env = process.env) {
  if (env.AESOP_ORCHESTRATOR_INBOX) return { file: env.AESOP_ORCHESTRATOR_INBOX };
  const condRoot = env.CONDUCTOR_ROOT || env.AESOP_CONDUCTOR3_ROOT || join(homeOf(env), 'conductor3');
  return { file: join(condRoot, 'state', 'ui-inbox.md') };
}

/**
 * Appends one single-line entry to the orchestrator inbox. Success means the append happened; a missing
 * inbox is a failure that names the path, and the file is never created here.
 * @returns {{ok: true} | {ok: false, reason: string}}
 */
const DEFAULT_INBOX_FS = { lstatSync, appendFileSync };

/**
 * The inbox is written only when lstat says it is a regular file. A symbolic link or any other entry is
 * refused and never followed. (The check and the append are two calls, so a swap between them is not
 * closed here; the lstat check refuses every link present when the write starts.)
 */
function appendInboxLine(inbox, isoTs, from, text, fsImpl = DEFAULT_INBOX_FS) {
  let st;
  try {
    st = fsImpl.lstatSync(inbox.file);
  } catch (err) {
    if (err && err.code === 'ENOENT') return { ok: false, reason: `orchestrator inbox absent: ${inbox.file} (create it or set AESOP_ORCHESTRATOR_INBOX); nothing sent` };
    return { ok: false, reason: `orchestrator inbox cannot be inspected at ${inbox.file}: ${err && err.code ? err.code : (err && err.message)}; nothing sent` };
  }
  if (st.isSymbolicLink()) return { ok: false, reason: `orchestrator inbox is a symbolic link, not followed: ${inbox.file}; nothing sent` };
  if (!st.isFile()) return { ok: false, reason: `orchestrator inbox is not a regular file: ${inbox.file}; nothing sent` };
  try {
    const inboxLine = transferContract('inbox-line.template');
    const senderPattern = new RegExp(inboxLine.senderPattern);
    if (typeof from !== 'string' || !senderPattern.test(from) || CONTROL_CHAR.test(from)) throw new Error('invalid sender label');
    if (typeof text !== 'string' || !isVisibleTask(text)) throw new Error('empty inbox text');
    const fields = { timestamp: isoTs, sender: from, text: sanitizeText(text).trimEnd() };
    const line = inboxLine.line.replace(/\{(\w+)\}/g, (_, field) => fields[field]);
    fsImpl.appendFileSync(inbox.file, line, 'utf8');
    return { ok: true };
  } catch (err) {
    return { ok: false, reason: `orchestrator inbox write failed at ${inbox.file}: ${err && err.code ? err.code : (err && err.message)}; nothing sent` };
  }
}

/**
 * Posts one message to the orchestrator inbox. Only a successful inbox append is ok; the feed records the
 * outcome (one end record, no start row, so no row reads as running). Nothing is launched.
 * @returns {{job: string, peer: 'orchestrator', ok: boolean, status: string, exit: number, elapsedMs: number, sent?: string, reason?: string, file: string}}
 */
export function postToOrchestrator({ from = HUMAN_SENDER, text, env = process.env, now = Date.now, fs: fsImpl = DEFAULT_INBOX_FS }) {
  const job = newJobId('orchestrator');
  const started = now();
  const isoTs = new Date(started).toISOString();
  const inbox = orchestratorInboxPath(env);
  const written = appendInboxLine(inbox, isoTs, from, text, fsImpl);
  const ev = {
    job, type: 'end', kind: 'peer', to: 'orchestrator', status: written.ok ? 'ok' : 'failed', exit: written.ok ? 0 : 1,
    elapsed_ms: Math.max(0, now() - started),
  };
  if (written.ok) ev.sent = isoTs;
  else ev.reason = written.reason;
  writeFeed(env, ev);
  return { job, peer: 'orchestrator', ok: written.ok, status: ev.status, exit: ev.exit, elapsedMs: ev.elapsed_ms, sent: ev.sent, reason: ev.reason, file: inbox.file };
}

/**
 * The one plain line shown after a /use or `aesop peers use`: what was written and where, and that no worker
 * was started. A failure says it was not written.
 * @param {{ok: boolean, kind: string, file: string, reason?: string}} res
 * @returns {string}
 */
export function useReceiptLine(res) {
  if (!res.ok) return `request for ${res.kind} was not written: ${res.reason}`;
  return `request for ${res.kind} was written to the orchestrator's inbox at ${res.file}. No worker has been started; the orchestrator acts on it when it next reads its inbox.`;
}

/**
 * Routes a named roster kind and task to the orchestrator inbox.
 * @throws {PeerRefused} for an unknown or ambiguous kind, or an over-long task (nothing is written)
 * @throws {RosterError} when the roster is missing
 */
export function routePeerViaOrchestrator({ kindQuery, task, from = HUMAN_SENDER, env = process.env, now = Date.now }) {
  const roster = loadWorkerRoster(env);
  const row = resolveRosterKind(roster.rows, kindQuery);
  if (!row) throw new PeerRefused(`refused: unknown worker kind "${sanitizeText(kindQuery)}" (available in roster: ${roster.rows.map((r) => r.id).join(', ')}); nothing sent`);
  assertTaskLength(task);
  const res = postToOrchestrator({ from, text: `use ${row.kind} (${row.id}): ${task}`, env, now });
  return { ...res, kind: row.kind, id: row.id };
}

/**
 * Sender check for lines written to the orchestrator inbox: the human label or a roster kind id.
 * The name is a label only; nothing here proves who wrote the line.
 * @throws {PeerRefused} for any other sender
 * @throws {RosterError} when a roster kind is needed and the roster is missing
 */
export function assertOrchestratorSender(from, env = process.env) {
  if (from === HUMAN_SENDER) return;
  const roster = loadWorkerRoster(env);
  if (roster.rows.some((r) => r.id === from)) return;
  throw new PeerRefused(`refused: sender "${from}" is not "${HUMAN_SENDER}" or a roster kind (${roster.rows.map((r) => r.id).join(', ')}); nothing written`);
}

/** Slash-command entry used by chat/cli.mjs. Refusals and config errors go to notify and resolve null. */
export async function runPeerCommand({ command, arg = '', env = process.env, notify = () => {} }) {
  try {
    if (command === 'peers') { for (const line of peerStatusLines(env)) notify(line); return null; }
    if (command === 'use') {
      const parsed = parseUseArg(arg);
      if (!parsed) { notify('usage: /use <kind> <task> (see /peers)'); return null; }
      return routePeerViaOrchestrator({ kindQuery: parsed.kind, task: parsed.task, from: 'matt', env });
    }
    if (arg === '') { notify(`usage: /${command} <text>`); return null; }
    return await runPeer({ peer: command, body: arg, env });
  } catch (err) {
    if (err instanceof PeersConfigError || err instanceof PeerRefused || err instanceof RosterError) notify(err.message);
    else notify(`error: ${err && err.message ? err.message : err}`);
    return null;
  }
}

/** Last end (or inbound post) event per peer name, read from the feed. */
function lastPeerEvents(env) {
  let text;
  try {
    text = readFileSync(feedPath(env));
  } catch {
    return new Map();
  }
  const last = new Map();
  for (const ev of feedFrames(text)) {
    if (ev.kind !== 'peer') continue;
    if (ev.type === 'end' && ev.to) last.set(ev.to, ev);
    else if (ev.type === 'start' && ev.dir === 'in' && ev.from) last.set(ev.from, ev);
  }
  return last;
}

/** Lines for /peers and `aesop peers`: the worker roster + peer-bus commands, then config and last status per peer. */
export function peerStatusLines(env = process.env, { createConfig = true, all = false } = {}) {
  const lines = [];
  try {
    const roster = loadWorkerRoster(env);
    lines.push(`worker roster: ${sanitizeText(roster.file)}`);
    if (roster.direction) lines.push(`direction: ${roster.direction}`);
    lines.push('route via orchestrator: /use <kind> <task>  (CLI: aesop peers use <kind> "<task>" | aesop post --to orchestrator "<text>")');
    lines.push('direct TUI peer bus: /codex <task> | /codex-app <msg> | /agy <msg>');
    const shown = all ? roster.rows.length : MAX_PRINTED_KINDS;
    for (const row of roster.rows.slice(0, shown)) {
      lines.push(`[${row.id}] ${row.kind} - ${row.when}`, `  invoke: ${row.invoke}`, `  bus:    /use ${row.id} <task>`);
    }
    if (roster.rows.length > shown) {
      lines.push(`... ${roster.rows.length - shown} more roster rows not shown (${roster.rows.length} in total); the full roster is ${sanitizeText(roster.file)} (aesop peers --all lists every row)`);
    }
    const skipped = skippedLine(roster.skipped);
    if (skipped) lines.push(skipped);
  } catch (err) {
    if (err instanceof RosterEmptyError || err instanceof RosterTooLargeError) lines.push(err.message);
    else if (err instanceof RosterError) lines.push(`worker roster: unavailable (${rosterPath(env)})`);
    else throw err;
  }
  const cfg = loadPeersConfig(env, { createIfMissing: createConfig });
  const last = lastPeerEvents(env);
  lines.push(`peers config: ${peersConfigPath(env)}`, `codex_app_thread: ${cfg.codex_app_thread || '(not set)'}`, `agy_pid: ${cfg.agy_pid}`, `codex_handoff_dir: ${cfg.codex_handoff_dir}`);
  for (const peer of ['orchestrator', 'codex', 'codex-app', 'agy']) {
    const ev = last.get(peer);
    lines.push(ev ? `${peer}: last ${ev.job} ${peerOutcome(ev)}` : `${peer}: no jobs recorded`);
  }
  return lines;
}

const PEERS_HELP = [
  'Usage: aesop peers [--json] | aesop peers use <kind> "<task>" | aesop post --to orchestrator [--from <name>] "<msg>"',
  'The sender name is an unverified label, not proof of who wrote the line: the inbox is a plain file any local process can append to.',
  'For the orchestrator inbox, --from must be "matt" or a roster kind id. The task limit is 8192 bytes (no truncation).',
  'Inside `aesop chat`: /peers | /use <kind> <task> | /codex <task> | /codex-app <msg> | /agy <msg>',
].join('\n');

export async function peersCli({ argv, env = process.env, stdout, stderr }) {
  if (argv.includes('--help') || argv.includes('-h')) { stdout.write(`${PEERS_HELP}\n`); return 0; }
  if (argv[0] === 'use') {
    const kindQuery = argv[1];
    const task = argv.slice(2).join(' ').trim();
    if (!kindQuery || !isVisibleTask(task)) { stderr.write('usage: aesop peers use <kind> "<task>"\n'); return 2; }
    try {
      const res = routePeerViaOrchestrator({ kindQuery, task, env });
      if (!res.ok) { stderr.write(`aesop peers: ${res.reason}\n`); return 1; }
      stdout.write(`posted ${res.job}\n${useReceiptLine(res)}\n`);
      return 0;
    } catch (err) {
      stderr.write(`aesop peers: ${err && err.message ? err.message : err}\n`);
      return err instanceof RosterError ? 1 : 2;
    }
  }
  // --all lifts the printed-kinds cap in text and JSON output; it is the only way to see every row from the CLI.
  const all = argv.includes('--all');
  const flags = argv.filter((a) => a !== '--all');
  const asJson = flags.length === 1 && flags[0] === '--json';
  if (flags.length > 0 && !asJson) { stderr.write('usage: aesop peers [--json] [--all] | aesop peers use <kind> "<task>"\n'); return 2; }
  try {
    const roster = loadWorkerRoster(env);
    if (!asJson) { stdout.write(`${peerStatusLines(env, { createConfig: false, all }).join('\n')}\n`); return 0; }
    const last = lastPeerEvents(env);
    const shownRows = all ? roster.rows : roster.rows.slice(0, MAX_PRINTED_KINDS);
    const kinds = shownRows.map((r) => ({ ...r, tuiUse: `/use ${r.id} <task>`, cliUse: `aesop peers use ${r.id} "<task>"` }));
    const lastStatus = Object.fromEntries(['orchestrator', 'codex', 'codex-app', 'agy'].map((p) => [p, last.get(p) ?? null]));
    stdout.write(`${JSON.stringify({ rosterFile: roster.file, direction: roster.direction, totalKinds: roster.rows.length, kinds, skippedRows: roster.skipped, directTui: ['/codex <task>', '/codex-app <msg>', '/agy <msg>'], peersConfig: loadPeersConfig(env, { createIfMissing: false }), lastStatus }, null, 2)}\n`);
    return 0;
  } catch (err) {
    stderr.write(`aesop peers: ${err && err.message ? err.message : err}\n`);
    return err instanceof RosterError ? 1 : 2;
  }
}

/**
 * Writes one inbound peer event (a peer reporting done or blocked). Returns the job id, or null when the
 * feed is not writable.
 * @param {{from: string, text: string, env?: object, now?: () => number}} o
 */
export function postPeerMessage({ from, text, env = process.env, now = Date.now }) {
  const job = newJobId(from);
  const ok = writeFeed(env, {
    job, type: 'start', kind: 'peer', dir: 'in', from, to: 'tui', ts: now(),
    prompt: text, prompt_bytes: Buffer.byteLength(text), status: 'ok', exit: 0, elapsed_ms: 0,
  });
  return ok ? job : null;
}

/**
 * `aesop post --from <name> "<text>"` or `aesop post --to orchestrator [--from <name>] "<text>"`.
 * Returns the exit code: 0 posted, 1 feed not writable, 2 usage.
 * @param {{argv: string[], env?: object, stdout: {write: Function}, stderr: {write: Function}}} o
 */
export async function postCli({ argv, env = process.env, stdout, stderr }) {
  let from;
  let to;
  const words = [];
  for (let i = 0; i < argv.length; i += 1) {
    if (argv[i] === '--from') {
      from = argv[i + 1];
      i += 1;
    } else if (argv[i] === '--to') {
      to = argv[i + 1];
      i += 1;
    } else {
      words.push(argv[i]);
    }
  }
  const text = words.join(' ').trim();
  const usage = 'usage: aesop post --from <peer> "<text>" | aesop post --to orchestrator [--from <name>] "<text>"\n';
  if (to !== undefined) {
    const caller = from ?? HUMAN_SENDER;
    if (to !== 'orchestrator' || !/^[A-Za-z0-9_-]+$/.test(caller) || !isVisibleTask(text)) { stderr.write(usage); return 2; }
    try {
      assertOrchestratorSender(caller, env);
      assertTaskLength(text);
    } catch (err) {
      stderr.write(`aesop post: ${err && err.message ? err.message : err}\n`);
      return 2;
    }
    const res = postToOrchestrator({ from: caller, text, env });
    if (!res.ok) { stderr.write(`aesop post: ${res.reason}\n`); return 1; }
    stdout.write(`posted ${res.job}\n`);
    return 0;
  }
  if (!from || !/^[A-Za-z0-9_-]+$/.test(from) || text === '') {
    stderr.write(usage);
    return 2;
  }
  const job = postPeerMessage({ from, text, env });
  if (!job) {
    stderr.write('aesop post: activity feed not writable\n');
    return 1;
  }
  stdout.write(`posted ${job}\n`);
  return 0;
}

/** Parses `@<worker_id> [--wt <dir>] [--files a,b] [--ping-console] <body...>`, or null. */
export function parseTargetMention(line) {
  const m = typeof line === 'string' && line.startsWith('@') ? /^@([A-Za-z0-9_.:-]+)(?:\s+([\s\S]*))?$/.exec(line) : null;
  if (!m || !/^(?:claude:orch|(?:agy(?:-cli|-stream)?|codex-app|codex-cli|qwen)(?::[A-Za-z0-9_.:-]+)?)$/.test(m[1])) return null;
  let rest = m[2] ?? ''; let worktree; let files; let pingConsole = false;
  while (rest.startsWith('--')) {
    const wt = /^--(?:wt|worktree)\s+(\S+)(?:\s+([\s\S]*))?$/.exec(rest);
    if (wt) { [, worktree, rest = ''] = wt; continue; }
    const fl = /^--files\s+(\S+)(?:\s+([\s\S]*))?$/.exec(rest);
    if (fl) { files = fl[1].split(',').filter(Boolean); rest = fl[2] ?? ''; continue; }
    const pc = /^--ping-console(?:\s+([\s\S]*))?$/.exec(rest);
    if (pc) { pingConsole = true; rest = pc[1] ?? ''; continue; }
    break;
  }
  return { target: m[1], worktree, files, pingConsole, body: rest };
}

async function verifyPoolBlob(ptr, root) {
  const blobFields = transferContract('pool-result.schema').definitions.pointer;
  const poolDigest = new RegExp(blobFields.properties.sha256.pattern);
  if (!ptr || typeof ptr.path !== 'string' || typeof ptr.sha256 !== 'string' || !poolDigest.test(ptr.sha256) || Object.keys(ptr).some(k => !Object.hasOwn(blobFields.properties, k))
      || !Number.isSafeInteger(ptr.bytes) || ptr.bytes < 0 || !Number.isSafeInteger(ptr.lines) || ptr.lines < 0) {
    throw new Error('invalid pool pointer');
  }
  const leaf = join('blobs', ptr.sha256.slice(0, 2), ptr.sha256 + '.blob');
  const expected = absolute(root, leaf);
  if (relative(expected, absolute(ptr.path)) || relative(join(realpathSync(root), leaf), realpathSync(expected))
      || !lstatSync(expected).isFile() || statSync(expected).size !== ptr.bytes) throw new Error('unexpected pool blob');
  const hash = createHash('sha256');
  let bytes = 0, lines = 0, last;
  for await (const chunk of createReadStream(expected)) {
    bytes += chunk.length;
    if (bytes > ptr.bytes) throw new Error('pool blob changed');
    hash.update(chunk);
    for (let i = chunk.indexOf(10); i !== -1; i = chunk.indexOf(10, i + 1)) lines++;
    last = chunk.at(-1);
  }
  if (bytes && last !== 10) lines++;
  if (bytes !== ptr.bytes || lines !== ptr.lines || hash.digest('hex') !== ptr.sha256) throw new Error('pool blob integrity mismatch');
}

async function checkedPoolResult(res, code, target, body, requestId, env) {
  const poolContract = transferContract('pool-result.template');
  const poolSchema = transferContract('pool-result.schema');
  const poolJob = new RegExp(poolSchema.definitions.job.pattern);
  if (!res || typeof res !== 'object' || Object.keys(res).some(k => !Object.hasOwn(poolSchema.properties, k))
      || !poolSchema.required.every(k => Object.hasOwn(res, k)) || res.target !== target || res.request_id !== requestId || !Object.hasOwn(poolContract.states, res.status)) {
    throw new Error('uncorrelated worker-pool return');
  }
  const state = poolContract.states[res.status];
  if (res.ok !== state.ok || code !== state.exit || !Number.isSafeInteger(res.cooldown_ms) || res.cooldown_ms < 0) {
    throw new Error('inconsistent worker-pool status');
  }
  if (res.status === 'refused') {
    if (res.job_id !== null || res.input_ptr !== null || res.output_ptr !== null || typeof res.error !== 'string' || !res.error) {
      throw new Error('invalid pool refusal');
    }
    return res;
  }
  if (typeof res.job_id !== 'string' || !poolJob.test(res.job_id)
      || !Number.isSafeInteger(res.launch_at_ms) || res.launch_at_ms < 0
      || res.input_ptr?.sha256 !== createHash('sha256').update(body, 'utf8').digest('hex')) {
    throw new Error('invalid pool job or input');
  }
  const root = env.AESOP_CAS_ROOT || join(homeOf(env), '.aesop', 'state', 'cas');
  await verifyPoolBlob(res.input_ptr, root);
  await verifyPoolBlob(res.output_ptr, root);
  const values = { ...res.output_ptr, status: res.status.toUpperCase(), summary: target + ' job=' + res.job_id };
  const card = poolContract.card.replace(/\{(\w+)\}/g, (_, field) => values[field]);
  if (res.card !== card) throw new Error('pool card differs from verified output');
  return res;
}

/** Dispatches `@<target>` via `driver/worker_pool.py` (`windowsHide: true`) and logs CAS pointers. */
export function dispatchPoolTarget({ target, body, worktree, files, pingConsole = false, env = process.env, now = Date.now }) {
  const started = now();
  const requestId = randomBytes(16).toString('hex');
  const script = env.AESOP_POOL_SCRIPT || join(dirname(fileURLToPath(import.meta.url)), '..', 'driver', 'worker_pool.py');
  const args = [script, 'dispatch', '--target', target, '--body-stdin', '--request-id', requestId, ...(worktree ? ['--worktree', worktree] : []), ...(files?.length ? ['--files', [].concat(files).join(',')] : []), ...(pingConsole ? ['--ping-console'] : [])];
  return new Promise((resolve) => {
    const chunks = [];
    let size = 0, spawnError;
    const child = spawn(env.AESOP_PYTHON || 'python', args, { env: { ...env, PYTHONIOENCODING: 'utf-8' }, windowsHide: true, stdio: ['pipe', 'pipe', 'ignore'] });
    child.stdout.on('data', chunk => {
      size += chunk.length;
      if (size <= 65536) chunks.push(chunk);
    });
    child.once('error', err => { spawnError = err; });
    child.stdin.on('error', () => {}); // A refused child may close stdin early.
    child.once('close', async code => {
      let res, exit = code;
      try {
        if (spawnError) throw spawnError;
        if (size > 65536) throw new Error('oversize pool receipt');
        const payload = new TextDecoder('utf-8', { fatal: true }).decode(Buffer.concat(chunks));
        res = await checkedPoolResult(JSON.parse(payload), code, target, body, requestId, env);
      } catch (err) {
        exit = code || 1;
        res = { ok: false, status: 'failed', target, error: 'Invalid worker-pool return: ' + err.message };
      }
      const job = res.job_id || newJobId(target);
      const ptrs = { ...(res.input_ptr ? { input_ptr: res.input_ptr } : {}), ...(res.output_ptr ? { output_ptr: res.output_ptr } : {}) };
      writeFeed(env, { job, type: 'start', kind: 'peer', via: 'worker_pool', dir: 'out', from: 'tui', to: target, ts: started, model: '', prompt: body, prompt_bytes: Buffer.byteLength(body), stdin_preview: '', stdin_bytes: 0, ...(res.input_ptr ? { input_ptr: res.input_ptr } : {}) });
      writeFeed(env, { job, type: 'end', kind: 'peer', via: 'worker_pool', to: target, status: res.status, exit, elapsed_ms: Math.max(0, now() - started), ...ptrs, ...(res.error ? { reason: res.error } : {}) });
      resolve({ ...res, job, exit });
    });
    child.stdin.end(body, 'utf8');
  });
}
