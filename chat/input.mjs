/**
 * Pure line-editor reducer and slash-command parser for the chat TUI.
 *
 * applyKey(state, key) takes a readline-shaped key {name, ctrl, meta, sequence} and returns
 * {state, effect} without touching the terminal. Effects:
 *   null | {type:'submit', line} | {type:'quit'} | {type:'hint', text}
 *
 * Node stdlib only; no I/O.
 *
 * @module chat/input
 */

import { INPUT_PREFIX } from './render.mjs';

export const SLASH_COMMANDS = [
  'help', 'status', 'model', 'models', 'auth', 'detect', 'clear', 'exit', 'quit', 'codex', 'codex-app', 'agy', 'peers', 'use',
  'feed', 'workers', 'roster', 'pool', 'bus', 'filter', 'ptr', 'open', 'raw', 'ptrs', 'dispatch', 'approvals', 'approve', 'deny',
];

const HISTORY_LIMIT = 500;
const graphemes = new Intl.Segmenter(undefined, { granularity: 'grapheme' });

/**
 * Idle window (ms) after which an open paste is treated as stuck. A real paste delivers its bytes in
 * one burst, so a gap this long with no key means the paste-end marker was lost; the next key then
 * behaves as normal input (a plain Enter submits).
 */
export const PASTE_IDLE_MS = 400;

/**
 * @returns {{inputBuffer: string, cursor: number, history: string[], historyIndex: number, draft: string, ctrlCPending: boolean, pasting: boolean, pasteLastAt: number}}
 */
export function createInputState() {
  return {
    inputBuffer: '',
    cursor: 0,
    history: [],
    historyIndex: 0,
    draft: '',
    ctrlCPending: false,
    pasting: false,
    pasteLastAt: 0,
  };
}

// Key time in ms: key.now, supplied by the caller (cli.mjs stamps each key with the wall clock).
// The reducer itself never reads a clock (R3); without a stamp every key is at time 0.
function keyTime(key) {
  return typeof key.now === 'number' ? key.now : 0;
}

// A lone TAB is accepted (expanded to spaces by the printable branch); every other control byte is not.
function isPrintable(seq) {
  return seq === '\t' || !/[\u0000-\u001f\u007f]/.test(seq);
}

// Spaces from the cursor to the next 8-column tab stop, measured on the screen: the rendered input
// line starts with INPUT_PREFIX, and the column restarts after each newline in the buffer.
function tabSpaces(buf, cursor) {
  const lineStart = buf.slice(0, cursor).lastIndexOf('\n') + 1;
  const column = INPUT_PREFIX.length + (cursor - lineStart);
  return ' '.repeat(8 - (column % 8));
}

function endOfGrapheme(buffer, index) {
  const { index: start, segment } = graphemes.segment(buffer).containing(index);
  return start + segment.length;
}

function withBuffer(s, buffer, cursor) {
  // Editing in the middle can join characters on either side into a single glyph.
  if (cursor > 0 && cursor < buffer.length) cursor = endOfGrapheme(buffer, cursor - 1);
  return { ...s, inputBuffer: buffer, cursor };
}

// A trailing backslash continues the line; anything else submits the whole buffer.
function onEnter(s) {
  const buf = s.inputBuffer;
  if (buf.endsWith('\\')) {
    const next = `${buf.slice(0, -1)}\n`;
    return { state: withBuffer(s, next, next.length), effect: null };
  }
  if (buf.trim() === '') {
    return { state: withBuffer(s, '', 0), effect: null };
  }
  // Consecutive duplicates store one entry.
  const history = s.history[s.history.length - 1] === buf ? s.history : [...s.history, buf].slice(-HISTORY_LIMIT);
  const state = { ...withBuffer(s, '', 0), history, historyIndex: history.length, draft: '' };
  return { state, effect: { type: 'submit', line: buf } };
}

function insertText(s, text) {
  const buf = s.inputBuffer.slice(0, s.cursor) + text + s.inputBuffer.slice(s.cursor);
  return withBuffer(s, buf, s.cursor + text.length);
}

function historyUp(s) {
  if (s.history.length === 0 || s.historyIndex === 0) return s;
  const atNewest = s.historyIndex === s.history.length;
  const index = s.historyIndex - 1;
  const buffer = s.history[index];
  return {
    ...withBuffer(s, buffer, buffer.length),
    historyIndex: index,
    draft: atNewest ? s.inputBuffer : s.draft,
  };
}

