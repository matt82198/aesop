// Pure `Claude Code × Antigravity` TUI chrome (`state.chrome === 'claude-agy'`). Zero I/O, clockless.
import { displayWidth, feedLines, peerLines, wrapText } from './render.mjs';
import { SLASH_COMMANDS } from './input.mjs';

const PAL = {
  reset: '\x1b[0m', bold: '\x1b[1m', dim: '\x1b[2m',
  qwen: '\x1b[38;5;141m', 'codex-app': '\x1b[38;5;78m', 'codex-cli': '\x1b[38;5;42m', codex: '\x1b[38;5;42m',
  agy: '\x1b[38;5;81m', claude: '\x1b[38;5;209m', haiku: '\x1b[38;5;214m',
  ptr: '\x1b[38;5;110m', ok: '\x1b[32m', err: '\x1b[31m',
};
const GROUPS = [['Qwen', ['qwen']], ['Codex', ['codex-app', 'codex-cli']], ['Agy', ['agy']], ['Claude', ['claude', 'haiku']]];
const RANK = { err: 4, act: 3, rev: 2, stag: 1, idle: 0 };
const SEG = new Intl.Segmenter(undefined, { granularity: 'grapheme' });
const SGR_TOKEN = /(\x1b\[[0-9;]*m)/g;
const paint = (color, code, s) => (color && code && s !== '' ? `${code}${s}${PAL.reset}` : String(s));

const glyphs = (u) => (u
  ? { act: '●', stag: '◐', idle: '○', rev: '◆', err: '✕', prompt: '❯ ', rule: '─', rail: '│', edge: '──►', lb: '⟦', rb: '⟧', col: '▸', exp: '▾', shaOk: 'sha256✓', shaBad: 'sha256✕', dot: '·', tl: '┌', tr: '┐', bl: '└', br: '┘' }
  : { act: '*', stag: '~', idle: 'o', rev: '?', err: 'x', prompt: '> ', rule: '-', rail: '|', edge: '-->', lb: '[', rb: ']', col: '>', exp: 'v', shaOk: 'sha256:ok', shaBad: 'sha256:bad', dot: '-', tl: '+', tr: '+', bl: '+', br: '+' });

function sliceCols(str, maxCols, padTo = 0, color = false) {
  let out = '', cols = 0, sawSgr = false, done = false;
  for (const part of String(str).split(SGR_TOKEN)) {
    if (!part) continue;
    if (part.startsWith('\x1b[')) { if (color && !done) { out += part; sawSgr = true; } continue; }
    if (done) continue;
    for (const { segment } of SEG.segment(part)) {
      const w = displayWidth(segment);
      if (cols + w > maxCols) { done = true; break; }
      out += segment;
      cols += w;
    }
  }
  if (color && sawSgr && !out.endsWith(PAL.reset)) out += PAL.reset;
  return padTo > cols ? out + ' '.repeat(padTo - cols) : out;
}

function normState(s) {
  const v = String(s || 'idle').toLowerCase();
  if (/err|fail|offline|dead/.test(v)) return 'err';
  if (/act|stream|run|busy|tool/.test(v)) return 'act';
  if (/rev|approv|wait|block/.test(v)) return 'rev';
  return /stag|queue|pend|start/.test(v) ? 'stag' : 'idle';
}

const wid = (w) => String(w?.id || w?.worker_id || w?.name || 'worker');

function familyKey(w) {
  const s = typeof w === 'string' ? w.toLowerCase() : `${w?.family || ''} ${w?.surface || ''} ${w?.kind || ''} ${w?.id || ''} ${w?.worker_id || ''} ${w?.name || ''} ${w?.model || ''}`.toLowerCase();
  if (s.includes('qwen') || s.includes('ollama')) return 'qwen';
  if (s.includes('codex-app')) return 'codex-app';
  if (s.includes('codex')) return 'codex-cli';
  if (s.includes('agy') || s.includes('antigravity') || s.includes('gemini')) return 'agy';
  return s.includes('haiku') ? 'haiku' : 'claude';
}

const topState = (list) => list.reduce((b, w) => (RANK[normState(w.state ?? w.status)] > RANK[b] ? normState(w.state ?? w.status) : b), 'idle');

function wrapPrefixed(first, rest, text, width, styleFn) {
  const pLen = Math.min(Math.max(displayWidth(first), displayWidth(rest)), Math.max(0, width - 1));
  const clean = String(text ?? '').replace(/\r/g, '');
  return wrapText(clean, Math.max(1, width - pLen)).map((b, i) => styleFn(`${sliceCols(i === 0 ? first : rest, pLen)}${b}`));
}

function ptrLines(ptr, state, width, color, g) {
  const bytes = Number(ptr.bytes ?? 0), kb = ptr.kb ?? (bytes >= 1024 ? `${(bytes / 1024).toFixed(1)}KB` : `${bytes}B`);
  const rawSrc = Array.isArray(ptr.raw ?? ptr.preview) ? (ptr.raw ?? ptr.preview).join('\n') : String(ptr.raw ?? ptr.content ?? ptr.body ?? ptr.text ?? ptr.preview ?? '');
  const raw = rawSrc === '' ? [] : rawSrc.replace(/\n$/, '').split('\n');
  const exp = Array.isArray(state.expandedPtrs) && state.expandedPtrs.includes(ptr.id);
  const sha = ptr.verified === false ? paint(color, PAL.err, g.shaBad) : paint(color, PAL.ok, g.shaOk);
  const out = [`${paint(color, PAL.ptr, `${exp ? g.exp : g.col} ${g.lb}ptr:${String(ptr.id ?? '').slice(0, 8)} ${g.dot} ${kb} ${g.dot} ${ptr.lines ?? raw.length} ln ${g.dot} `)}${sha}${paint(color, PAL.ptr, g.rb)}`];
  if (!exp && !ptr.quiet) for (const l of raw.slice(0, 3)) out.push(...wrapPrefixed(`  ${g.rail} `, `  ${g.rail} `, l, width, (s) => paint(color, PAL.dim, s)));
  else if (exp) raw.forEach((l, i) => out.push(...wrapPrefixed(`${String(i + 1).padStart(3, '0')} ${g.rail} `, `    ${g.rail} `, l, width, (s) => s)));
  return out;
}

function streamLines(state, width, color, g, filter) {
  const busSrc = filter === 'bus'
    ? (state.busThreads ?? [])
    : (state.busThreads ?? []).filter((b) => (b.from_agent || b.sender) !== 'tui' && Boolean(String(b.text ?? b.body ?? '').trim())).slice(-3);
  const entries = [...busSrc.map((b) => ({ role: 'bus', ...b })), ...(state.transcript ?? [])].filter((m) => {
    const isBus = m.role === 'bus' || Boolean(m.from_agent || m.to_agent || (m.sender && m.recipient)) || (m.role === 'feed' && m.kind === 'peer');
    if (filter === 'chat') return ['user', 'assistant', 'system', 'tool'].includes(m.role) && !isBus;
    if (filter === 'bus') return isBus;
    if (filter === 'workers') return m.role === 'worker' || m.role === 'feed' || Boolean(m.workerId || m.family);
    return filter === 'ptrs' ? Boolean(m.ptr) : true;
  });
  const out = [];
  for (const m of entries) {
    if (m.role === 'bus' || m.from_agent || m.to_agent || (m.sender && m.recipient)) {
      const from = m.from_agent || m.sender || m.from || 'agent', to = m.to_agent || m.recipient || m.to || m.peer || 'worker';
      out.push(`${paint(color, PAL.dim, g.rail)} ${paint(color, PAL[familyKey(from)], from)} ${paint(color, PAL.dim, g.edge)} ${paint(color, PAL[familyKey(to)], to)}${m.topic || m.job ? ` ${g.dot} ${m.topic || m.job}` : ''}`);
      if (m.text || m.body) out.push(...wrapPrefixed(`${g.rail}   `, `${g.rail}   `, m.text ?? m.body, width, (s) => paint(color, PAL.dim, s)));
    } else if (m.role === 'user') out.push(...wrapPrefixed(`you ${g.prompt}`, '      ', m.text, width, (s) => paint(color, PAL.bold, s)));
    else if (m.role === 'assistant' && m.streaming) {
      const spin = ['|', '/', '-', '\\'][((Math.trunc(state.status?.spinnerTick ?? 0) % 4) + 4) % 4];
      out.push(...wrapPrefixed('aesop > ', '        ', m.text ? `${m.text} ${spin}` : spin, width, (s) => paint(color, PAL.ok, s)));
    } else if (m.role === 'assistant') out.push(...wrapPrefixed(`${g.idle} aesop > `, '          ', m.ptr ? (m.summary ?? String(m.text ?? '').split('\n')[0]) : m.text, width, (s) => paint(color, PAL.ok, s)));
    else if (m.role === 'feed' && m.kind === 'peer' && m.dir === 'in') {
      const sender = m.from || m.peer || 'peer';
      out.push(...wrapPrefixed(`${g.act} @${sender}: `, '    ', m.prompt ?? m.text ?? '', width, (s) => paint(color, PAL[familyKey(sender)], s)));
    } else if (m.role === 'feed' && m.kind === 'peer') out.push(...peerLines(m, width, color));
    else if (m.role === 'feed') out.push(...feedLines(m, width, color, g.act === '●'));
    else if (m.role === 'worker') out.push(...wrapPrefixed(`${g[normState(m.state ?? m.status)]} @${m.workerId || m.from || m.peer || 'worker'}: `, '    ', m.text ?? m.prompt ?? m.body, width, (s) => paint(color, PAL[familyKey(m)], s)));
    else if (m.role === 'tool') out.push(...wrapPrefixed(`  ${g.rail} `, `  ${g.rail} `, m.text, width, (s) => paint(color, PAL.dim, s)));
    else {
      const isErr = /^(stream error:|error:)/i.test(m.text ?? '');
      out.push(...wrapPrefixed(`  ${isErr ? g.err : '*'} `, '    ', m.text, width, (s) => paint(color, isErr ? PAL.err : PAL.dim, s)));
    }
    if (m.ptr) out.push(...ptrLines(m.ptr, state, width, color, g));
  }
  return out;
}

function windowLines(lines, room, scrollOffset, width, color) {
  if (room <= 0) return [];
  const off = Math.max(0, Math.min(Math.trunc(scrollOffset ?? 0), Math.max(0, lines.length - 1)));
  const slice = lines.slice(0, Math.max(0, lines.length - off));
  if (slice.length <= room) return slice;
  return room === 1 ? slice.slice(-1) : [paint(color, PAL.dim, sliceCols(`(${slice.length - (room - 1)} earlier lines hidden)`, width)), ...slice.slice(slice.length - (room - 1))];
}

function popupBox(state, columns, color, g) {
  const p = state.popup;
  if (!p) return [];
  let raw = Array.isArray(p) ? p : (p.items ?? p.candidates ?? p.matches ?? null);
  if (!raw && typeof p === 'object') {
    const q = String(p.prefix ?? p.query ?? '');
    raw = (p.trigger === '@' || q.startsWith('@'))
      ? (state.workers ?? []).map((w) => `@${wid(w)}`).filter((id) => id.startsWith(q.startsWith('@') ? q : `@${q}`))
      : SLASH_COMMANDS.map((c) => `/${c}`).filter((c) => c.startsWith(q.startsWith('/') ? q : `/${q}`));
  }
  const items = (raw ?? []).map((it) => (typeof it === 'string' ? it : (it?.label ?? it?.id ?? it?.worker_id ?? ''))).filter(Boolean).slice(0, 6);
  if (!items.length) return [];
  const sel = Math.max(0, Math.trunc(p.selected ?? p.index ?? 0)) % items.length, inner = Math.max(1, Math.min(columns, 42) - 2);
  return [
    paint(color, PAL.dim, `${g.tl}${g.rule.repeat(inner)}${g.tr}`),
    ...items.map((it, i) => `${paint(color, PAL.dim, g.rail)}${sliceCols(`${i === sel ? g.col : ' '} ${it}`, inner, inner, color)}${paint(color, PAL.dim, g.rail)}`),
    paint(color, PAL.dim, `${g.bl}${g.rule.repeat(inner)}${g.br}`),
  ];
}

export function renderClaudeAgyFrame(state, { columns = 80, rows = 24, color = false, unicode = true, version = '0.0.0' } = {}) {
  const g = glyphs(unicode), filter = state.filter || 'all', status = state.status ?? {}, workers = Array.isArray(state.workers) ? state.workers : [];
  const liveCount = typeof state.liveCount === 'number' ? state.liveCount : workers.filter((w) => RANK[normState(w.state ?? w.status)] >= 1).length;
  const ptrIds = new Set([...(state.ptrs ?? []).map((p) => p.id), ...(state.transcript ?? []).map((m) => m.ptr?.id), ...(state.busThreads ?? []).map((b) => b.ptr?.id)].filter(Boolean));
  const r1L = `aesop ${version} ${g.dot} chat (/help)`, r1R = `[${filter}] ${liveCount} live ${g.dot} ptrs:${state.ptrCount ?? ptrIds.size}`;
  const byFam = (fk) => workers.filter((w) => familyKey(w) === fk);
  const badge = (fk, lbl = fk) => { const l = byFam(fk); return paint(color, PAL[fk], `${g[topState(l)]} ${lbl}:${l.length}`); };
  const cL = byFam('claude'), hL = byFam('haiku');
  const safeCols = columns > 24 ? columns - 1 : columns;
  const ribbon = [
    sliceCols(`${paint(color, PAL.bold, r1L)}${' '.repeat(Math.max(1, safeCols - displayWidth(r1L) - displayWidth(r1R)))}${paint(color, PAL.dim, r1R)}`, safeCols, 0, color),
    sliceCols([badge('qwen'), badge('codex-app'), badge('codex-cli', 'codex'), badge('agy'), `${paint(color, PAL.claude, `${g[topState(cL)]} claude`)}+${paint(color, PAL.haiku, `${g[topState(hL)]} haiku:${cL.length + hL.length}`)}`].join('  '), safeCols, 0, color),
  ];
  const ruleLine = paint(color, PAL.dim, g.rule.repeat(safeCols)), buf = String(state.inputBuffer ?? ''), cur = Math.min(Math.max(0, state.cursor ?? buf.length), buf.length);
  const hit = [...SEG.segment(buf)].find((c) => c.index === cur), curCh = hit && hit.segment !== '\n' ? hit.segment : ' ';
  const marked = color ? `${buf.slice(0, cur)}\x1b[7m${curCh}\x1b[27m${buf.slice(hit && hit.segment !== '\n' ? cur + hit.segment.length : cur)}` : `${buf.slice(0, cur)}_${buf.slice(cur)}`;
  const inputRows = marked.split('\n').map((seg, i) => sliceCols(`${i === 0 ? paint(color, PAL.bold, g.prompt) : '  '}${seg}`, safeCols, 0, color));
  const costPart = `cost $${typeof status.cost === 'number' ? Number(status.cost.toFixed(4)) : 0}`;
  const stripText = `${status.model || 'local'} via ${status.provider || 'pipe'} | ${filter} | ${status.tokensEstimated ? '~' : ''}${status.tokens ?? 0} tok | ${costPart} | ${((Math.max(0, status.elapsedMs ?? 0)) / 1000).toFixed(1)}s | ^O:ptr Shift+Tab:pool`;
  const hintRows = state.hint ? [sliceCols(paint(color, PAL.dim, `  ${state.hint}`), safeCols, 0, color)] : [];
  const popup = popupBox(state, safeCols, color, g);
  const composer = [ruleLine, ...inputRows, ruleLine, sliceCols(paint(color, PAL.dim, stripText), safeCols, 0, color)];

  const drawerOpen = state.drawerMode === 'open' || state.drawerMode === 'roster';
  const rankSort = (arr) => [...arr].sort((a, b) => RANK[normState(b.state ?? b.status)] - RANK[normState(a.state ?? a.status)]);
  const sel = workers.find((w) => wid(w) === (state.selectedWorkerId ?? state.selectedWorker)) ?? workers[0] ?? { id: 'qwen', family: 'qwen', state: 'idle', model: status.model || 'local', task: 'ready' };
  const insp1 = `Inspector ${g.dot} ${paint(color, PAL[familyKey(sel)], `${g[normState(sel.state ?? sel.status)]} @${wid(sel)}`)} (${sel.model || familyKey(sel)}) ${g.dot} ${sel.state ?? sel.status ?? 'idle'}`;
  const insp2 = `  task: ${sel.task || 'ready'}`, topExtra = [];
  if (drawerOpen && columns < 110) {
    topExtra.push(`${paint(color, PAL.bold, `${g.exp} Swarm Roster`)} ${paint(color, PAL.dim, `(Qwen ${g.dot} Codex ${g.dot} Agy ${g.dot} Claude)`)}`);
    for (const [title, fams] of GROUPS) {
      const l = rankSort(workers.filter((w) => fams.includes(familyKey(w))));
      const shown = l.slice(0, 4).map((w) => paint(color, PAL[familyKey(w)], `${g[normState(w.state ?? w.status)]} @${wid(w)}`)).join(' ');
      const extra = l.length > 4 ? paint(color, PAL.dim, ` +${l.length - 4}`) : '';
      topExtra.push(`  ${title.padEnd(6)} ${l.length ? `${shown}${extra}` : paint(color, PAL.dim, `${g.idle} idle`)}`);
    }
    topExtra.push(paint(color, PAL.dim, `  pool: ${workers.length} workers ${g.dot} ${liveCount} live`), ruleLine, insp1, insp2);
  }
  const bodyRoom = Math.max(0, rows - ribbon.length - topExtra.length - hintRows.length - popup.length - composer.length);
  let middle = [];
  if (drawerOpen && columns >= 110 && bodyRoom > 0) {
    const left = [paint(color, PAL.bold, `${g.exp} Swarm Roster`)];
    const perGrp = Math.max(1, Math.floor((bodyRoom - 5) / 4));
    for (const [title, fams] of GROUPS) {
      left.push(paint(color, PAL.dim, `[${title}]`));
      const l = rankSort(workers.filter((w) => fams.includes(familyKey(w))));
      if (!l.length) left.push(`  ${paint(color, PAL[fams[0]], `${g.idle} ${fams[0]} ${g.dot} idle`)}`);
      const cap = l.length > perGrp ? Math.max(1, perGrp - 1) : perGrp;
      for (const w of l.slice(0, cap)) left.push(`${wid(w) === wid(sel) ? g.col : ' '} ${paint(color, PAL[familyKey(w)], `${g[normState(w.state ?? w.status)]} @${wid(w)}`)} ${paint(color, PAL.dim, `${g.dot} ${w.task || w.state || w.status || 'idle'}`)}`);
      if (l.length > cap) left.push(paint(color, PAL.dim, `  +${l.length - cap} more in ${title.toLowerCase()}`));
    }
    const rightW = Math.max(1, safeCols - 56);
    const right = [insp1, insp2, paint(color, PAL.dim, g.rule.repeat(rightW)), ...windowLines(streamLines(state, rightW, color, g, filter), Math.max(0, bodyRoom - 3), state.scrollOffset, rightW, color)];
    for (let i = 0, n = Math.min(bodyRoom, Math.max(left.length, right.length)); i < n; i++) {
      middle.push(`${sliceCols(left[i] ?? '', 54, 54, color)}${paint(color, PAL.dim, g.rail)}${right[i] ? ` ${sliceCols(right[i], rightW, 0, color)}` : ''}`);
    }
  } else if (bodyRoom > 0) middle = windowLines(streamLines(state, safeCols, color, g, filter), bodyRoom, state.scrollOffset, safeCols, color);
  return [...ribbon, ...topExtra, ...middle, ...hintRows, ...popup, ...composer].map((l) => sliceCols(l, safeCols, 0, color)).slice(-rows).join('\n');
}
