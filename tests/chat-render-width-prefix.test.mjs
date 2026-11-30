import { test } from 'node:test';
import { strict as assert } from 'node:assert';
import { block, displayWidth, padEndDisplayWidth, renderFrame, sliceByDisplayWidth } from '../chat/render.mjs';

const strip = (s) => s.replace(/\x1b\[[0-9;?]*[A-Za-z]/g, '');

test('sliceByDisplayWidth clips plain, CJK, ZWJ emoji, and ANSI text without overflowing maxCols', () => {
  assert.equal(sliceByDisplayWidth('日本語', 0), '');
  assert.equal(sliceByDisplayWidth('日本語', 5), '日本');
  assert.equal(sliceByDisplayWidth('👨‍💻👨‍💻', 3), '👨‍💻');
  assert.equal(sliceByDisplayWidth('⚠️⚠️', 3), '⚠️');
  assert.equal(sliceByDisplayWidth('hello\nworld', 5), 'hello');
  const ansiClipped = sliceByDisplayWidth('\x1b[32m日本語ABC\x1b[0m', 5);
  assert.equal(strip(ansiClipped), '日本');
  assert.ok(ansiClipped.startsWith('\x1b[32m') && ansiClipped.endsWith('\x1b[0m'));
  assert.equal(sliceByDisplayWidth('\x1b[32m日本\x1b[0m', 4), '\x1b[32m日本\x1b[0m');
});

test('padEndDisplayWidth aligns ANSI-colored CJK cells to exact column width', () => {
  const padded = padEndDisplayWidth('\x1b[36m日本語\x1b[0m', 10);
  assert.ok(displayWidth(strip(padded)) === 10 && padded.endsWith('    '));
  const oddClipped = padEndDisplayWidth('\x1b[36m日本語\x1b[0m', 5);
  assert.ok(displayWidth(strip(oddClipped)) === 5 && strip(oddClipped) === '日本 ');
});

test('block measures wide CJK and ZWJ prefixes by displayWidth and keeps ASCII prefixes identical', () => {
  const cjk = block('日本語> ', '        ', 'テスト文字列です', 16, (s) => s);
  assert.ok(cjk.length >= 2 && cjk.every((l) => displayWidth(l) <= 16));
  assert.deepEqual(block('👨‍💻 > ', '     ', '1234567', 12, (s) => s), ['👨‍💻 > 1234567']);
  const narrow = block('👨‍💻 > ', '     ', 'ab', 4, (s) => s);
  for (const line of narrow) assert.ok(displayWidth(line) <= 4 && !/[\uD800-\uDFFF]/.test(line.replace(/👨‍💻/g, '')));
  assert.deepEqual(block('you > ', '      ', 'hello world', 12, (s) => s), ['you > hello', '      world']);
  const frame = renderFrame({ transcript: [{ role: 'user', text: 'hi' }, { role: 'assistant', text: 'yo' }], status: {} }, { columns: 40, rows: 10 });
  assert.ok(frame.includes('you > hi') && frame.includes('aesop > yo') && frame.endsWith('\n> _'));
});
