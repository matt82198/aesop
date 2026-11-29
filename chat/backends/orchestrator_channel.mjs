/**
 * Chat -> orchestrator channel.
 *
 * TRANSPORTS (the caller must choose one; there is no default):
 *
 *  "channel" (documented): a loopback HTTP channel server (tools/chat_channel_server.mjs,
 *    not built in this change; it needs the @modelcontextprotocol/sdk package, which the
 *    channels reference lists as its only hard requirement). Contract used here:
 *      POST {url}/turn    body {turn_id, text}, header x-chat-secret
 *      GET  {url}/events  SSE, header x-chat-secret, each `data:` line a JSON reply record
 *
 *  "cross-session" (UNVERIFIED): the Claude Code cross-session socket. The doc gives the
 *    auth line `{"type":"auth","token":"<token>"}` as the first line of a connection, required
 *    on native Windows, and says that line is for "a script posting to its own session's
 *    socket". It gives NO raw-client format for the message line(s) after it, and does not say
 *    whether an external process (this TUI) is accepted. The envelope below is therefore a
 *    guess and is refused unless the caller sets acknowledgeUnverified: true.
 *
 * REPLIES: the orchestrator writes JSON lines with tools/chat_reply.mjs. Both transports read
 * back through the same result shape: {status, lines, malformed, next, done}.
 *
 * Node built-ins only. The channel secret and the peer token are never logged, never placed
 * in a result object, and never written to disk by this module.
 */
import fs from 'node:fs';
import net from 'node:net';
import http from 'node:http';
import path from 'node:path';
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

const UNVERIFIED_HINT =
  'the cross-session wire after the auth line is UNVERIFIED (the docs give no raw-client format); ' +
  'pass acknowledgeUnverified: true to send anyway, or use transport "channel"';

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
 * Resolve the cross-session peer from user-supplied configuration only.
 * Never scans for other sessions and never reads Claude's own credential or config stores.
 * @param {{env: Record<string,string|undefined>, statusFile: string|null}} opts
 * @returns {{connected: true, address: string, token: string, notice: string}
 *   | {connected: false, howToConnect: string}}
 */
export function resolvePeer({ env = {}, statusFile = null } = {}) {
  const fromEnvAddress = env.AESOP_CHAT_PEER_ADDRESS;
  const fromEnvToken = env.AESOP_CHAT_PEER_TOKEN;
  if (fromEnvAddress && fromEnvToken) {
    return connectedPeer(fromEnvAddress, fromEnvToken);
  }
  if (statusFile) {
    let parsed;
    try {
      parsed = JSON.parse(fs.readFileSync(statusFile, 'utf8'));
    } catch (err) {
      return { connected: false, howToConnect: `${HOW_TO_CONNECT} (cannot read ${statusFile}: ${err.code || err.message})` };
    }
    if (parsed && typeof parsed.address === 'string' && typeof parsed.token === 'string' && parsed.address && parsed.token) {
      return connectedPeer(parsed.address, parsed.token);
    }
    return { connected: false, howToConnect: `${HOW_TO_CONNECT} (${statusFile} lacks address or token)` };
  }
  return { connected: false, howToConnect: HOW_TO_CONNECT };
}

function connectedPeer(address, token) {
  return {
    connected: true,
    address: address.replace(/^uds:/, ''),
    token,
    notice: FIRST_USE_NOTICE,
  };
}

/**
 * Default cross-session transport: a net connection to the peer socket or named pipe.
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
 * Post one chat turn. See the module header for the transport contracts.
 * @param {string} turnText user text, sent as data (never shell-interpolated)
 * @param {{
 *   transport: 'channel'|'cross-session',
 *   channel?: {url: string, secret: string},
 *   peer?: object, connect?: (address: string) => Promise<any>,
 *   acknowledgeUnverified?: boolean, timeoutMs?: number
 * }} opts
 * @returns {Promise<{sent: true, turn_id: string, transport: string}
 *   | {sent: false, turn_id?: string, transport?: string, reason: string, error?: string, status?: number}>}
 */
export async function send(turnText, opts = {}) {
  const { transport, timeoutMs = 5000 } = opts;
  if (transport === 'channel') {
    return sendViaChannel(turnText, opts.channel, timeoutMs);
  }
  if (transport === 'cross-session') {
    return sendCrossSession(turnText, opts, timeoutMs);
  }
  return { sent: false, reason: 'no-transport', error: 'transport must be "channel" or "cross-session"' };
}

async function sendCrossSession(turnText, { peer, connect = defaultConnect, acknowledgeUnverified = false }, timeoutMs) {
  if (acknowledgeUnverified !== true) {
    return { sent: false, transport: 'cross-session', reason: 'unverified-not-acknowledged', error: UNVERIFIED_HINT };
  }
  if (!peer || !peer.connected) {
    return { sent: false, transport: 'cross-session', reason: 'not-connected' };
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
    return { sent: false, turn_id: turnId, transport: 'cross-session', reason: 'connect-failed', error: err.code || err.message };
  }
  try {
    await new Promise((resolve, reject) => {
      sock.once('error', reject);
      sock.end(payload, resolve);
    });
  } catch (err) {
    return { sent: false, turn_id: turnId, transport: 'cross-session', reason: 'write-failed', error: err.code || err.message };
  }
  return { sent: true, turn_id: turnId, transport: 'cross-session' };
}

