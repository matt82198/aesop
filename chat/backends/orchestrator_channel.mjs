/**
 * Chat -> orchestrator channel (replaces the delivery half of PR 1430).
 *
 * DELIVERY: the chat TUI posts one message to the orchestrator session's
 * messaging socket (Claude Code cross-session messaging; on native Windows a
 * named pipe). The doc requires, as the first line of a connection, the auth
 * line `{"type":"auth","token":"<token>"}` (required on native Windows).
 * The doc does NOT specify the wire format of the message line(s) that follow
 * the auth line for a raw client. That part is implemented against an injected
 * transport and live delivery is UNVERIFIED.
 *
 * REPLY: the orchestrator answers a message tagged chat(<turn_id>) by appending
 * JSON lines to <state>/chat/<turn_id>.jsonl (written by tools/chat_reply.mjs).
 * tailReply() reads only the new complete lines since an offset.
 *
 * Node built-ins only. Tokens are never logged, never returned in a result
 * other than the resolved peer, and never written to disk by this module.
 */
import fs from 'node:fs';
import net from 'node:net';
import crypto from 'node:crypto';

/** Turn id shape: `t-` plus 16 lowercase hex chars. No separators, no dots. */
const TURN_ID_RE = /^t-[0-9a-f]{16}$/;

/** Shown to the TUI user on first use. Messages here are requests, not user input. */
export const FIRST_USE_NOTICE =
  'Messages sent from this chat reach the orchestrator marked as coming from another session, ' +
  'not as typed by you. They are requests only and cannot approve permissions. Anything that ' +
  'needs your word (deploy, spend, delete, external message) must be typed in the orchestrator\'s own window.';

const HOW_TO_CONNECT =
  'not connected: set AESOP_CHAT_PEER_ADDRESS (the session /status "Peer address", ' +
  'without the uds: prefix) and AESOP_CHAT_PEER_TOKEN (the session CLAUDE_CODE_MESSAGING_TOKEN), ' +
  'or point AESOP_CHAT_PEER_CONFIG at a JSON file {"address": "...", "token": "..."}.';

/**
 * Whether a string has the exact turn id shape send() generates.
 * @param {unknown} id
 * @returns {boolean}
 */
export function isTurnId(id) {
  return typeof id === 'string' && TURN_ID_RE.test(id);
}

/**
 * Create a new turn id.
 * @returns {string} e.g. `t-3f2a9c0d1e4b5a68`
 */
export function generateTurnId() {
  return 't-' + crypto.randomBytes(8).toString('hex');
}

/**
 * Resolve the orchestrator peer from user-supplied configuration only.
 * Never scans for other sessions and never reads Claude's own credential or config stores.
 * @param {{env: Record<string,string|undefined>, statusFile: string|null}} opts
 *   statusFile: path to a user-supplied JSON config (may be null).
 * @returns {{connected: true, address: string, token: string, notice: string}
 *   | {connected: false, howToConnect: string}}
 */
export function resolvePeer({ env = {}, statusFile = null } = {}) {
  const fromEnvAddress = env.AESOP_CHAT_PEER_ADDRESS;
  const fromEnvToken = env.AESOP_CHAT_PEER_TOKEN;
  if (fromEnvAddress && fromEnvToken) {
    return connected(fromEnvAddress, fromEnvToken);
  }
  if (statusFile) {
    let parsed;
    try {
      parsed = JSON.parse(fs.readFileSync(statusFile, 'utf8'));
    } catch (err) {
      return { connected: false, howToConnect: `${HOW_TO_CONNECT} (cannot read ${statusFile}: ${err.code || err.message})` };
    }
    if (parsed && typeof parsed.address === 'string' && typeof parsed.token === 'string' && parsed.address && parsed.token) {
      return connected(parsed.address, parsed.token);
    }
    return { connected: false, howToConnect: `${HOW_TO_CONNECT} (${statusFile} lacks address or token)` };
  }
  return { connected: false, howToConnect: HOW_TO_CONNECT };
}

function connected(address, token) {
  return {
    connected: true,
    address: address.replace(/^uds:/, ''),
    token,
    notice: FIRST_USE_NOTICE,
  };
}

