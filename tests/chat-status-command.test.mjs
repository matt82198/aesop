import assert from 'node:assert/strict';
import { mkdir, mkdtemp, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import test from 'node:test';
import { Session } from '../chat/session.mjs';

const header = '| Item | Status | Source | Age | Next step |';
const separator = '| --- | --- | --- | --- | --- |';
const done = Array.from({ length: 41 }, (_, i) => `| Task ${i + 1} | DONE | report | 1d | |`);
done[0] = String.raw`| Task 1 \| build | DONE | report | 1d | |`;
const active = [
  '| Review | BLOCKED | report | 2h | Retry |',
  String.raw`| Build \| release | PARTIAL | report | 1h | Test |`,
];
const board = [header, separator, ...done, ...active].join('\r\n') + '\r\n';

async function fixture(t) {
  const dir = await mkdtemp(join(tmpdir(), 'aesop-status-'));
  t.after(() => rm(dir, { recursive: true, force: true }));
  return join(dir, 'board.md');
}

test('/status displays active rows first and counts omitted data rows in the frame', async (t) => {
  const path = await fixture(t);
  await writeFile(path, board);
  let frame;
  const session = new Session({
    env: { AESOP_STATUS_FILE: path }, columns: 240, rows: 60, onFrame: (value) => { frame = value; },
  });
  await session.submit('/status');
  const expected = [header, separator, ...active, ...done.slice(0, 38), `3 rows omitted. ${path}`];
  assert.deepEqual(session.state.transcript, [{ role: 'system', text: expected.join('\n') }]);
  const lines = frame.split('\n');
  const start = lines.findIndex((line) => line.endsWith(header));
  assert.ok(start >= 0);
  assert.deepEqual(lines.slice(start, start + expected.length).map((line) => line.slice(4)), expected);
});

test('/status all reads the environment override and displays every row', async (t) => {
  const path = await fixture(t);
  await writeFile(path, board);
  const previous = process.env.AESOP_STATUS_FILE;
  t.after(() => {
    if (previous === undefined) delete process.env.AESOP_STATUS_FILE;
    else process.env.AESOP_STATUS_FILE = previous;
  });
  const session = new Session();
  process.env.AESOP_STATUS_FILE = path;
  await session.submit('/status all');
  const [entry] = session.state.transcript;
  assert.deepEqual(entry.text.split('\n').filter((line) => line.startsWith('|')), [header, separator, ...active, ...done]);
});

test('/status defaults to conductor3/state/STATUS.md under the runtime home', async (t) => {
  const home = dirname(await fixture(t));
  const path = join(home, 'conductor3', 'state', 'STATUS.md');
  await mkdir(dirname(path), { recursive: true });
  await writeFile(path, [header, separator, active[0]].join('\n'));
  const session = new Session({ env: { HOME: home, USERPROFILE: home } });
  await session.submit('/status');
  const [entry] = session.state.transcript;
  assert.ok(entry.text.includes(active[0]));
  assert.ok(entry.text.endsWith(`0 rows omitted. ${path}`));
});

for (const problem of ['missing', 'empty', 'header only', 'unreadable']) {
  test(`/status shows one line with the path when the board is ${problem}`, async (t) => {
    const path = await fixture(t);
    if (problem === 'empty') await writeFile(path, '  \r\n');
    if (problem === 'header only') await writeFile(path, [header, separator].join('\n'));
    if (problem === 'unreadable') await mkdir(path);
    let frame;
    const session = new Session({
      env: { AESOP_STATUS_FILE: path }, columns: 240, onFrame: (value) => { frame = value; },
    });
    await session.submit('/status');
    assert.equal(session.state.transcript.length, 1);
    const [entry] = session.state.transcript;
    assert.equal(entry.role, 'system');
    assert.match(entry.text, problem === 'header only' ? /empty/i : new RegExp(problem, 'i'));
    assert.ok(entry.text.includes(path));
    assert.ok(frame.split('\n').some((line) => line.includes(entry.text)));
  });
}

test('/help documents the status board command', async () => {
  const session = new Session();
  await session.submit('/help');
  assert.ok(session.state.transcript.some((entry) => entry.text.includes('/status')));
});
