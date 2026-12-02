import { EventEmitter } from 'node:events';
import { PassThrough } from 'node:stream';
import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { createFleetClient } from '../chat/fleet_client.mjs';

test('fleet_client polls workers and bus over AESOP-PIPE/1 and closes cleanly', async () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'aesop-fleet-client-'));
  try {
    const [aesop, claude, cond] = ['a', 'cl', 'co'].map((d) => path.join(tmp, d));
    [path.join(aesop, 'state', 'agy-lanes'), path.join(claude, 'sessions'), path.join(cond, 'state')].forEach((p) => fs.mkdirSync(p, { recursive: true }));
    fs.writeFileSync(path.join(aesop, 'state', 'agy-lanes', 'pool-state.json'), '{"slots":[{"slot":1,"status":"staggered","launch_at_ms":4000}]}');
    fs.writeFileSync(path.join(claude, 'sessions', '57680.json'), '{"pid":57680,"session_id":"s1","busy":false}');
    fs.writeFileSync(path.join(cond, 'state', 'ui-inbox.md'), '- [2026-11-30T02:00:00Z] agy: hello from peer\n');
    const client = createFleetClient({ env: { ...process.env, AESOP_HOME: aesop, AESOP_CLAUDE_HOME: claude, AESOP_CODEX_HOME: path.join(tmp, 'cx'), AESOP_CONDUCTOR_HOME: cond, AESOP_OLLAMA_URL: 'http://127.0.0.1:1' } });
    try {
      const first = await client.poll({ nowMs: 1000 });
      const ids = new Map(first.workers.map((w) => [w.worker_id, w]));
      assert.equal(ids.get('claude:orch')?.status, 'idle');
      assert.equal(ids.get('agy-cli:slot-1')?.cooldown_remaining_ms, 3000);
      assert.equal(ids.get('qwen:offline')?.status, 'offline');
      assert.equal(first.bus[0]?.body, 'hello from peer');
      assert.deepEqual((await client.poll({ nowMs: 1500 })).bus, []);
    } finally { await client.close(); }
  } finally { fs.rmSync(tmp, { recursive: true, force: true }); }
});

test('fleet_client rejects poll cleanly without uncaught FramingError on oversized sidecar frame', async () => {
  const stdout = new PassThrough(), stdin = new PassThrough();
  const fakeProc = Object.assign(new EventEmitter(), { stdout, stdin, stderr: new PassThrough(), kill() { this.emit('exit', 1); this.emit('close', 1); } });
  const client = createFleetClient({ spawn: () => fakeProc }), pending = client.poll({ nowMs: 100 });
  assert.doesNotThrow(() => stdout.write('AESOP-PIPE/1\ncontrol 99999999\n'));
  await assert.rejects(pending, /frame|exited/i);
  await client.close();
});

const controlFrame = (payload) => `F control application/json ${Buffer.byteLength(payload)}\n${payload}\n`;

test('fleet_client ignores a null or non-object control payload instead of throwing', async () => {
  const stdout = new PassThrough(), stdin = new PassThrough();
  const fakeProc = Object.assign(new EventEmitter(), { stdout, stdin, stderr: new PassThrough(), kill() { this.emit('exit', 1); this.emit('close', 1); } });
  // A real probe exits when it receives the shutdown line on stdin; model that so close() can settle.
  stdin.on('finish', () => fakeProc.emit('close', 0));
  const client = createFleetClient({ spawn: () => fakeProc, setTimeout: () => 0, clearTimeout: () => {} }), pending = client.poll({ nowMs: 100 });
  assert.doesNotThrow(() => stdout.write(`AESOP-PIPE/1\n${controlFrame('null')}`));
  assert.doesNotThrow(() => stdout.write(controlFrame('7')));
  stdout.write(controlFrame('{"type":"done","id":1,"workers":[],"bus":[]}'));
  const outcome = await Promise.race([pending.then(() => 'resolved', (e) => `rejected: ${e.message}`), new Promise((r) => setImmediate(() => r('still pending')))]);
  assert.equal(outcome, 'resolved');
  await client.close();
});

test('fleet_client rejects a stalled poll after the injected timeout', async () => {
  const stdout = new PassThrough(), stdin = new PassThrough();
  const fakeProc = Object.assign(new EventEmitter(), { stdout, stdin, stderr: new PassThrough(), kill() { this.emit('exit', 1); this.emit('close', 1); } });
  const timers = [];
  const fakeSetTimeout = (fn, ms) => { const handle = { fn, ms, cleared: false }; timers.push(handle); return handle; };
  const fakeClearTimeout = (handle) => { if (handle) handle.cleared = true; };
  const client = createFleetClient({ spawn: () => fakeProc, setTimeout: fakeSetTimeout, clearTimeout: fakeClearTimeout, pollTimeoutMs: 2500 });
  const pending = client.poll({ nowMs: 100 });
  assert.equal(timers.length, 1, 'poll must arm exactly one timer');
  assert.equal(timers[0].ms, 2500);
  timers[0].fn();
  await assert.rejects(pending, /timed out/i);
  await client.close();
});

function stalledProbe() {
  const stdout = new PassThrough(), stdin = new PassThrough();
  const fakeProc = Object.assign(new EventEmitter(), { stdout, stdin, stderr: new PassThrough(), kill() { this.emit('exit', 1); this.emit('close', 1); } });
  stdin.on('finish', () => fakeProc.emit('close', 0));
  const timers = [];
  const setTimer = (fn, ms) => { const handle = { fn, ms, cleared: false }; timers.push(handle); return handle; };
  const clearTimer = (handle) => { if (handle) handle.cleared = true; };
  return { fakeProc, stdout, timers, setTimer, clearTimer };
}

test('fleet_client rejects sibling pending polls when one poll times out', async () => {
  const { fakeProc, timers, setTimer, clearTimer } = stalledProbe();
  const client = createFleetClient({ spawn: () => fakeProc, setTimeout: setTimer, clearTimeout: clearTimer, pollTimeoutMs: 2500 });
  const first = client.poll({ nowMs: 100 }).then(() => 'resolved', (e) => e.message);
  const sibling = client.poll({ nowMs: 200 }).then(() => 'resolved', (e) => e.message);
  assert.equal(timers.length, 2, 'each poll arms its own timer');
  timers[0].fn();
  assert.match(await first, /timed out/i);
  assert.notEqual(await sibling, 'resolved', 'a sibling poll must not hang after a stall');
  assert.match(await sibling, /restarted|timed out|exited|closed/i);
  await client.close();
});

test('fleet_client clears the poll timer when the poll resolves', async () => {
  const { fakeProc, stdout, timers, setTimer, clearTimer } = stalledProbe();
  const client = createFleetClient({ spawn: () => fakeProc, setTimeout: setTimer, clearTimeout: clearTimer, pollTimeoutMs: 2500 });
  const pending = client.poll({ nowMs: 100 });
  assert.equal(timers.length, 1);
  stdout.write(`AESOP-PIPE/1\n${controlFrame('{"type":"done","id":1,"workers":[],"bus":[]}')}`);
  await pending;
  assert.equal(timers[0].cleared, true, 'a resolved poll must clear its timer');
  await client.close();
});
