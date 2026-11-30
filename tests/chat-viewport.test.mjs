import { test } from 'node:test';
import { strict as assert } from 'node:assert';
import { displayWidth } from '../chat/render.mjs';
import { CLEAR_TO_END, ERASE_LINE_TAIL, SYNC_OFF, SYNC_ON, physicalRows, renderPatch, resolveSyncOutput } from '../chat/viewport.mjs';

const SEG = new Intl.Segmenter(undefined, { granularity: 'grapheme' });
const CSI = /\x1b\[([0-9;?]*)([A-Za-z])/y;

class VirtualGrid {
  constructor(columns = 80) { this.reset(columns); }
  reset(columns) {
    this.columns = columns;
    this.grid = [Array(columns).fill(' ')];
    this.soft = [false];
    this.row = this.col = 0;
    this.inSync = false;
  }
  ensure(r) { while (this.grid.length <= r) { this.grid.push(Array(this.columns).fill(' ')); this.soft.push(false); } }
  apply(seq) {
    for (let i = 0; i < seq.length; ) {
      if (seq[i] === '\x1b') {
        CSI.lastIndex = i;
        const m = CSI.exec(seq);
        assert.ok(m, `bad CSI at ${i}`);
        i = CSI.lastIndex;
        const [, p, cmd] = m;
        if (p === '?2026' && (cmd === 'h' || cmd === 'l')) {
          assert.notEqual(this.inSync, cmd === 'h', `unbalanced sync ${cmd}`);
          this.inSync = cmd === 'h';
        } else if (cmd === 'm') { /* SGR */ }
        else if (cmd === 'A' || cmd === 'B') {
          assert.notEqual(p, '0', `CSI 0 ${cmd} forbidden`);
          this.row = cmd === 'A' ? Math.max(0, this.row - Number(p || 1)) : this.row + Number(p || 1);
          this.ensure(this.row);
        } else if (cmd === 'K' || (cmd === 'J' && (p === '' || p === '0'))) {
          this.grid[this.row].fill(' ', this.col);
          this.soft[this.row] = false;
          if (cmd === 'J') this.grid.length = this.soft.length = this.row + 1;
        } else assert.fail(`disallowed CSI ESC[${p}${cmd}`);
      } else if (seq[i] === '\r') { this.col = 0; i += 1; }
      else if (seq[i] === '\n') { this.soft[this.row] = false; this.ensure(++this.row); this.col = 0; i += 1; }
      else {
        const cut = seq.slice(i).search(/[\x1b\r\n]/);
        const chunk = cut === -1 ? seq.slice(i) : seq.slice(i, i + cut);
        for (const { segment } of SEG.segment(chunk)) {
          const w = displayWidth(segment);
          if (!w) continue;
          if (this.col + w > this.columns) { this.soft[this.row] = true; this.ensure(++this.row); this.col = 0; }
          this.grid[this.row][this.col] = segment;
          if (w === 2) this.grid[this.row][this.col + 1] = '';
          this.col += w;
        }
        i += chunk.length;
      }
    }
    assert.equal(this.inSync, false, 'SYNC_ON left open');
  }
  resize(newCols) {
    const logical = [''];
    for (let r = 0; r < this.grid.length; r++) {
      logical[logical.length - 1] += this.grid[r].join('').replace(/ +$/, '');
      if (!this.soft[r] && r < this.grid.length - 1) logical.push('');
    }
    this.reset(newCols);
    this.apply(logical.join('\n'));
  }
  lines() { return this.grid.map((r) => r.join('').replace(/ +$/, '')); }
}

test('resolveSyncOutput gates on color, TERM=dumb, AESOP_SYNC_OUTPUT, and terminal env', () => {
  assert.equal(resolveSyncOutput({ env: { WT_SESSION: '1', AESOP_SYNC_OUTPUT: '1' }, color: false }), false);
  assert.equal(resolveSyncOutput({ env: { TERM: 'dumb', AESOP_SYNC_OUTPUT: '1' }, color: true }), false);
  assert.equal(resolveSyncOutput({ env: { WT_SESSION: '1', AESOP_SYNC_OUTPUT: '0' }, color: true }), false);
  assert.equal(resolveSyncOutput({ env: {}, color: true }), false);
  for (const env of [{ AESOP_SYNC_OUTPUT: '1' }, { WT_SESSION: 'x' }, { TERM_PROGRAM: 'vscode' }, { TERM: 'xterm-256color' }]) {
    assert.equal(resolveSyncOutput({ env, color: true }), true);
  }
});

test('renderPatch virtual grid across Path A/B/C, resize reflow, and NO_COLOR R9 prefix', () => {
  assert.equal(ERASE_LINE_TAIL, '\x1b[K');
  assert.equal(CLEAR_TO_END, '\x1b[J');
  const g = new VirtualGrid(30);
  let cur = renderPatch(null, '\x1b[1mbanner\x1b[0m\naesop > streaming long |\n---\nstatus 0.1s\n> hi_', { syncOutput: true, columns: 30 });
  assert.ok(cur.patch.startsWith(SYNC_ON) && cur.patch.endsWith(SYNC_OFF));
  g.apply(cur.patch);
  assert.deepEqual(g.lines(), cur.plainLines);
  assert.equal(renderPatch(cur.lines, cur.lines.join('\n'), { syncOutput: true, columns: 30 }).patch, '');

  for (const next of ['\x1b[1mbanner\x1b[0m\naesop > ok\n---\nstatus 0.1s\n> hi_', '\x1b[1mbanner\x1b[0m\naesop > done\n---\nstatus 0.2s\n> _']) {
    cur = renderPatch(cur.lines, next, { syncOutput: true, columns: 30 });
    assert.ok(!cur.patch.includes('\x1b[J') && !cur.patch.includes('\x1b[2J') && !cur.patch.includes('\x1b[H'));
    g.apply(cur.patch);
    assert.deepEqual(g.lines(), cur.plainLines);
  }

  cur = renderPatch(cur.lines, [...cur.lines.slice(0, 2), '  hint line', ...cur.lines.slice(2)].join('\n'), { syncOutput: true, columns: 30 });
  assert.ok(!cur.patch.includes('\x1b[J'));
  g.apply(cur.patch);
  assert.deepEqual(g.lines(), cur.plainLines);
  cur = renderPatch(cur.lines, 'banner\n---\nstatus 0.3s\n> _', { syncOutput: true, columns: 30 });
  assert.ok(cur.patch.includes('\x1b[J'));
  g.apply(cur.patch);
  assert.deepEqual(g.lines(), cur.plainLines);
  cur = renderPatch(cur.lines, 'banner\n---\nstatus 0.3s\n> go_', { syncOutput: true, columns: 30 });
  g.apply(cur.patch);
  assert.deepEqual(g.lines(), cur.plainLines);

  const wide = new VirtualGrid(80);
  const w = renderPatch([], `banner\n${'x'.repeat(70)}\n> _`, { syncOutput: false, columns: 80 });
  assert.equal(w.patch, `banner\n${'x'.repeat(70)}\n> _`);
  wide.apply(w.patch);
  wide.resize(30);
  assert.equal(physicalRows(w.plainLines, 30), 5);
  const next30 = `banner\n${'x'.repeat(30)}\n${'x'.repeat(30)}\n${'x'.repeat(10)}\n> _`;
  const r9 = renderPatch(w.lines, next30, { columns: 30, syncOutput: false, resized: true });
  const m = /^\r(?:\x1b\[(\d+)A)?\x1b\[J/.exec(r9.patch);
  assert.ok(m && !r9.patch.includes(SYNC_ON) && Number(m[1]) === 4);
  wide.apply(r9.patch);
  assert.deepEqual(wide.lines(), r9.plainLines);
  const syncResize = renderPatch(w.lines, next30, { columns: 30, syncOutput: true, resized: true });
  assert.ok(syncResize.patch.startsWith(`${SYNC_ON}\r\x1b[4A\x1b[J`) && syncResize.patch.endsWith(SYNC_OFF));
});
