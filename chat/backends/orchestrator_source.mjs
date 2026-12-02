/**
 * Orchestrator backend for `aesop chat` (`AESOP_CHAT_BACKEND=orchestrator`, Specs F1 & F2).
 *
 * Appends non-slash turns to aesop's `ui-inbox.md` and `StateAPI` (`inbox/turn.submitted`) through
 * `tools/chat_bridge.py` (`execFile`, never shell, never a provider CLI), then tails per-turn reply
 * chunks with bounded exponential backoff. When no orchestrator responds within `timeoutMs`, emits
 * `"no orchestrator listening"` and ends cleanly.
 *
 * Node stdlib only; never imports `ui/`.
 *
 * @module chat/backends/orchestrator_source
 */

import { execFile } from 'node:child_process';
import { randomBytes } from 'node:crypto';
import { existsSync, readFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

const BRIDGE_SCRIPT = fileURLToPath(new URL('../../tools/chat_bridge.py', import.meta.url));

function pythonCommand(env = process.env) {
  if (env.AESOP_PYTHON) return env.AESOP_PYTHON;
  return process.platform === 'win32' ? 'python' : 'python3';
}

export function runChatBridge(args, { env = process.env } = {}) {
  return new Promise((resolve, reject) => {
    execFile(
      pythonCommand(env),
      ['-I', BRIDGE_SCRIPT, ...args],
      { env: { ...env, PYTHONIOENCODING: 'utf-8' }, encoding: 'utf8', windowsHide: true, timeout: 15000 },
      (err, stdout, stderr) => {
        const line = String(stdout || '').trim();
        if (line) {
          try {
            resolve(JSON.parse(line));
            return;
          } catch {
            // Fall through to error below.
          }
        }
        reject(err || new Error(String(stderr || 'chat_bridge failed').trim()));
      },
    );
  });
}

function sleepAbortable(ms, signal) {
  return new Promise((resolve) => {
    if (signal?.aborted) { resolve(); return; }
    const onAbort = () => { clearTimeout(t); resolve(); };
    // Ref'd on purpose: the caller awaits this promise. An unref'd timer lets the event loop drain
    // while nothing else is live (no child process), and the pending poll is then dropped silently.
    const t = setTimeout(() => { signal?.removeEventListener?.('abort', onAbort); resolve(); }, ms);
    signal?.addEventListener?.('abort', onAbort, { once: true });
  });
}

function readTurnJsonl(chatFile, turnId, yieldedCount) {
  if (!existsSync(chatFile)) return { newChunks: [], final: false, nextCount: yieldedCount };
  const lines = readFileSync(chatFile, 'utf8').split(/\r?\n/).filter(Boolean);
  const matching = [];
  let final = false;
  for (const raw of lines) {
    let rec;
    try { rec = JSON.parse(raw); } catch { continue; }
    if (rec.turn_id !== turnId) continue;
    if (typeof rec.chunk === 'string' && rec.chunk !== '') matching.push(rec.chunk);
    if (rec.final === true) final = true;
  }
  return {
    newChunks: matching.slice(yieldedCount),
    final,
    nextCount: matching.length,
  };
}

/**
 * Creates the orchestrator turn source `(line, opts?) => AsyncIterable<string>`.
 * @param {{
 *   stateRoot?: string,
 *   inboxPath?: string,
 *   timeoutMs?: number,
 *   pollIntervalMs?: number,
 *   sessionId?: string,
 *   env?: Record<string, string|undefined>,
 *   notify?: (text: string) => void,
 *   onIntent?: (info: object) => void,
 *   onSubmitted?: (info: {turnId: string, version: number}) => void,
 * }} [options]
 */
export function orchestratorSource(options = {}) {
  const env = options.env ?? process.env;
  const stateRoot = options.stateRoot || env.AESOP_STATE_ROOT || join(process.cwd(), 'state');
  const inboxPath = options.inboxPath || join(stateRoot, 'ui-inbox.md');
  const defaultTimeout = Number(env.AESOP_ORCHESTRATOR_TIMEOUT_MS) > 0 ? Number(env.AESOP_ORCHESTRATOR_TIMEOUT_MS) : 120000;
  const timeoutMs = typeof options.timeoutMs === 'number' && options.timeoutMs > 0 ? options.timeoutMs : defaultTimeout;
  const basePollMs = typeof options.pollIntervalMs === 'number' && options.pollIntervalMs > 0 ? options.pollIntervalMs : 80;
  const sessionId = options.sessionId || `s-${randomBytes(3).toString('hex')}`;
  const notify = typeof options.notify === 'function' ? options.notify : () => {};

  return async function* orchestratorTurn(line, opts = {}) {
    const signal = opts.signal;
    const turnId = `turn-${Date.now().toString(36)}-${randomBytes(3).toString('hex')}`;
    const appended = await runChatBridge(
      ['append', '--turn-id', turnId, '--text', String(line ?? ''), '--session', sessionId, '--state-root', stateRoot, '--inbox-path', inboxPath],
      { env },
    );
    if (appended.intent_id && typeof options.onIntent === 'function') {
      options.onIntent(appended);
    }
    if (typeof options.onSubmitted === 'function') {
      options.onSubmitted({ turnId, version: appended.version });
    }
    if (typeof appended.immediate_reply === 'string' && appended.immediate_reply !== '') {
      yield appended.immediate_reply;
      return;
    }

    const chatFile = join(stateRoot, 'chat', `${turnId}.jsonl`);
    let lastVersion = Number(appended.version || 0);
    let yieldedCount = 0;
    let delay = basePollMs;
    const deadline = Date.now() + timeoutMs;

    while (Date.now() < deadline) {
      if (signal?.aborted) {
        notify('cancelled: orchestrator turn aborted');
        return;
      }
      const direct = readTurnJsonl(chatFile, turnId, yieldedCount);
      for (const chunk of direct.newChunks) yield chunk;
      yieldedCount = direct.nextCount;
      if (direct.final) return;

      const tailed = await runChatBridge(['tail', '--turn-id', turnId, '--since', String(lastVersion), '--state-root', stateRoot], { env });
      lastVersion = Math.max(lastVersion, Number(tailed.last_version || 0));
      if (Array.isArray(tailed.chunks) && tailed.chunks.length > yieldedCount) {
        for (const chunk of tailed.chunks.slice(yieldedCount)) yield chunk;
        yieldedCount = tailed.chunks.length;
      }
      if (tailed.final) return;

      const remaining = deadline - Date.now();
      if (remaining <= 0) break;
      await sleepAbortable(Math.min(delay, remaining), signal);
      delay = Math.min(Math.trunc(delay * 1.5) || basePollMs, 500);
    }

    notify('no orchestrator listening');
  };
}