/**
 * Default transport: a net connection to the peer socket or named pipe.
 * @param {string} address
 * @returns {Promise<net.Socket>}
 */
export function defaultConnect(address) {
  return new Promise((resolve, reject) => {
    const sock = net.connect({ path: address });
    sock.once('connect', () => resolve(sock));
    sock.once('error', reject);
  });
}

/**
 * Post one chat turn to the orchestrator peer.
 * Wire (doc-specified): first line is the auth line. Message envelope after it is
 * UNVERIFIED: the doc gives no raw-client message format.
 * @param {string} turnText user text, sent as data (never shell-interpolated)
 * @param {{peer: object, connect?: (address: string) => Promise<any>, timeoutMs?: number}} opts
 * @returns {Promise<{sent: true, turn_id: string} | {sent: false, turn_id?: string, reason: string, error?: string}>}
 */
export async function send(turnText, { peer, connect = defaultConnect, timeoutMs = 5000 } = {}) {
  if (!peer || !peer.connected) {
    return { sent: false, reason: 'not-connected' };
  }
  const turnId = generateTurnId();
  const [first, ...rest] = String(turnText).split('\n');
  const authLine = JSON.stringify({ type: 'auth', token: peer.token });
  const body = [`chat(${turnId}) ${first}`, ...rest].join('\n');
  const payload = `${authLine}\n${body}\n`;

  let sock;
  try {
    sock = await withTimeout(connect(peer.address), timeoutMs);
  } catch (err) {
    return { sent: false, turn_id: turnId, reason: 'connect-failed', error: err.code || err.message };
  }
  try {
    await new Promise((resolve, reject) => {
      sock.once('error', reject);
      sock.end(payload, resolve);
    });
  } catch (err) {
    return { sent: false, turn_id: turnId, reason: 'write-failed', error: err.code || err.message };
  }
  return { sent: true, turn_id: turnId };
}

function withTimeout(promise, ms) {
  let timer;
  const timeout = new Promise((_, reject) => {
    timer = setTimeout(() => reject(Object.assign(new Error('connect timeout'), { code: 'ETIMEDOUT' })), ms);
  });
  return Promise.race([promise, timeout]).finally(() => clearTimeout(timer));
}

/**
 * Read reply lines appended since `from` (a byte offset) in <dir>/<turn_id>.jsonl.
 * Only complete (newline-terminated) lines are consumed. A malformed line is
 * reported in `malformed`, never skipped silently.
 * @param {string} turnId
 * @param {{dir: string, from?: number}} opts dir is the state/chat directory
 * @returns {{status: 'no-reply-yet'|'ok', lines: object[], malformed: {line: number, raw: string, error: string}[], next: number, done: boolean}}
 */
export function tailReply(turnId, { dir, from = 0 } = {}) {
  if (!isTurnId(turnId)) {
    throw new Error(`refusing turn id outside the generated shape: ${JSON.stringify(turnId)}`);
  }
  const file = `${dir}/${turnId}.jsonl`;
  let buf;
  try {
    buf = fs.readFileSync(file);
  } catch (err) {
    if (err.code === 'ENOENT') {
      return { status: 'no-reply-yet', lines: [], malformed: [], next: from, done: false };
    }
    throw err;
  }
  const lastNl = buf.lastIndexOf(0x0a);
  const complete = lastNl < 0 ? Buffer.alloc(0) : buf.subarray(from, lastNl + 1);
  const lines = [];
  const malformed = [];
  let done = false;
  let next = from;
  let lineNo = 0;
  let cursor = from;
  const text = complete.toString('utf8');
  for (const raw of text.split('\n').slice(0, -1)) {
    lineNo += 1;
    const lineBytes = Buffer.byteLength(raw, 'utf8') + 1;
    cursor += lineBytes;
    if (done) break;
    try {
      const rec = JSON.parse(raw);
      lines.push(rec);
      next = cursor;
      if (rec && rec.final === true) done = true;
    } catch (err) {
      malformed.push({ line: lineNo, raw, error: err.message });
      next = cursor;
    }
  }
  return { status: 'ok', lines, malformed, next, done };
}
