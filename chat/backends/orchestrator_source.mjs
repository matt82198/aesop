/**
 * Orchestrator chat backend (F1): a turn is appended to the aesop-owned inbox in the ui-inbox
 * line format and the reply is tailed from the bridge file state/chat/<turn_id>.jsonl.
 *
 * Transport (no model, CLI or network call is made here):
 *  - inbox line:  `- [ISO-ts] chat(<turn_id>): <text>` (newlines and backslashes escaped so one turn
 *    is always exactly one line and can never forge another inbox entry);
 *  - reply file:  one JSON object per line `{turn_id, seq, chunk, final}` appended by
 *    tools/chat_bridge.py (the orchestrator side). `final: true` ends the turn.
 * The tail loop is bounded by a deadline (default 120 s, AESOP_CHAT_TIMEOUT_MS) with backoff; on
 * timeout it yields exactly "no orchestrator listening" and returns, so a turn never hangs.
 *
 * Node stdlib only.
 *
 * @module chat/backends/orchestrator_source
 */

import { randomBytes } from 'node:crypto';
import { appendFileSync, closeSync, existsSync, fstatSync, mkdirSync, openSync, readFileSync, readSync } from 'node:fs';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

/** The one line shown when no orchestrator answers within the timeout. */
export const NO_LISTENER_TEXT = 'no orchestrator listening';
const DEFAULT_TIMEOUT_MS = 120000;
const MIN_POLL_MS = 20;
const MAX_POLL_MS = 250;

// A parsed JSON object has already lost duplicate names. Inspect the JSON tokens before
// accepting correlation or completion, while leaving unrelated records on their existing path.
function hasDuplicateField(raw) {
  const stack = [];
  for (const token of raw.matchAll(/("(?:\\.|[^"\\])*")(\s*:)?|[{}\[\]]/gs)) {
    const value = token[0];
    if (value === '{' || value === '[') stack.push(new Set());
    else if (value === '}' || value === ']') stack.pop();
    else if (token[2]) {
      const name = JSON.parse(token[1]);
      if (stack.at(-1).has(name)) return true;
      stack.at(-1).add(name);
    }
  }
  return false;
}

