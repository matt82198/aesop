import { after } from 'node:test';
import { generateKeyPairSync } from 'node:crypto';
import { spawn } from 'node:child_process';
import { EventEmitter } from 'node:events';
import { existsSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

import { approvalLogPath } from '../../chat/agy_approvals.mjs';
import { runChat } from '../../chat/cli.mjs';

export const REPO_ROOT = join(dirname(fileURLToPath(import.meta.url)), '..', '..');
export const HOOK_SCRIPT = join(REPO_ROOT, 'chat', 'agy_approval_hook.mjs');
const ANSI_RE = /\x1b\[[0-9;?]*[A-Za-z]/g;
export const stripAnsi = (s) => s.replace(ANSI_RE, '');
export const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

export function freshDir(prefix = 'aesop-agy-appr-') {
  return mkdtempSync(join(tmpdir(), prefix));
}

export function safeRm(dir) {
  rmSync(dir, { recursive: true, force: true, maxRetries: 6, retryDelay: 50 });
}

// The TUI can read the signer. The hook only receives the pinned public key.
const keys = freshDir('aesop-agy-keys-');
after(() => safeRm(keys));
function fixturePair(name) {
  const { publicKey, privateKey } = generateKeyPairSync('ed25519');
  const path = join(keys, name);
  writeFileSync(path, privateKey.export({ format: 'pem', type: 'pkcs8' }), { mode: 0o600 });
  return {
    signer: { AESOP_AGY_APPROVAL_SIGNING_KEY_FILE: path },
    verifier: { AESOP_AGY_APPROVAL_PUBLIC_KEY: publicKey.export({ format: 'der', type: 'spki' }).toString('base64') },
  };
}
export const { signer, verifier } = fixturePair('tui.pem');
export const otherSigner = fixturePair('other.pem').signer;

export function makePayload({
  conversationId = 'sess-aaaa-1111',
  cwd = 'C:/work/project-a',
  toolName = 'run_command',
  args = { CommandLine: 'git status', BypassSandbox: true },
  stepIdx = 2,
  extra = {},
} = {}) {
  return {
    conversationId,
    rootConversationId: conversationId,
    cwd,
    workspacePaths: [cwd],
    hookEventName: 'PreToolUse',
    modelName: 'gemini-4-hydrogen-low',
    stepIdx,
    toolCall: { id: `call_${conversationId}_${stepIdx}`, name: toolName, args },
    ...extra,
  };
}

export function isolatedHookEnv(env) {
  const dir = env?.AESOP_AGY_APPROVAL_DIR;
  if (!dir) throw new Error('hook tests require a temporary approval directory');
  const inherited = Object.fromEntries(Object.entries(process.env).filter(([k]) =>
    !/^(?:AESOP_AGY_|AGY_HEADLESS$|ANTIGRAVITY_HEADLESS$)/i.test(k)));
  return { ...inherited, ...verifier, ...env, AESOP_AGY_APPROVAL_LOG: join(dir, 'audit.jsonl') };
}

export function spawnHook(payloadText, env, scriptPath = HOOK_SCRIPT) {
  const proc = spawn(process.execPath, [scriptPath], {
    env: isolatedHookEnv(env),
    stdio: ['pipe', 'pipe', 'pipe'],
    windowsHide: true,
  });
  const promise = new Promise((resolvePromise, rejectPromise) => {
    const out = [];
    const err = [];
    let timedOut = false;
    const timer = setTimeout(() => {
      timedOut = true;
      try { proc.kill(); } catch { /* ignore */ }
    }, 10000);
    proc.stdout.on('data', (c) => out.push(c));
    proc.stderr.on('data', (c) => err.push(c));
    proc.on('error', (e) => { clearTimeout(timer); rejectPromise(e); });
    proc.on('close', (code) => {
      clearTimeout(timer);
      if (timedOut) {
        rejectPromise(new Error('hook subprocess exceeded 10s test guard'));
        return;
      }
      const stdout = Buffer.concat(out).toString('utf8');
      const stderr = Buffer.concat(err).toString('utf8');
      let json = null;
      try { json = JSON.parse(stdout.trim()); } catch { /* caller inspects stdout */ }
      resolvePromise({ code, stdout, stderr, json });
    });
    proc.stdin.end(payloadText);
  });
  promise.proc = proc;
  promise.stop = async () => {
    try { proc.kill(); } catch { /* ignore */ }
    await promise.catch(() => {});
  };
  return promise;
}

export async function cleanupHooks(handles) {
  for (const h of handles) {
    if (h && typeof h.stop === 'function') await h.stop();
  }
}

export async function waitUntil(pred, timeoutMs = 4000) {
  const start = Date.now();
  while (!pred()) {
    if (Date.now() - start > timeoutMs) return false;
    await sleep(25);
  }
  return true;
}

export async function startTui({ dir, columns = 110, rows = 28, config } = {}) {
  const stdin = Object.assign(new EventEmitter(), { isTTY: true, setRawMode() {}, resume() {}, pause() {} });
  const writes = [];
  const stdout = Object.assign(new EventEmitter(), {
    isTTY: true,
    columns,
    rows,
    write(s) {
      writes.push(String(s));
      return true;
    },
  });
  const env = {
    ...signer,
    NO_COLOR: '1',
    ...(config && { AESOP_CHAT_BACKEND: 'harness', AESOP_CHAT_CONFIG: config, AESOP_STATE_ROOT: dir }),
    LANG: 'en_US.UTF-8',
    AESOP_AGY_APPROVAL_DIR: dir,
    AESOP_CHAT_HISTORY: join(dir, 'chat-history.json'),
    AESOP_ACTIVITY_FEED: join(dir, 'activity.jsonl'),
  };
  const done = runChat({
    argv: [],
    stdin,
    stdout,
    stderr: { write: () => true },
    env,
    source: async function* (line) { yield `echo:${line}`; },
  });
  const press = (str, key) => stdin.emit('keypress', str, key);
  const k = (name, extra = {}) => press(extra.sequence ?? '', { name, ctrl: false, meta: false, sequence: '', ...extra });
  await sleep(30);
  return {
    writes,
    latestFrame: () => stripAnsi(writes[writes.length - 1] ?? ''),
    allOutput: () => stripAnsi(writes.join('')),
    type: (s) => { for (const c of s) press(c, undefined); },
    enter: () => k('return', { sequence: '\r' }),
    submit: async (s) => {
      for (const c of s) press(c, undefined);
      k('return', { sequence: '\r' });
      await sleep(60);
    },
    quit: async () => {
      k('c', { ctrl: true, sequence: '\x03' });
      k('c', { ctrl: true, sequence: '\x03' });
      return Promise.race([done, sleep(3000).then(() => { throw new Error('TUI did not exit'); })]);
    },
  };
}

export function readAuditEntries(dir) {
  const file = approvalLogPath({ AESOP_AGY_APPROVAL_DIR: dir });
  if (!existsSync(file)) return [];
  return readFileSync(file, 'utf8').trim().split('\n').filter(Boolean).map((l) => JSON.parse(l));
}
