import { spawn } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { FrameDecoder } from '../stdio/frames.mjs';

const PROBE_SCRIPT = fileURLToPath(new URL('../driver/fleet_probe.py', import.meta.url));
const pyCmd = (env) => env.AESOP_PYTHON || (process.platform === 'win32' ? 'python' : 'python3');

export function createFleetClient({ env = process.env, spawn: spawnFn = spawn, setTimeout: setTimer = setTimeout, clearTimeout: clearTimer = clearTimeout, pollTimeoutMs = 10000 } = {}) {
  let child = null, nextId = 1;
  const pending = new Map();
  const failAll = (msg) => { for (const p of pending.values()) p.reject(new Error(msg)); pending.clear(); };
  const start = () => {
    if (child) return child;
    const dec = new FrameDecoder({ maxFrame: 8 * 1024 * 1024 });
    const proc = spawnFn(pyCmd(env), ['-I', PROBE_SCRIPT, '--serve'], { env, stdio: ['pipe', 'pipe', 'pipe'], windowsHide: true });
    child = proc;
    const gone = (why) => { if (child === proc) { child = null; failAll(why); } };
    proc.on('error', (e) => gone(`fleet_probe spawn error (${e.code ?? 'error'})`));
    proc.on('exit', (c) => gone(`fleet_probe exited (${c ?? '?'})`));
    proc.stdin.on('error', () => {}); proc.stderr.on('data', () => {});
    proc.stdout.on('data', (chunk) => {
      let items;
      try { items = dec.push(chunk); } catch (err) { gone(`fleet_probe frame error (${err?.message || 'malformed'})`); try { proc.kill(); } catch {} return; }
      for (const it of items) {
        if (it.kind !== 'frame' || it.channel !== 'control') continue;
        let m; try { m = JSON.parse(it.payload.toString('utf8')); } catch { continue; }
        if (!m || typeof m !== 'object') continue;
        if (m.type === 'done' && pending.has(m.id)) { pending.get(m.id).resolve({ workers: m.workers ?? [], bus: m.bus ?? [] }); pending.delete(m.id); }
      }
    });
    return proc;
  };
  return {
    poll: ({ nowMs } = {}) => new Promise((resolve, reject) => {
      const id = nextId++, proc = start();
      const timer = setTimer(() => {
        const stalled = pending.get(id);
        if (!stalled) return;
        pending.delete(id); stalled.reject(new Error(`fleet_probe poll timed out after ${pollTimeoutMs}ms`));
        if (child === proc) { child = null; failAll('fleet_probe restarted after a stalled poll'); }
        try { proc.kill(); } catch {}
      }, pollTimeoutMs);
      pending.set(id, { resolve: (v) => { clearTimer(timer); resolve(v); }, reject: (e) => { clearTimer(timer); reject(e); } });
      proc.stdin.write(`${JSON.stringify({ op: 'poll', id, now_ms: nowMs ?? null })}\n`);
    }),
    close() {
      const proc = child; child = null; failAll('fleet_client closed');
      if (!proc) return Promise.resolve();
      return new Promise((resolve) => {
        const t = setTimeout(() => { try { proc.kill(); } catch {} resolve(); }, 500); t.unref?.();
        proc.once('close', () => { clearTimeout(t); resolve(); });
        try { proc.stdin.end('{"op":"shutdown"}\n'); } catch { try { proc.kill(); } catch {} }
      });
    },
  };
}