let requestTemplate;
let replySchema;
function validateReply(msg, seq) {
  replySchema ??= JSON.parse(readFileSync(new URL('../../templates/transfer-v1/chat-reply.schema.json', import.meta.url)));
  if (!replySchema.required.every(key => Object.hasOwn(msg, key)) || msg.seq !== seq
      || typeof msg.chunk !== 'string' || /[\uD800-\uDFFF]/u.test(msg.chunk) || typeof msg.final !== 'boolean') {
    throw new Error('invalid orchestrator reply at sequence ' + seq);
  }
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

/** Aesop state root: AESOP_STATE_ROOT, else the repo's state/ directory. */
export function resolveStateRoot(env = process.env) {
  if (env.AESOP_STATE_ROOT) return resolve(env.AESOP_STATE_ROOT);
  return join(dirname(fileURLToPath(import.meta.url)), '..', '..', 'state');
}

/**
 * Code points a line splitter may treat as a break (LF, CR, the Unicode line/paragraph separators,
 * \x0b, \x0c, \x1c-\x1e, \x85). Each is escaped so one turn is always one inbox line.
 */
const LINE_BREAK_RE = /[\r\n\u000b\u000c\u001c-\u001e\u0085\u2028\u2029]/g;

/**
 * Escapes a turn to one inbox line. Backslash is doubled first, so every escape this function
 * emits is unambiguous and the mapping stays injective; the bridge's unescape inverts it.
 */
export function escapeInboxText(text) {
  return String(text)
    .replace(/\\/g, '\\\\')
    .replace(LINE_BREAK_RE, (c) => (c === '\r' ? '\\r' : c === '\n' ? '\\n' : `\\u${c.charCodeAt(0).toString(16).padStart(4, '0')}`));
}

function parseTimeout(value, fallback) {
  const n = Number(value);
  return Number.isFinite(n) && n > 0 ? n : fallback;
}

/**
 * Reads complete new lines from `file` starting at byte `offset`. A trailing partial line (no
 * newline yet) is left for the next poll.
 * @returns {{lines: string[], offset: number}}
 */
function readNewLines(file, offset) {
  if (!existsSync(file)) return { lines: [], offset };
  const fd = openSync(file, 'r');
  try {
    const size = fstatSync(fd).size;
    if (size <= offset) return { lines: [], offset };
    const buf = Buffer.alloc(size - offset);
    const bytes = buf.subarray(0, readSync(fd, buf, 0, buf.length, offset));
    const end = bytes.lastIndexOf(0x0a);
    if (end < 0) return { lines: [], offset };
    const lines = new TextDecoder('utf-8', { fatal: true }).decode(bytes.subarray(0, end)).split('\n');
    return { lines, offset: offset + end + 1 };
  } finally {
    closeSync(fd);
  }
}

/**
 * Builds the backend. The result is `(line) => AsyncIterable<string>`.
 * @param {{stateRoot?: string, inboxPath?: string, timeoutMs?: number,
 *          env?: Record<string, string|undefined>, onIntent?: Function}} [opts]
 */
export function orchestratorSource({ stateRoot, inboxPath, timeoutMs, env = process.env } = {}) {
  const root = stateRoot ? resolve(stateRoot) : resolveStateRoot(env);
  const inbox = inboxPath ?? (env.AESOP_INBOX_PATH ? resolve(env.AESOP_INBOX_PATH) : join(root, 'ui-inbox.md'));
  const limit = parseTimeout(timeoutMs ?? env.AESOP_CHAT_TIMEOUT_MS, DEFAULT_TIMEOUT_MS);

  return async function* orchestratorTurn(line) {
    if (typeof line !== 'string' || /[\uD800-\uDFFF]/u.test(line)) throw new TypeError('expected UTF-8 chat text');
    const turnId = `t${Date.now().toString(36)}${randomBytes(4).toString('hex')}`;
    const deadline = Date.now() + limit;
    mkdirSync(dirname(inbox), { recursive: true });
    requestTemplate ??= JSON.parse(readFileSync(new URL('../../templates/transfer-v1/chat-request.template.json', import.meta.url)));
    const request = requestTemplate.line.replace('{timestamp}', new Date().toISOString())
      .replace('{turn_id}', turnId).replace('{text}', () => escapeInboxText(line));
    appendFileSync(inbox, request, 'utf8');

    const replyFile = join(root, 'chat', `${turnId}.jsonl`);
    let offset = 0;
    let seq = 0;
    let delay = MIN_POLL_MS;
    while (Date.now() < deadline) {
      const read = readNewLines(replyFile, offset);
      offset = read.offset;
      let progressed = false;
      let final = false;
      for (const raw of read.lines) {
        let msg;
        try {
          msg = JSON.parse(raw);
        } catch {
          continue;
        }
        // Correlation: a record for any other turn is never shown in this one.
        if (!msg || msg.turn_id !== turnId) continue;
        if (final) throw new Error('orchestrator reply after final');
        if (hasDuplicateField(raw)) throw new Error('duplicate orchestrator reply field');
        validateReply(msg, seq++);
        progressed = true;
        if (typeof msg.chunk === 'string' && msg.chunk !== '') yield msg.chunk;
        final = msg.final;
      }
      if (final) return;
      delay = progressed ? MIN_POLL_MS : Math.min(MAX_POLL_MS, Math.ceil(delay * 1.5));
      await sleep(Math.max(1, Math.min(delay, deadline - Date.now())));
    }
    yield NO_LISTENER_TEXT;
  };
}

/**
 * Picks the chat backend from env: AESOP_CHAT_BACKEND=orchestrator selects this module, anything
 * else (including unset and `pipe`) returns null so the caller keeps its default.
 * @returns {((line: string) => AsyncIterable<string>)|null}
 */
export function selectBackend(env = process.env) {
  return env.AESOP_CHAT_BACKEND === 'orchestrator' ? orchestratorSource({ env }) : null;
}