async function sendViaChannel(turnText, channel, timeoutMs) {
  if (!channel || !channel.url || !channel.secret) {
    return { sent: false, transport: 'channel', reason: 'not-connected', error: 'channel.url and channel.secret are required' };
  }
  const loop = assertLoopback(channel.url);
  if (loop) return { sent: false, transport: 'channel', reason: 'non-loopback-channel', error: loop };
  const turnId = generateTurnId();
  const body = JSON.stringify({ turn_id: turnId, text: String(turnText) });
  const res = await httpRequest(channel.url, '/turn', 'POST', channel.secret, body, timeoutMs);
  if (res.error) {
    return { sent: false, turn_id: turnId, transport: 'channel', reason: 'connect-failed', error: res.error };
  }
  if (res.status === 403 || res.status === 401) {
    return { sent: false, turn_id: turnId, transport: 'channel', reason: 'refused', status: res.status };
  }
  if (res.status < 200 || res.status >= 300) {
    return { sent: false, turn_id: turnId, transport: 'channel', reason: 'http-error', status: res.status };
  }
  return { sent: true, turn_id: turnId, transport: 'channel' };
}

/** @returns {string|null} an error message when the url is not a loopback http url */
function assertLoopback(url) {
  let u;
  try {
    u = new URL(url);
  } catch {
    return 'channel.url is not a valid url';
  }
  const host = u.hostname.replace(/^\[|\]$/g, '');
  if (u.protocol !== 'http:' || !(host === '127.0.0.1' || host === 'localhost' || host === '::1')) {
    return 'channel.url must be http on a loopback address (127.0.0.1, localhost or ::1)';
  }
  return null;
}

function httpRequest(baseUrl, pathname, method, secret, body, timeoutMs) {
  return new Promise((resolve) => {
    const u = new URL(pathname, baseUrl);
    const headers = { 'x-chat-secret': secret };
    if (body !== undefined) {
      headers['content-type'] = 'application/json';
      headers['content-length'] = Buffer.byteLength(body);
    }
    const req = http.request(u, { method, headers, timeout: timeoutMs }, (res) => {
      res.resume();
      res.on('end', () => resolve({ status: res.statusCode }));
    });
    req.on('timeout', () => req.destroy(Object.assign(new Error('timeout'), { code: 'ETIMEDOUT' })));
    req.on('error', (err) => resolve({ error: err.code || err.message }));
    if (body !== undefined) req.write(body);
    req.end();
  });
}

/**
 * Read this turn's replies from the channel server's SSE stream until a final record arrives
 * or the timeout passes. Same result shape as tailReply; `next` counts consumed events.
 * @param {string} turnId
 * @param {{url: string, secret: string, timeoutMs?: number}} opts
 * @returns {Promise<{status: 'ok'|'timeout'|'refused'|'connect-failed'|'non-loopback-channel', lines: object[], malformed: {line: number, raw: string, error: string}[], next: number, done: boolean}>}
 */
export function readChannelReplies(turnId, { url, secret, timeoutMs = 60_000 } = {}) {
  if (!isTurnId(turnId)) {
    throw new Error(`refusing turn id outside the generated shape: ${JSON.stringify(turnId)}`);
  }
  const loop = assertLoopback(url || '');
  if (loop) return Promise.resolve({ status: 'non-loopback-channel', lines: [], malformed: [], next: 0, done: false });

  return new Promise((resolve) => {
    const lines = [];
    const malformed = [];
    let consumed = 0;
    let buffer = '';
    let settled = false;
    let req;

    const finish = (status, done) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      if (req) req.destroy();
      resolve({ status, lines, malformed, next: consumed, done });
    };

    const timer = setTimeout(() => finish('timeout', false), timeoutMs);

    const handleEvent = (data) => {
      consumed += 1;
      let rec;
      try {
        rec = JSON.parse(data);
      } catch (err) {
        malformed.push({ line: consumed, raw: data, error: err.message });
        return false;
      }
      if (!rec || rec.turn_id !== turnId) return false;
      lines.push(rec);
      return rec.final === true;
    };

    req = http.request(new URL('/events', url), {
      method: 'GET',
      headers: { 'x-chat-secret': secret, accept: 'text/event-stream' },
    }, (res) => {
      if (res.statusCode === 401 || res.statusCode === 403) {
        res.resume();
        return finish('refused', false);
      }
      if (res.statusCode !== 200) {
        res.resume();
        return finish('connect-failed', false);
      }
      res.setEncoding('utf8');
      res.on('data', (chunk) => {
        buffer += chunk;
        let idx;
        while ((idx = buffer.indexOf('\n\n')) >= 0) {
          const event = buffer.slice(0, idx);
          buffer = buffer.slice(idx + 2);
          const data = event
            .split('\n')
            .filter((l) => l.startsWith('data:'))
            .map((l) => l.slice(5).replace(/^ /, ''))
            .join('\n');
          if (!data) continue;
          if (handleEvent(data)) return finish('ok', true);
        }
      });
      res.on('end', () => finish('ok', lines.some((l) => l.final === true)));
    });
    req.on('error', () => finish('connect-failed', false));
    req.end();
  });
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
  const file = path.join(dir, `${turnId}.jsonl`);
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
