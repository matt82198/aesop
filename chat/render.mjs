/**
 * Pure frame renderer for the interactive chat TUI.
 *
 * renderFrame(state, opts) turns a state snapshot into a string of lines joined by '\n'.
 * It has no I/O and no clock reads: elapsed time and the spinner tick come from state.status.
 * ANSI escapes are hand-written constants and only appear when color is true.
 *
 * Node stdlib only. The package.json version is read relative to this module.
 *
 * @module chat/render
 */

import { readFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { formatDuration, peerOutcome } from './peer_format.mjs';
import { renderClaudeAgyFrame } from './chrome.mjs';

const PACKAGE_JSON = join(dirname(fileURLToPath(import.meta.url)), '..', 'package.json');
const VERSION = JSON.parse(readFileSync(PACKAGE_JSON, 'utf8')).version;

const SGR = {
  reset: '\x1b[0m',
  bold: '\x1b[1m',
  dim: '\x1b[2m',
  reverse: '\x1b[7m',
  red: '\x1b[31m',
  green: '\x1b[32m',
  yellow: '\x1b[33m',
  cyan: '\x1b[36m',
};

const ASCII_SPINNER = ['|', '/', '-', '\\'];
const USER_PREFIX = 'you > ';
const ASSISTANT_PREFIX = 'aesop > ';
const SYSTEM_PREFIX = '  * ';
export const INPUT_PREFIX = '> ';

const GRAPHEME_SEGMENTER = new Intl.Segmenter(undefined, { granularity: 'grapheme' });

function segmentGraphemes(s) {
  const out = [];
  for (const part of GRAPHEME_SEGMENTER.segment(String(s))) out.push(part.segment);
  return out;
}

function isZeroWidthCodePoint(cp) {
  return (
    cp < 0x20 ||
    (cp >= 0x7f && cp <= 0x9f) ||
    (cp >= 0x0300 && cp <= 0x036f) ||
    (cp >= 0x1ab0 && cp <= 0x1aff) ||
    (cp >= 0x1dc0 && cp <= 0x1dff) ||
    (cp >= 0x200b && cp <= 0x200d) ||
    cp === 0x2060 ||
    (cp >= 0x20d0 && cp <= 0x20ff) ||
    (cp >= 0xfe00 && cp <= 0xfe0f) ||
    (cp >= 0xfe20 && cp <= 0xfe2f) ||
    cp === 0xfeff ||
    (cp >= 0xe0100 && cp <= 0xe01ef)
  );
}

function isWideCodePoint(cp) {
  return (
    (cp >= 0x1100 && cp <= 0x115f) ||
    (cp >= 0x231a && cp <= 0x231b) ||
    (cp >= 0x2329 && cp <= 0x232a) ||
    (cp >= 0x23e9 && cp <= 0x23f3) ||
    (cp >= 0x23f8 && cp <= 0x23fa) ||
    (cp >= 0x25fd && cp <= 0x25fe) ||
    (cp >= 0x2614 && cp <= 0x2615) ||
    (cp >= 0x2648 && cp <= 0x2653) ||
    cp === 0x267f ||
    cp === 0x2693 ||
    cp === 0x26a1 ||
    (cp >= 0x26aa && cp <= 0x26ab) ||
    (cp >= 0x26bd && cp <= 0x26be) ||
    (cp >= 0x26c4 && cp <= 0x26c5) ||
    cp === 0x26ce ||
    cp === 0x26d4 ||
    cp === 0x26ea ||
    (cp >= 0x26f2 && cp <= 0x26f3) ||
    cp === 0x26f5 ||
    cp === 0x26fa ||
    cp === 0x26fd ||
    cp === 0x2705 ||
    (cp >= 0x270a && cp <= 0x270b) ||
    cp === 0x2728 ||
    cp === 0x274c ||
    cp === 0x274e ||
    (cp >= 0x2753 && cp <= 0x2755) ||
    cp === 0x2757 ||
    (cp >= 0x2795 && cp <= 0x2797) ||
    cp === 0x27b0 ||
    cp === 0x27bf ||
    (cp >= 0x2b1b && cp <= 0x2b1c) ||
    cp === 0x2b50 ||
    cp === 0x2b55 ||
    (cp >= 0x2e80 && cp <= 0xa4cf && cp !== 0x303f) ||
    (cp >= 0xac00 && cp <= 0xd7a3) ||
    (cp >= 0xf900 && cp <= 0xfaff) ||
    (cp >= 0xfe10 && cp <= 0xfe19) ||
    (cp >= 0xfe30 && cp <= 0xfe6f) ||
    (cp >= 0xff00 && cp <= 0xff60) ||
    (cp >= 0xffe0 && cp <= 0xffe6) ||
    cp === 0x1f004 ||
    cp === 0x1f0cf ||
    cp === 0x1f18e ||
    (cp >= 0x1f1e6 && cp <= 0x1f1ff) ||
    (cp >= 0x1f201 && cp <= 0x1f251) ||
    (cp >= 0x1f300 && cp <= 0x1f64f) ||
    (cp >= 0x1f680 && cp <= 0x1f6ff) ||
    (cp >= 0x1f900 && cp <= 0x1f9ff) ||
    (cp >= 0x1fa70 && cp <= 0x1faff) ||
    (cp >= 0x20000 && cp <= 0x3fffd)
  );
}

// Terminal columns one extended grapheme cluster occupies: CJK, fullwidth, VS16/ZWJ emoji take two.
function graphemeWidth(cluster) {
  const cps = [...cluster].map((ch) => ch.codePointAt(0));
  if (cps.length === 0 || cps.every(isZeroWidthCodePoint)) return 0;
  if (cps.includes(0xfe0f) || cps.includes(0x20e3)) return 2;
  if (cps.includes(0xfe0e)) return cps.some((cp) => cp >= 0x2e80 && isWideCodePoint(cp)) ? 2 : 1;
  return cps.some(isWideCodePoint) ? 2 : 1;
}

/**
 * Visible width of a string in terminal columns (wide characters and emoji clusters count two).
 * @param {string} s
 * @returns {number}
 */
export function displayWidth(s) {
  let w = 0;
  for (const cluster of segmentGraphemes(s)) w += graphemeWidth(cluster);
  return w;
}

// Fast path for the common line: pure single-unit characters, no leading space, and it already fits.
// Its wrap is the line itself, so the grapheme segmentation below is skipped.
function isNarrowSingleLine(para, width) {
  if (para.length > width) return false;
  if (para.length > 0 && para.charCodeAt(0) === 0x20) return false;
  for (let i = 0; i < para.length; i += 1) {
    if (para.charCodeAt(i) >= 0x300) return false;
  }
  return true;
}

/**
 * Wraps `text` to `width` display columns. Existing newlines are kept; words longer than
 * the width are hard-broken on grapheme cluster boundaries. Always returns at least one line.
 * @param {string} text
 * @param {number} width visible columns available (>= 1)
 * @returns {string[]}
 */
export function wrapText(text, width) {
  const out = [];
  for (const para of String(text).split('\n')) {
    if (isNarrowSingleLine(para, width)) {
      out.push(para);
      continue;
    }
    let cur = '';
    let curW = 0;
    for (let word of para.split(' ')) {
      let wordW = displayWidth(word);
      if (wordW > width) {
        if (cur !== '') {
          out.push(cur);
          cur = '';
          curW = 0;
        }
        // Segment once and walk the clusters forward, so a long unspaced word costs O(L), not O(L^2).
        const clusters = segmentGraphemes(word);
        let idx = 0;
        let remW = wordW;
        while (remW > width) {
          let piece = '';
          let pieceW = 0;
          let i = idx;
          for (; i < clusters.length; i++) {
            const cw = graphemeWidth(clusters[i]);
            if (pieceW + cw > width) break;
            piece += clusters[i];
            pieceW += cw;
          }
          if (i === idx) {
            // A single grapheme wider than the column: emit it whole rather than loop forever.
            piece = clusters[idx];
            pieceW = graphemeWidth(piece);
            i = idx + 1;
          }
          out.push(piece);
          remW -= pieceW;
          idx = i;
        }
        word = clusters.slice(idx).join('');
        wordW = remW;
      }
      if (cur === '') {
        cur = word;
        curW = wordW;
      } else if (curW + 1 + wordW <= width) {
        cur += ` ${word}`;
        curW += 1 + wordW;
      } else {
        out.push(cur);
        cur = word;
        curW = wordW;
      }
    }
    out.push(cur);
  }
  return out;
}

/**
 * Builds wrapped lines for one message. The prefix is plain text for width accounting;
 * `paint` styles each finished line (identity when color is off).
 * @returns {string[]}
 */
function block(firstPrefix, restPrefix, text, columns, paint) {
  // The prefix gives way before the text does: it is clipped so at least one column stays for body.
  const prefixLen = Math.min(Math.max(firstPrefix.length, restPrefix.length), Math.max(0, columns - 1));
  const width = columns - prefixLen;
  return wrapText(text, width).map((body, i) => {
    const prefix = i === 0 ? firstPrefix : restPrefix;
    return paint(`${prefix.slice(0, prefixLen)}${body}`);
  });
}

/**
 * @param {string} style one of the SGR keys, or '' for no style
 * @param {boolean} color
 * @returns {(s: string) => string}
 */
function painter(style, color) {
  if (!color || style === '') return (s) => s;
  return (s) => `${SGR[style]}${s}${SGR.reset}`;
}

function spinnerGlyph(tick) {
  const n = ASCII_SPINNER.length;
  return ASCII_SPINNER[((Math.trunc(tick) % n) + n) % n];
}

function formatElapsed(ms) {
  return `${(Math.max(0, ms) / 1000).toFixed(1)}s`;
}

/**
 * Decides whether ANSI color is on. NO_COLOR (non-empty) and --no-color both force it off and win
 * over FORCE_COLOR. FORCE_COLOR (non-empty, not "0") forces it on even without a TTY.
 * @param {{env?: Record<string, string|undefined>, argv?: string[], isTTY?: boolean}} [opts]
 * @returns {boolean}
 */
export function resolveColor({ env = {}, argv = [], isTTY = false } = {}) {
  if (env.NO_COLOR !== undefined && env.NO_COLOR !== '') return false;
  if (argv.includes('--no-color')) return false;
  if (env.FORCE_COLOR !== undefined && env.FORCE_COLOR !== '' && env.FORCE_COLOR !== '0') return true;
  return isTTY === true;
}

/**
 * Decides whether box-drawing characters are safe. An explicit boolean wins; TERM=dumb and an
 * unknown Windows console (no TERM, no Windows Terminal session) fall back to ASCII. Otherwise the
 * first non-empty locale variable among LC_ALL, LC_CTYPE, LANG decides: UTF-8 (any case, "utf8"
 * or "UTF-8") is unicode, and any other value such as "C" or "POSIX" is not.
 * @param {{env?: Record<string, string|undefined>, unicode?: boolean}} [opts]
 * @returns {boolean}
 */
export function resolveUnicode({ env = {}, unicode } = {}) {
  if (typeof unicode === 'boolean') return unicode;
  if (env.TERM === 'dumb') return false;
  if (process.platform === 'win32' && !env.TERM && !env.WT_SESSION) return false;
  const locale = [env.LC_ALL, env.LC_CTYPE, env.LANG].find((v) => typeof v === 'string' && v !== '');
  if (locale !== undefined) return /utf-?8/i.test(locale);
  return true;
}

// Background `aesop ask` job from the activity feed: dim header, prompt, collapsed stdin preview,
// the streamed answer, then a status line. Display-only; never part of any model context.
const FEED_PREVIEW_LINES = 3;
export function feedLines(msg, columns, color, unicode) {
  const dim = painter('dim', color);
  const pad = '  ';
  const out = [];
  out.push(...block('', '', `${unicode ? '⇢' : '->'} ${msg.from} ${unicode ? '→' : '=>'} ${msg.model || '?'}`, columns, dim));
  out.push(...block(`${pad}? `, `${pad}  `, msg.prompt, columns, dim));
  const preview = String(msg.preview ?? '').split('\n').filter((l, i, a) => !(i === a.length - 1 && l === ''));
  if (preview.length > 0 && preview[0] !== '') {
    const bar = unicode ? '│' : '|';
    for (const l of preview.slice(0, FEED_PREVIEW_LINES)) out.push(...block(`${pad}${bar} `, `${pad}${bar} `, l, columns, dim));
    const more = preview.length - FEED_PREVIEW_LINES;
    const tail = `${msg.previewBytes ?? 0} bytes piped${more > 0 ? `, ${more} more line${more === 1 ? '' : 's'} hidden` : ''}`;
    out.push(...block(`${pad}${bar} `, `${pad}${bar} `, `(${tail})`, columns, dim));
  }
  if (msg.text) out.push(...block(pad, pad, msg.text.replace(/\n+$/, ''), columns, painter('green', color)));
  let status;
  if (msg.status === null || msg.status === undefined) status = '...';
  else {
    const secs = typeof msg.elapsedMs === 'number' ? ` ${(msg.elapsedMs / 1000).toFixed(1)}s` : '';
    status = msg.status === 'ok' ? `done${secs}` : `${msg.status}${msg.error ? `: ${msg.error}` : ''}${secs}`;
  }
  const bad = msg.status && msg.status !== 'ok';
  out.push(...block(pad, pad, status, columns, painter(bad ? 'red' : 'dim', color)));
  return out;
}

// Peer-bus row (chat/peer_bus.mjs): an outbound dispatch shows "-> peer job running <elapsed>", then the
// full body (first PEER_BODY_LINES lines, then "(+N lines)"), then "<- peer job <outcome>" when it ends.
// An inbound post shows "<- peer job <outcome>" and its body. Peer output is never part of a row.
const PEER_BODY_LINES = 40;
export function peerLines(msg, columns, color) {
  const paint = painter('dim', color);
  const pad = '  ';
  const out = [];
  const ended = msg.status !== null && msg.status !== undefined;
  const outcome = peerOutcome({ status: msg.status, exit: msg.exit, reason: msg.reason, elapsed_ms: msg.elapsedMs });
  if (msg.dir === 'in') {
    out.push(...block('', '', `<- ${msg.peer}  ${msg.job}  ${outcome}`, columns, painter(msg.status === 'ok' ? 'dim' : 'red', color)));
  } else if (!ended) {
    // runningMs is stamped by the TUI ticker (chat/cli.mjs): renderFrame reads no clock.
    const elapsed = formatDuration(msg.runningMs ?? 0);
    out.push(...block('', '', `-> ${msg.peer}  ${msg.job}  running ${elapsed}`, columns, paint));
  } else {
    out.push(...block('', '', `-> ${msg.peer}  ${msg.job}`, columns, paint));
  }
  const lines = String(msg.body ?? '').replace(/\n+$/, '').split('\n');
  for (const l of lines.slice(0, PEER_BODY_LINES)) out.push(...block(pad, pad, l, columns, paint));
  if (lines.length > PEER_BODY_LINES) {
    const more = lines.length - PEER_BODY_LINES;
    out.push(...block(pad, pad, `(+${more} lines)`, columns, paint));
  }
  if (msg.dir !== 'in' && ended) {
    const sent = msg.sent ? `  SENT ${msg.sent}` : '';
    out.push(...block('', '', `<- ${msg.peer}  ${msg.job}  ${outcome}${sent}`, columns, painter(msg.status === 'ok' ? 'green' : 'red', color)));
  }
  return out;
}

// Per-message line cache. A completed plain message renders the same bytes for a given
// (columns, color, unicode), so its wrapped lines are memoized on the message object. Keyed on
// the object (WeakMap) so a dropped message frees its lines; role and text are re-checked so an
// edited message never serves stale lines. Streaming and feed/peer rows are never cached: they
// change in place (spinner, status, body, elapsed) without changing role or text.
const MSG_CACHE = new WeakMap();
const MAX_STYLE_VARIANTS = 4;

function renderMessageLines(msg, spinner, columns, color, unicode) {
  const isCacheable = msg !== null && typeof msg === 'object' && !msg.streaming && msg.role !== 'feed';
  const styleKey = `${columns}:${color ? 1 : 0}:${unicode ? 1 : 0}`;
  let entry;
  if (isCacheable) {
    entry = MSG_CACHE.get(msg);
    if (entry !== undefined && entry.role === msg.role && entry.text === msg.text) {
      const cachedLines = entry.variants.get(styleKey);
      if (cachedLines !== undefined) return cachedLines;
    } else {
      entry = undefined;
    }
  }

  let lines;
  if (msg.role === 'user') {
    lines = block(USER_PREFIX, ' '.repeat(USER_PREFIX.length), msg.text, columns, painter('bold', color));
  } else if (msg.role === 'assistant') {
    let text = msg.text ?? '';
    if (msg.streaming) text = `${text}${text ? ' ' : ''}${spinner ?? ''}`;
    lines = block(ASSISTANT_PREFIX, ' '.repeat(ASSISTANT_PREFIX.length), text, columns, painter('green', color));
  } else if (msg.role === 'feed' && msg.kind === 'peer') {
    lines = peerLines(msg, columns, color);
  } else if (msg.role === 'feed') {
    lines = feedLines(msg, columns, color, unicode);
  } else if (msg.role === 'tool') {
    const border = `    ${unicode ? '│' : '|'} `;
    lines = block(border, border, msg.text, columns, painter('yellow', color));
  } else {
    // Errors stand out in red so a failed turn is never mistaken for normal output.
    const style = /^(stream error:|error:)/.test(msg.text) ? 'red' : 'dim';
    lines = block(SYSTEM_PREFIX, ' '.repeat(SYSTEM_PREFIX.length), msg.text, columns, painter(style, color));
  }

  if (isCacheable) {
    if (entry === undefined) {
      entry = { role: msg.role, text: msg.text, variants: new Map() };
      MSG_CACHE.set(msg, entry);
    } else if (entry.variants.size >= MAX_STYLE_VARIANTS) {
      entry.variants.delete(entry.variants.keys().next().value);
    }
    entry.variants.set(styleKey, lines);
  }
  return lines;
}

/** Keep command boundaries visible without emitting terminal control sequences. */
export function escapeApprovalText(text) {
  return String(text ?? '').replace(/[\\\x00-\x1f\x7f-\x9f\u2028\u2029\u202a-\u202e\u2066-\u2069]/g, (ch) => {
    if (ch === '\\') return '\\\\';
    if (ch === '\n') return '\\n';
    if (ch === '\r') return '\\r';
    if (ch === '\t') return '\\t';
    return '\\u' + ch.charCodeAt(0).toString(16).padStart(4, '0');
  });
}

function shortSessionLabel(session) {
  const s = escapeApprovalText(session || 'unknown');
  if (/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(s)) return s.slice(0, 8);
  return s.length > 24 ? s.slice(0, 24) : s;
}

/**
 * Pure renderer for the pinned list of pending agy approval requests.
 * Returns [] when there are no pending requests so normal frames stay byte-identical.
 * @param {Array<{id?: string, session?: string, cwd?: string, request?: string, tool?: string}>|undefined} pendingApprovals
 * @param {number} columns
 * @param {boolean} color
 * @param {boolean} unicode
 * @returns {string[]}
 */
export function renderApprovalLines(pendingApprovals, columns, color, unicode) {
  return approvalPanel(pendingApprovals, columns, color, unicode, Infinity).lines;
}

function approvalPanel(pendingApprovals, columns, color, unicode, budget) {
  const lines = [];
  const visible = new Map();
  if (!Array.isArray(pendingApprovals) || !pendingApprovals.length || budget <= 0) return { lines, visible };
  const bar = unicode ? '─' : '-';
  const sep = unicode ? '│' : '|';
  const title = `Pending agy approvals (${pendingApprovals.length}) [/approve <#|id> | /deny <#|id> [reason]]`;
  const headerText = `${bar}${bar} ${title} ${bar}${bar}`;
  const heading = block('', '', headerText, columns, painter('yellow', color));
  if (heading.length < budget) lines.push(...heading);
  else if (budget > 1) lines.push(painter('yellow', color)(title.slice(0, columns)));
  let hidden = 0;
  let firstHidden = '';
  for (let i = 0; i < pendingApprovals.length; i += 1) {
    const req = pendingApprovals[i] ?? {};
    const rowNum = Number.isInteger(req.rowNum) && req.rowNum > 0 ? req.rowNum : i + 1;
    const num = `[${rowNum}] `;
    const session = shortSessionLabel(req.session);
    const dir = escapeApprovalText(req.cwd || '?');
    const cmd = escapeApprovalText(req.request || req.tool || '?');
    const row = `session=${session} dir=${dir} ${sep} ${cmd}`;
    // The word wrapper can drop runs of spaces. Spell those and trailing
    // spaces explicitly, then mark hard continuations in the reserved gutter
    // so only an unmarked line break stands for a single space.
    const text = row.replace(/ {2,}| $/g, (spaces) => '\\u0020'.repeat(spaces.length));
    const prefix = '  ' + num;
    const indent = ' '.repeat(prefix.length);
    const paint = painter('cyan', color);
    let offset = 0;
    const parts = wrapText(text, Math.max(1, columns - prefix.length));
    const wrapped = parts.map((part, index) => {
      const boundary = index > 0 && text[offset] === ' ';
      if (boundary) offset += 1;
      offset += part.length;
      return paint((index === 0 ? prefix : boundary ? indent : '  +'.padEnd(prefix.length)) + part);
    });
    // Reserve one summary line and keep the original labels even when a row cannot fit.
    const reserve = Number(hidden > 0 || i + 1 < pendingApprovals.length);
    if (lines.length + wrapped.length + reserve > budget ||
        parts.some((part) => prefix.length + displayWidth(part) > columns)) {
      if (!hidden) firstHidden = num + session;
      hidden += 1;
      continue;
    }
    lines.push(...wrapped);
    const { rowNum: label, ...record } = req;
    visible.set(rowNum, record);
  }
  if (hidden) {
    const warning = firstHidden + ' | ' + hidden + ' hidden - enlarge terminal';
    const compact = firstHidden.split(' ')[0] + ' ' + hidden + ' hidden';
    lines.push(painter('yellow', color)((displayWidth(warning) <= columns ? warning : compact).slice(0, columns)));
  }
  return { lines, visible };
}

function classicLayout(state, columns, color, unicode) {
  const status = state.status ?? {};
  const divider = (unicode ? '─' : '-').repeat(columns);
  const footer = [];
  if (state.hint) footer.push(...block('  ', '  ', state.hint, columns, painter('dim', color)));
  footer.push(painter('dim', color)(divider));
  const statusText = [
    `${status.model ?? ''} via ${status.provider ?? ''}`,
    `cwd ${status.cwd ?? ''}`,
    `tokens ${status.tokensEstimated ? '~' : ''}${status.tokens ?? 0}`,
    ...(typeof status.cost === 'number' ? [`cost $${Number(status.cost.toFixed(4))}`] : []),
    formatElapsed(status.elapsedMs ?? 0),
  ].join(' | ');
  footer.push(...block('', '', statusText, columns, painter('reverse', color)));

  const buffer = state.inputBuffer ?? '';
  const cursor = Math.min(Math.max(0, state.cursor ?? buffer.length), buffer.length);
  const marked = `${buffer.slice(0, cursor)}_${buffer.slice(cursor)}`;
  marked.split('\n').forEach((seg, idx) => {
    footer.push(...block(idx === 0 ? INPUT_PREFIX : '  ', '  ', seg, columns, (s) => s));
  });

  return footer;
}

function frameLayout(state, opts = {}) {
  const columns = Math.max(1, Math.trunc(opts.columns ?? 80));
  const rows = Math.max(1, Math.trunc(opts.rows ?? 24));
  const color = opts.color === true;
  const unicode = opts.unicode === true;
  const agy = state.chrome === 'claude-agy';
  const footer = agy ? [] : classicLayout(state, columns, color, unicode);
  const banner = agy ? [] : block('', '', `aesop ${VERSION} - chat (type /help for commands)`, columns, painter('bold', color));
  const hasTranscript = (Array.isArray(state.transcript) && state.transcript.length > 0)
    || (agy && Array.isArray(state.busThreads) && state.busThreads.length > 0);
  const drawerOpen = state.drawerMode === 'open' || state.drawerMode === 'roster';
  // When stream lines exist, reserve the 2-row presence ribbon and drawer header/stack
  // rows so renderClaudeAgyFrame keeps bodyRoom > 0; with an empty stream, approvals
  // can still reclaim the clipped top chrome without shrinking below selectable rows.
  const agyTopRows = hasTranscript ? 2 + (drawerOpen ? (columns < 110 ? 9 : 3) : 0) : 0;
  const baseReserved = agy
    ? 3 + agyTopRows + String(state.inputBuffer ?? '').split('\n').length + Number(!!state.hint) + (state.popup ? 8 : 0)
    : footer.length + banner.length;
  const available = Math.max(0, rows - baseReserved);
  const transcriptReserve = available > 3
    ? Math.min(Math.max(2, Math.floor(available / 4)), available - 3)
    : (hasTranscript ? Math.min(1, available) : 0);
  const panelBudget = Math.max(0, available - transcriptReserve);
  const panel = approvalPanel(state.pendingApprovals, columns, color, unicode, panelBudget);
  return { columns, rows, color, unicode, agy, footer, banner, panel };
}

/** Same layout as the CLI frame. Hidden or partially visible requests are never selectable. */
export function displayedApprovalRows(state, opts) {
  return frameLayout(state, opts).panel.visible;
}

/**
 * Renders one full frame. Layout: banner, transcript, optional hint, divider, status bar,
 * input. When the frame is taller than `rows`, the oldest transcript lines are dropped first.
 * The streaming spinner sits on the streaming assistant line only, so a tick change never
 * touches any other line.
 *
 * @param {object} state {transcript, inputBuffer?, cursor?, status, mode?, hint?}
 * @param {{columns?: number, rows?: number, color?: boolean, unicode?: boolean}} [opts]
 * @returns {string}
 */
export function renderFrame(state, opts) {
  const { columns, rows, color, unicode, agy, footer, banner, panel } = frameLayout(state, opts);
  const approvals = panel.lines;
  if (agy) {
    return renderClaudeAgyFrame(state, { columns, rows, color, unicode, version: VERSION, approvalRows: approvals });
  }
  const spinner = spinnerGlyph(state.status?.spinnerTick ?? 0);
  const header = [...banner, ...approvals];
  const room = rows - header.length - footer.length;
  // Oldest transcript lines go first. With no room left for the transcript, the banner goes too,
  // so the frame never exceeds rows and the input line (the last footer line) always stays.
  if (room <= 0) return [...header, ...footer].slice(-rows).join('\n');

  // Walk newest-to-oldest so only the visible bottom window is assembled while cached line counts
  // still yield the exact `(N earlier lines hidden)` header count.
  const rawTranscript = state.transcript ?? [];
  const tailChunks = [];
  let collected = 0;
  let totalLines = 0;
  for (let i = rawTranscript.length - 1; i >= 0; i -= 1) {
    const msgLines = renderMessageLines(rawTranscript[i], spinner, columns, color, unicode);
    totalLines += msgLines.length;
    if (collected < room && msgLines.length > 0) {
      const need = room - collected;
      const slice = msgLines.length <= need ? msgLines : msgLines.slice(msgLines.length - need);
      tailChunks.push(slice);
      collected += slice.length;
    }
  }

  const tailLines = [];
  for (let i = tailChunks.length - 1; i >= 0; i -= 1) {
    tailLines.push(...tailChunks[i]);
  }

  if (totalLines <= room) return [...header, ...tailLines, ...footer].join('\n');
  // One row of the room goes to the marker that says how much transcript is hidden above.
  const kept = room - 1;
  const hidden = totalLines - kept;
  const marker = painter('dim', color)(`(${hidden} earlier lines hidden)`.slice(0, columns));
  const keptLines = kept > 0 ? tailLines.slice(tailLines.length - kept) : [];
  return [...header, marker, ...keptLines, ...footer].join('\n');
}
