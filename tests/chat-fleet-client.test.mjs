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
