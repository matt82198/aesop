import { test } from 'node:test';
import { strict as assert } from 'node:assert';
import { renderFrame, displayWidth } from '../chat/render.mjs';
import { renderClaudeAgyFrame } from '../chat/chrome.mjs';

const strip = (s) => s.replace(/\x1b\[[0-9;?]*[A-Za-z]/g, '');
const WORKERS = [
  { id: 'qwen-30b', family: 'qwen', state: 'active', model: 'qwen3:30b', task: '修復バグ 🚀👨‍💻' },
  { id: 'codex-app', family: 'codex-app', state: 'staggered', model: 'gpt-5', task: 'queue' },
  { id: 'codex-1', family: 'codex-cli', state: 'idle', model: 'o4-mini', task: 'ready' },
  { id: 'agy-lane', family: 'agy', state: 'review', model: 'gemini-3', task: 'audit PR' },
  { id: 'claude-op', family: 'claude', state: 'active', model: 'opus', task: 'orchestrate' },
  { id: 'haiku-v', family: 'haiku', state: 'error', model: 'haiku', task: 'lint gate' },
];
const PTR = { id: 'deadbeef99887766', bytes: 2048, lines: 5, verified: true, raw: 'alpha\nbeta\ngamma\ndelta\nepsilon' };

const baseState = (over = {}) => ({
  chrome: 'claude-agy',
  workers: WORKERS,
  transcript: [
    { role: 'user', text: 'check diff' },
    { role: 'assistant', text: 'diff verified', ptr: PTR },
    { role: 'bus', from_agent: 'claude', to_agent: 'qwen', text: 'run gate' },
    { role: 'system', text: 'error: sample fault' },
  ],
  inputBuffer: 'ping @qwen',
  cursor: 10,
  status: { model: 'qwen3:30b', provider: 'ollama', tokens: 128, cost: 0, elapsedMs: 1200, spinnerTick: 0 },
  ...over,
});

test('classic_renderFrame_unchanged_without_claude_agy_flag', () => {
  const lines = renderFrame({ transcript: [], inputBuffer: 'hi', cursor: 2, status: {} }, { columns: 60, rows: 10 }).split('\n');
  assert.ok(lines[0].includes('/help') && lines[lines.length - 1] === '> hi_');
});

test('presence_ribbon_5_families_semantic_sgr_and_tick_independence', () => {
  const [r1, r2] = strip(renderFrame(baseState({ workers: [], transcript: [] }), { columns: 80, rows: 24, unicode: true })).split('\n');
  assert.ok(r1.includes('chat (/help)') && r1.includes('[all] 0 live · ptrs:0'), r1);
  for (const fam of ['qwen', 'codex-app', 'codex', 'agy', 'claude', 'haiku']) assert.ok(r2.includes(fam), `missing ${fam}`);
  const colored = renderFrame(baseState(), { columns: 100, rows: 28, color: true, unicode: true });
  for (const code of ['\x1b[38;5;141m', '\x1b[38;5;78m', '\x1b[38;5;42m', '\x1b[38;5;81m', '\x1b[38;5;209m', '\x1b[38;5;214m', '\x1b[38;5;110m', '\x1b[32m', '\x1b[31m', '\x1b[2m', '\x1b[7m']) {
    assert.ok(colored.includes(code), `missing SGR ${JSON.stringify(code)}`);
  }
  assert.equal(renderFrame(baseState({ status: { spinnerTick: 0 } }), { columns: 80, rows: 24, unicode: true }), renderFrame(baseState({ status: { spinnerTick: 3 } }), { columns: 80, rows: 24, unicode: true }));
});

test('compact_80x24_and_wide_140x40_split_studio_cjk_emoji_alignment', () => {
  const compact = strip(renderFrame(baseState({ drawerMode: 'open', selectedWorkerId: 'agy-lane' }), { columns: 80, rows: 24, unicode: true }));
  const cLines = compact.split('\n');
  assert.ok(cLines.length <= 24 && cLines.every((l) => displayWidth(l) <= 80));
  assert.ok(compact.includes('Swarm Roster') && compact.includes('agy-lane') && compact.includes('^O:ptr Shift+Tab:pool'));

  const wide = strip(renderClaudeAgyFrame(baseState({ drawerMode: 'open', selectedWorkerId: 'qwen-30b' }), { columns: 140, rows: 40, color: false, unicode: true, version: '0.6.0' }));
  const wLines = wide.split('\n');
  assert.ok(wLines.length <= 40 && wLines.every((l) => displayWidth(l) <= 140));
  for (const grp of ['Qwen', 'Codex', 'Agy', 'Claude']) assert.ok(wide.includes(grp));
  const splitRows = wLines.slice(2, -4).filter((l) => l.includes('│'));
  assert.ok(splitRows.length >= 6);
  for (const row of splitRows) assert.equal(displayWidth(row.slice(0, row.indexOf('│'))), 54, row);
});

test('pointer_ctrl_o_lossless_expansion_swimlanes_filter_scroll_and_popup', () => {
  const collapsed = strip(renderFrame(baseState(), { columns: 90, rows: 26, unicode: true }));
  assert.ok(collapsed.includes('⟦ptr:deadbeef · 2.0KB · 5 ln · sha256✓⟧') && collapsed.includes('│ alpha') && !collapsed.includes('epsilon'));
  const expanded = strip(renderFrame(baseState({ expandedPtrs: [PTR.id] }), { columns: 90, rows: 30, unicode: true }));
  assert.ok(expanded.includes('001 │ alpha') && expanded.includes('005 │ epsilon') && collapsed.includes('claude ──► qwen'));
  const busOnly = strip(renderFrame(baseState({ filter: 'bus' }), { columns: 90, rows: 24, unicode: true }));
  assert.ok(busOnly.includes('claude ──► qwen') && !busOnly.includes('check diff'));

  const many = Array.from({ length: 25 }, (_, i) => ({ role: 'user', text: `msg-${i}` }));
  const clipped = strip(renderFrame(baseState({ transcript: many, scrollOffset: 0 }), { columns: 80, rows: 14, unicode: true }));
  assert.match(clipped, /\(\d+ earlier lines? hidden\)/);
  assert.notEqual(clipped, strip(renderFrame(baseState({ transcript: many, scrollOffset: 5 }), { columns: 80, rows: 14, unicode: true })));

  const withPopup = strip(renderFrame(baseState({ popup: { items: ['@qwen-30b', '@codex-app'], index: 0 } }), { columns: 80, rows: 24, unicode: true })).split('\n');
  const popIdx = withPopup.findIndex((l) => l.includes('@qwen-30b')), compIdx = withPopup.findIndex((l) => l.startsWith('❯ '));
  assert.ok(popIdx > 1 && popIdx < compIdx);
});

test('color_false_zero_esc_unicode_false_ascii_clockless_and_bounds', () => {
  const realNow = Date.now;
  Date.now = () => { throw new Error('R3 clock read forbidden'); };
  try {
    const noColor = renderFrame(baseState({ drawerMode: 'open', popup: ['@qwen-30b'] }), { columns: 80, rows: 24, color: false, unicode: true });
    assert.ok(!noColor.includes('\x1b') && noColor.includes('ping @qwen_'));
    const ascii = renderFrame(baseState({ workers: WORKERS.map((w) => ({ ...w, task: 'ascii task' })), drawerMode: 'open', popup: ['@qwen-30b'] }), { columns: 80, rows: 30, color: false, unicode: false });
    assert.ok(!/[\u2500-\u27ff]/.test(ascii) && !/[^\x20-\x7e\n]/.test(ascii));
    assert.ok(ascii.includes('[ptr:deadbeef - 2.0KB - 5 ln - sha256:ok]') && ascii.includes('claude --> qwen'));
    const tiny = renderFrame(baseState({ drawerMode: 'open', popup: ['@qwen-30b'] }), { columns: 24, rows: 5, color: false, unicode: true }).split('\n');
    assert.ok(tiny.length <= 5 && tiny.every((l) => displayWidth(l) <= 24));
  } finally {
    Date.now = realNow;
  }
});

test('chrome_renders_raw_fleet_probe_worker_id_surface_and_sender_recipient_bus_events', () => {
  const probeWorkers = [
    { worker_id: 'qwen:30b', surface: 'qwen', status: 'idle' },
    { worker_id: 'agy:interactive-1', surface: 'agy-interactive', status: 'streaming' },
    { worker_id: 'codex-app:abcd1234', surface: 'codex-app', status: 'tool_use' },
    { worker_id: 'claude:haiku-aa11bb', surface: 'claude', status: 'tool_use' },
  ];
  const rawBus = [{ source: 'ui-inbox', sender: 'agy', recipient: 'orchestrator', body: 'MERGE-OK #512', correlation_id: 'evt:1234' }];
  const out = strip(renderFrame(baseState({ workers: probeWorkers, transcript: [], busThreads: rawBus, drawerMode: 'open', popup: { trigger: '@', prefix: 'agy' } }), { columns: 100, rows: 28, unicode: true }));
  assert.ok(out.includes('qwen:1') && out.includes('codex-app:1') && out.includes('agy:1'), out);
  assert.ok(out.includes('@agy:interactive-1') && !out.includes('@undefined'), out);
  assert.ok(out.includes('agy ──► orchestrator') && !out.includes('agent ──► worker'), out);

  // Many Agy + Claude workers still keep all 4 family groups visible in Split Studio without clipping [Claude]
  const bigPool = [
    { worker_id: 'qwen:30b', surface: 'qwen', status: 'idle' },
    ...Array.from({ length: 14 }, (_, i) => ({ worker_id: `agy:brain-${i}`, surface: 'agy-subagent', status: i < 3 ? 'streaming' : 'idle' })),
    ...Array.from({ length: 12 }, (_, i) => ({ worker_id: `claude:haiku-${i}`, surface: 'claude', status: i < 4 ? 'tool_use' : 'idle' })),
  ];
  const splitBig = strip(renderClaudeAgyFrame(baseState({ workers: bigPool, drawerMode: 'open', transcript: [] }), { columns: 120, rows: 28, unicode: true }));
  for (const hdr of ['[Qwen]', '[Codex]', '[Agy]', '[Claude]']) assert.ok(splitBig.includes(hdr), `missing ${hdr} in:\n${splitBig}`);
  assert.ok(splitBig.includes('agy:14') && splitBig.includes('haiku:12'), splitBig);
});