function historyDown(s) {
  if (s.historyIndex >= s.history.length) return s;
  const index = s.historyIndex + 1;
  if (index === s.history.length) {
    return { ...withBuffer(s, s.draft, s.draft.length), historyIndex: index };
  }
  const buffer = s.history[index];
  return { ...withBuffer(s, buffer, buffer.length), historyIndex: index };
}

/**
 * Applies one key press to the input state.
 * @param {ReturnType<typeof createInputState>} state
 * @param {{name?: string, ctrl?: boolean, meta?: boolean, sequence?: string}} key
 * @returns {{state: object, effect: null | {type: string, line?: string, text?: string}}}
 */
export function applyKey(state, key = {}) {
  const name = key.name;

  // Ctrl-c and Escape always leave paste mode, so a paste-start whose paste-end never arrived
  // can be escaped from without restarting the process.
  if (key.ctrl && name === 'c') {
    if (state.ctrlCPending) {
      return { state: { ...state, ctrlCPending: false, pasting: false }, effect: { type: 'quit' } };
    }
    return {
      state: { ...state, ctrlCPending: true, pasting: false },
      effect: { type: 'hint', text: 'press ctrl-c again to quit' },
    };
  }
  if (name === 'escape') return { state: { ...state, ctrlCPending: false, pasting: false, popup: null }, effect: null };

  const now = keyTime(key);
  let s = { ...state, ctrlCPending: false, lastWasCR: false };
  // A paste left open with no key for PASTE_IDLE_MS is stuck: drop paste mode before handling this key.
  if (s.pasting && now - s.pasteLastAt >= PASTE_IDLE_MS) s = { ...s, pasting: false };
  if (s.pasting) s = { ...s, pasteLastAt: now };
  const { cursor, inputBuffer: buf } = s;

  // Bracketed paste (ESC[200~ ... ESC[201~): readline reports the markers as paste-start and
  // paste-end. Inside a paste, Enter is a literal newline, so a multi-line paste is one buffer
  // that a later plain Enter submits.
  if (name === 'paste-start') return { state: { ...s, pasting: true, pasteLastAt: now }, effect: null };
  if (name === 'paste-end') return { state: { ...s, pasting: false }, effect: null };
  // CRLF pastes report \r (return) then \n (enter) for one line break: the \n after a \r is skipped.
  if (s.pasting && (name === 'return' || name === 'enter')) {
    if (name === 'enter' && key.sequence === '\n' && state.lastWasCR) return { state: s, effect: null };
    return { state: { ...insertText(s, '\n'), lastWasCR: key.sequence === '\r' }, effect: null };
  }

  // EOF convention: ctrl-d quits only on an empty line; otherwise it forward-deletes like the delete key.
  if (key.ctrl && name === 'd' && buf === '') return { state: s, effect: { type: 'quit' } };

  if (name === 'return' || name === 'enter') return onEnter(s);
  if (name === 'backspace' || name === 'left') {
    if (cursor === 0) return { state: s, effect: null };
    const previous = graphemes.segment(buf).containing(cursor - 1).index;
    const next = name === 'left' ? buf : buf.slice(0, previous) + buf.slice(cursor);
    return { state: withBuffer(s, next, previous), effect: null };
  }
  if (name === 'right' || name === 'delete' || (key.ctrl && name === 'd')) {
    if (cursor === buf.length) return { state: s, effect: null };
    const following = endOfGrapheme(buf, cursor);
    if (name === 'right') return { state: withBuffer(s, buf, following), effect: null };
    return { state: withBuffer(s, buf.slice(0, cursor) + buf.slice(following), cursor), effect: null };
  }
  if (name === 'home' || (key.ctrl && name === 'a')) return { state: withBuffer(s, buf, 0), effect: null };
  if (name === 'end' || (key.ctrl && name === 'e')) return { state: withBuffer(s, buf, buf.length), effect: null };
  if (key.ctrl && name === 'u') return { state: withBuffer(s, '', 0), effect: null };
  if (key.ctrl && name === 'k') return { state: withBuffer(s, buf.slice(0, cursor), cursor), effect: null };
  if (key.ctrl && name === 'w') {
    let i = cursor;
    while (i > 0 && /\s/.test(buf[i - 1])) i--;
    while (i > 0 && !/\s/.test(buf[i - 1])) i--;
    return { state: withBuffer(s, buf.slice(0, i) + buf.slice(cursor), i), effect: null };
  }
  if (name === 'up') return { state: historyUp(s), effect: null };
  if (name === 'down') return { state: historyDown(s), effect: null };
  if ((name === 'tab' && key.shift) || key.sequence === '\x1b[Z' || (key.meta && name === 'w')) return { state: s, effect: { type: 'ui', action: 'cycle-drawer' } };
  if (key.ctrl && name === 'o') return { state: s, effect: { type: 'ui', action: 'toggle-pointer' } };
  if (key.meta && (name === '[' || key.sequence === '\x1b[')) return { state: s, effect: { type: 'ui', action: 'focus-pointer', delta: -1 } };
  if (key.meta && (name === ']' || key.sequence === '\x1b]')) return { state: s, effect: { type: 'ui', action: 'focus-pointer', delta: 1 } };
  if (key.meta && name === 'y') return { state: s, effect: { type: 'ui', action: 'cite-pointer' } };
  const altDigit = key.meta ? (name || (typeof key.sequence === 'string' && key.sequence.startsWith('\x1b') ? key.sequence.slice(1) : '')) : '';
  if (/^[1-5]$/.test(altDigit)) return { state: s, effect: { type: 'ui', action: 'filter', value: ['all', 'chat', 'bus', 'workers', 'ptrs'][Number(altDigit) - 1] } };
  if (name === 'pageup') return { state: s, effect: { type: 'ui', action: 'scroll', delta: 5 } };
  if (name === 'pagedown') return { state: s, effect: { type: 'ui', action: 'scroll', delta: -5 } };

  // TAB on an @mention prefix completes from key.workerIds; TAB on a lone slash prefix completes SLASH_COMMANDS.
  if (name === 'tab' && Array.isArray(key.workerIds)) {
    const m = /(?:^|\s)@([^\s@]*)$/.exec(buf.slice(0, cursor));
    if (m) {
      const atIdx = cursor - m[1].length - 1;
      const ids = key.workerIds.map((w) => String(w).replace(/^@/, '')).filter((w) => w.startsWith(m[1]));
      if (ids.length === 1) return { state: { ...withBuffer(s, `${buf.slice(0, atIdx)}@${ids[0]}${buf.slice(cursor)}`, atIdx + 1 + ids[0].length), popup: null }, effect: null };
      if (ids.length > 1) {
        let lcp = ids[0];
        for (const id of ids.slice(1)) while (!id.startsWith(lcp)) lcp = lcp.slice(0, -1);
        return { state: { ...withBuffer(s, `${buf.slice(0, atIdx)}@${lcp}${buf.slice(cursor)}`, atIdx + 1 + lcp.length), popup: { trigger: '@', prefix: lcp, items: ids.map((id) => `@${id}`), index: 0 } }, effect: null };
      }
      return { state: s, effect: null };
    }
  }
  if (name === 'tab' && buf.startsWith('/') && !/\s/.test(buf) && cursor === buf.length) {
    const matches = SLASH_COMMANDS.filter((c) => c.startsWith(buf.slice(1)));
    if (matches.length === 1) return { state: withBuffer(s, `/${matches[0]}`, matches[0].length + 1), effect: null };
  }
  if (!key.ctrl && !key.meta && typeof key.sequence === 'string' && key.sequence.length > 0 && isPrintable(key.sequence)) {
    const text = key.sequence === '\t' ? tabSpaces(buf, cursor) : key.sequence;
    return { state: insertText(s, text), effect: null };
  }
  return { state: s, effect: null };
}

/**
 * Parses a slash command line.
 * @param {string} line
 * @returns {null | {command: string, arg?: string} | {error: string}} null when not a slash command
 */
export function parseSlash(line) {
  if (typeof line !== 'string' || !line.startsWith('/')) return null;
  const body = line.slice(1).trim();
  const space = body.search(/\s/);
  const name = space === -1 ? body : body.slice(0, space);
  const arg = space === -1 ? '' : body.slice(space + 1).trim();
  if (name === '') return { error: 'empty slash command; try /help' };
  if (!SLASH_COMMANDS.includes(name)) return { error: `unknown command: /${name} (try /help)` };
  if (name === 'model') {
    if (arg === '') return { error: 'usage: /model <provider>/<model>' };
    return { command: 'model', arg };
  }
  return arg === '' ? { command: name } : { command: name, arg };
}
