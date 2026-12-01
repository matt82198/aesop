/**
 * Pure DEC mode 2026 synchronized-output viewport diff and dirty-row patcher.
 * @module chat/viewport
 */
import { displayWidth, stripAnsi } from './render.mjs';

export const SYNC_ON = '\x1b[?2026h';
export const SYNC_OFF = '\x1b[?2026l';
export const ERASE_LINE_TAIL = '\x1b[K';
export const CLEAR_TO_END = '\x1b[J';

export function physicalRows(plainLines, columns = 80) {
  const cols = Math.max(1, Math.trunc(columns ?? 80));
  return plainLines.reduce((n, l) => n + Math.max(1, Math.ceil(displayWidth(stripAnsi(l)) / cols)), 0);
}

export function resolveSyncOutput({ env = {}, color = false } = {}) {
  if (color !== true || env.TERM === 'dumb' || env.AESOP_SYNC_OUTPUT === '0') return false;
  return Boolean(
    env.AESOP_SYNC_OUTPUT === '1' || env.WT_SESSION || env.TERM_PROGRAM || (env.TERM && env.TERM !== 'dumb'),
  );
}

export function renderPatch(prevLines, nextFrame, { columns = 80, syncOutput = false, resized = false } = {}) {
  const frame = String(nextFrame);
  const lines = frame.split('\n');
  const plainLines = lines.map(stripAnsi);
  const wrap = (s) => (syncOutput ? `${SYNC_ON}${s}${SYNC_OFF}` : s);
  if (!prevLines || prevLines.length === 0) return { patch: wrap(frame), lines, plainLines };
  if (resized || !syncOutput) {
    const rowsNow = physicalRows(prevLines, columns);
    return { patch: wrap(`\r${rowsNow > 1 ? `\x1b[${rowsNow - 1}A` : ''}${CLEAR_TO_END}${frame}`), lines, plainLines };
  }
  if (prevLines.length === lines.length) {
    const dirty = [];
    for (let i = 0; i < lines.length; i++) if (prevLines[i] !== lines[i]) dirty.push(i);
    if (dirty.length === 0) return { patch: '', lines, plainLines };
    let cur = lines.length - 1;
    let out = '';
    for (const i of dirty) {
      if (i !== cur) out += `\x1b[${Math.abs(cur - i)}${i < cur ? 'A' : 'B'}`;
      out += `\r${lines[i]}${ERASE_LINE_TAIL}`;
      cur = i;
    }
    if (cur < lines.length - 1) out += `\x1b[${lines.length - 1 - cur}B`;
    out += '\r';
    return { patch: `${SYNC_ON}${out}${SYNC_OFF}`, lines, plainLines };
  }
  const up = prevLines.length > 1 ? `\x1b[${prevLines.length - 1}A` : '';
  const body = lines.map((l) => `${l}${ERASE_LINE_TAIL}`).join('\n');
  return { patch: `${SYNC_ON}\r${up}${body}${lines.length < prevLines.length ? CLEAR_TO_END : ''}${SYNC_OFF}`, lines, plainLines };
}
