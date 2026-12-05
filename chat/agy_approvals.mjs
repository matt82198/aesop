/**
 * PURPOSE: this artifact exists to let Matt approve agy permission requests from every agy session inside the aesop chat TUI; status: real
 *
 * Shared queue, live watcher, resolver, and append-only audit log for cross-session agy PreToolUse
 * permission approvals in the aesop chat TUI.
 *
 * Layout under approvalDir (env AESOP_AGY_APPROVAL_DIR, else ~/.aesop/state/agy-approvals):
 *   pending/<id>.json   - enqueued atomically by chat/agy_approval_hook.mjs
 *   answers/<id>.json   - written atomically by the chat TUI on /approve or /deny
 *   audit.jsonl         - append-only JSONL log (override: AESOP_AGY_APPROVAL_LOG)
 *
 * Node stdlib only; never imports ui/.
 *
 * @module chat/agy_approvals
 */

import { randomBytes } from 'node:crypto';
import {
  appendFileSync,
  existsSync,
  mkdirSync,
  readdirSync,
  readFileSync,
  renameSync,
  rmSync,
  watch,
  writeFileSync,
} from 'node:fs';
import { homedir } from 'node:os';
import { dirname, join } from 'node:path';
import { renderApprovalLines } from './render.mjs';

export { renderApprovalLines };

export const APPROVAL_SCHEMA_VERSION = 1;
export const DEFAULT_APPROVAL_TIMEOUT_MS = 270000;
export const DEFAULT_HOOK_TIMEOUT_SEC = 300;
export const DEFAULT_HOOK_MATCHER = 'run_command|write_file|edit_file|write_to_file|replace_file_content|multi_replace_file_content';

const VALID_ID = /^[a-zA-Z0-9_-]{4,128}$/;
const VALID_DECISIONS = new Set(['allow', 'deny']);
const ANSI_ESCAPE = /\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-Z\\-_]/g;

function homeOf(env = process.env) {
  return env.HOME || env.USERPROFILE || homedir();
}

/**
 * Shared machine-wide directory for agy approval requests and answers.
 * Every agy session (interactive and headless, any cwd) uses the same per-user directory.
 * @param {Record<string, string|undefined>} [env]
 * @returns {string}
 */
export function approvalDir(env = process.env) {
  if (env && env.AESOP_AGY_APPROVAL_DIR) return env.AESOP_AGY_APPROVAL_DIR;
  return join(homeOf(env), '.aesop', 'state', 'agy-approvals');
}

/**
 * Append-only JSONL audit log path.
 * @param {Record<string, string|undefined>} [env]
 * @returns {string}
 */
export function approvalLogPath(env = process.env) {
  if (env && env.AESOP_AGY_APPROVAL_LOG) return env.AESOP_AGY_APPROVAL_LOG;
  return join(approvalDir(env), 'audit.jsonl');
}

export function pendingDirOf(dir) {
  return join(dir, 'pending');
}

export function answersDirOf(dir) {
  return join(dir, 'answers');
}

/** Strict allowlist for queue file IDs: prevents path traversal or separator injection. */
export function isValidApprovalId(id) {
  return typeof id === 'string' && VALID_ID.test(id);
}

/** Generates a collision-resistant approval request id. */
export function generateApprovalId(nowMs = Date.now(), pid = process.pid) {
  return `${Math.max(0, Math.trunc(nowMs)).toString(36)}-${Math.max(0, Math.trunc(pid)).toString(36)}-${randomBytes(4).toString('hex')}`;
}

/** Strips ANSI escapes and control characters for single-line safe display. */
export function sanitizeApprovalText(text, maxLen = 512) {
  const clean = String(text ?? '')
    .replace(ANSI_ESCAPE, '')
    .replace(/[\r\n\t\v\f\u0085\u2028\u2029]/g, ' ')
    .replace(/[\x00-\x1f\x7f-\x9f]/g, '')
    .trim();
  return clean.length <= maxLen ? clean : `${clean.slice(0, Math.max(0, maxLen - 3))}...`;
}

/**
 * Produces a concise human-readable description naming the exact command or tool being asked for.
 * @param {string} toolName
 * @param {Record<string, unknown>} [args]
 * @returns {string}
 */
export function formatRequestSummary(toolName, args = {}) {
  const name = sanitizeApprovalText(toolName || 'unknown', 128) || 'unknown';
  const a = args && typeof args === 'object' && !Array.isArray(args) ? args : {};
  const lower = name.toLowerCase();
  if (lower === 'run_command' || lower === 'run_shell_command' || lower === 'shell' || lower === 'bash') {
    const cmd = a.CommandLine ?? a.command ?? a.cmd ?? '';
    const bypass = a.BypassSandbox === true ? ' [BypassSandbox]' : '';
    const cleanCmd = sanitizeApprovalText(cmd, 420);
    return cleanCmd ? `${name}${bypass}: ${cleanCmd}` : `${name}${bypass}`;
  }
  const pathArg = a.Path ?? a.TargetFile ?? a.AbsolutePath ?? a.path ?? a.file_path ?? a.url ?? a.Url;
  if (typeof pathArg === 'string' && pathArg.trim() !== '') {
    return `${name}: ${sanitizeApprovalText(pathArg, 420)}`;
  }
  const keys = Object.keys(a);
  if (keys.length === 0) return name;
  let compact = '';
  try {
    compact = sanitizeApprovalText(JSON.stringify(a), 360);
  } catch {
    compact = sanitizeApprovalText(keys.join(', '), 200);
  }
  return compact ? `${name}: ${compact}` : name;
}

/**
 * Normalizes an agy PreToolUse stdin payload into the canonical pending-request record.
 * @param {object} payload
 * @param {{id?: string, nowMs?: number, timeoutMs?: number, pid?: number}} [opts]
 */
export function normalizeHookPayload(payload, {
  id,
  nowMs = Date.now(),
  timeoutMs = DEFAULT_APPROVAL_TIMEOUT_MS,
  pid = process.pid,
} = {}) {
  if (!payload || typeof payload !== 'object' || Array.isArray(payload)) {
    throw new Error('PreToolUse payload must be a JSON object');
  }
  const tc = payload.toolCall;
  if (!tc || typeof tc !== 'object' || typeof tc.name !== 'string' || tc.name.trim() === '') {
    throw new Error('PreToolUse payload missing toolCall.name');
  }
  const reqId = id ?? generateApprovalId(nowMs, pid);
  if (!isValidApprovalId(reqId)) throw new Error('invalid approval request id');
  const args = tc.args && typeof tc.args === 'object' && !Array.isArray(tc.args) ? tc.args : {};
  const workspacePaths = Array.isArray(payload.workspacePaths)
    ? payload.workspacePaths.filter((p) => typeof p === 'string' && p.trim() !== '').map((p) => sanitizeApprovalText(p, 512))
    : [];
  const rawCwd = typeof payload.cwd === 'string' && payload.cwd.trim() !== ''
    ? payload.cwd
    : (workspacePaths[0] || '');
  const cwd = sanitizeApprovalText(rawCwd || 'unknown', 512);
  const session = sanitizeApprovalText(
    payload.conversationId || payload.rootConversationId || `pid-${pid}`,
    128,
  );
  const rootSession = sanitizeApprovalText(payload.rootConversationId || session, 128);
  const tool = sanitizeApprovalText(tc.name, 128);
  const command = typeof args.CommandLine === 'string'
    ? sanitizeApprovalText(args.CommandLine, 512)
    : (typeof args.command === 'string' ? sanitizeApprovalText(args.command, 512) : null);
  const createdAtMs = Math.trunc(nowMs);
  const expiresAtMs = createdAtMs + Math.max(1, Math.trunc(timeoutMs));
  return {
    version: APPROVAL_SCHEMA_VERSION,
    id: reqId,
    ts: new Date(createdAtMs).toISOString(),
    createdAtMs,
    expiresAtMs,
    session,
    rootSession,
    pid: Number.isInteger(pid) ? pid : process.pid,
    cwd,
    workspacePaths,
    model: sanitizeApprovalText(payload.modelName || '', 128),
    stepIdx: Number.isInteger(payload.stepIdx) ? payload.stepIdx : null,
    tool,
    toolCallId: sanitizeApprovalText(tc.id || '', 128),
    command,
    bypassSandbox: args.BypassSandbox === true,
    request: formatRequestSummary(tool, args),
  };
}

function atomicWriteJson(targetPath, data) {
  mkdirSync(dirname(targetPath), { recursive: true });
  const tmp = `${targetPath}.${process.pid}.${randomBytes(3).toString('hex')}.tmp`;
  try {
    writeFileSync(tmp, `${JSON.stringify(data)}\n`, 'utf8');
    let lastErr = null;
    for (let attempt = 0; attempt < 4; attempt += 1) {
      try {
        renameSync(tmp, targetPath);
        lastErr = null;
        break;
      } catch (err) {
        lastErr = err;
        if (!err || (err.code !== 'EPERM' && err.code !== 'EBUSY' && err.code !== 'EACCES')) break;
      }
    }
    if (lastErr) throw lastErr;
  } catch (err) {
    try { rmSync(tmp, { force: true }); } catch { /* best effort */ }
    throw err;
  }
}

/** Atomically writes a pending request file into `<dir>/pending/<id>.json`. */
export function enqueueApprovalRequest(request, { env = process.env, dir } = {}) {
  if (!request || !isValidApprovalId(request.id)) throw new Error('invalid approval request id');
  const root = dir || approvalDir(env);
  const file = join(pendingDirOf(root), `${request.id}.json`);
  atomicWriteJson(file, request);
  return file;
}

/** Best-effort removal of a pending request file. */
export function removePendingRequest(id, { env = process.env, dir } = {}) {
  if (!isValidApprovalId(id)) return;
  const root = dir || approvalDir(env);
  try { rmSync(join(pendingDirOf(root), `${id}.json`), { force: true }); } catch { /* ignore */ }
}

/**
 * Reads all currently pending agy approval requests, oldest first.
 * Skips temp files, malformed JSON, invalid IDs, expired entries, and already-answered requests.
 * @param {{env?: Record<string, string|undefined>, dir?: string, nowMs?: number}} [opts]
 */
export function listPendingApprovals({ env = process.env, dir, nowMs = Date.now() } = {}) {
  const root = dir || approvalDir(env);
  const pDir = pendingDirOf(root);
  const aDir = answersDirOf(root);
  let names;
  try {
    names = readdirSync(pDir);
  } catch {
    return [];
  }
  const out = [];
  for (const name of names) {
    if (!name.endsWith('.json')) continue;
    const id = name.slice(0, -'.json'.length);
    if (!isValidApprovalId(id)) continue;
    if (existsSync(join(aDir, name))) continue;
    let parsed;
    try {
      parsed = JSON.parse(readFileSync(join(pDir, name), 'utf8'));
    } catch {
      continue;
    }
    if (!parsed || typeof parsed !== 'object' || parsed.id !== id) continue;
    if (typeof parsed.tool !== 'string' || typeof parsed.request !== 'string') continue;
    if (typeof parsed.expiresAtMs === 'number' && parsed.expiresAtMs <= nowMs) continue;
    out.push(parsed);
  }
  out.sort((a, b) => {
    const dt = (a.createdAtMs ?? 0) - (b.createdAtMs ?? 0);
    return dt !== 0 ? dt : String(a.id).localeCompare(String(b.id));
  });
  return out;
}

/**
 * Appends one decision line to the on-disk audit log (`audit.jsonl`).
 * @param {{ts?: string, id?: string, session?: string, cwd?: string, tool?: string, request?: string, answer: string, reason?: string, source?: string}} record
 * @param {{env?: Record<string, string|undefined>, dir?: string, logFile?: string}} [opts]
 */
export function appendAuditEntry(record, { env = process.env, dir, logFile } = {}) {
  const file = logFile || (dir ? join(dir, 'audit.jsonl') : approvalLogPath(env));
  const entry = {
    ts: record.ts || new Date().toISOString(),
    id: record.id || '',
    session: record.session || 'unknown',
    cwd: record.cwd || 'unknown',
    tool: record.tool || 'unknown',
    request: record.request || '',
    answer: record.answer === 'allow' ? 'allow' : 'deny',
    reason: sanitizeApprovalText(record.reason || '', 512),
    source: record.source || 'tui',
  };
  mkdirSync(dirname(file), { recursive: true });
  appendFileSync(file, `${JSON.stringify(entry)}\n`, 'utf8');
  return file;
}

/**
 * Resolves a pending request by 1-based row number, exact id, or unique id prefix.
 * When `idOrIndex` is empty: resolves the lone pending request if exactly 1 exists,
 * otherwise returns an error (never guesses when multiple sessions are waiting).
 * Writes `answers/<id>.json` atomically, removes `pending/<id>.json`, and appends to `audit.jsonl`.
 */
export function resolveApprovalRequest({
  idOrIndex = '',
  decision,
  reason = '',
  env = process.env,
  dir,
  logFile,
  now = Date.now,
} = {}) {
  if (!VALID_DECISIONS.has(decision)) {
    return { ok: false, error: `approvals: invalid decision "${decision}" (expected allow or deny)` };
  }
  const root = dir || approvalDir(env);
  const nowMs = now();
  const pending = listPendingApprovals({ env, dir: root, nowMs });
  if (pending.length === 0) {
    return { ok: false, error: 'approvals: no pending agy requests' };
  }
  const key = String(idOrIndex ?? '').trim();
  let target = null;
  let rowIndex = -1;
  if (key === '') {
    if (pending.length === 1) {
      target = pending[0];
      rowIndex = 1;
    } else {
      const verb = decision === 'allow' ? '/approve' : '/deny';
      return {
        ok: false,
        error: `approvals: multiple pending requests (${pending.length}); specify ${verb} <#|id>`,
      };
    }
  } else if (/^\d+$/.test(key)) {
    const idx = Number(key);
    if (idx >= 1 && idx <= pending.length) {
      target = pending[idx - 1];
      rowIndex = idx;
    } else {
      return { ok: false, error: `approvals: row #${idx} out of range (1..${pending.length})` };
    }
  } else {
    const exactIdx = pending.findIndex((r) => r.id === key);
    if (exactIdx >= 0) {
      target = pending[exactIdx];
      rowIndex = exactIdx + 1;
    } else {
      const prefixMatches = pending
        .map((r, i) => ({ r, i }))
        .filter(({ r }) => r.id.startsWith(key) || r.session.startsWith(key));
      if (prefixMatches.length === 1) {
        target = prefixMatches[0].r;
        rowIndex = prefixMatches[0].i + 1;
      } else if (prefixMatches.length > 1) {
        return { ok: false, error: `approvals: "${key}" matches ${prefixMatches.length} pending requests; be more specific` };
      } else {
        return { ok: false, error: `approvals: no pending request matching "${key}"` };
      }
    }
  }

  const finalReason = sanitizeApprovalText(
    reason || (decision === 'allow' ? 'approved by user in aesop chat TUI' : 'denied by user in aesop chat TUI'),
    512,
  );
  const ts = new Date(nowMs).toISOString();
  const answerPath = join(answersDirOf(root), `${target.id}.json`);
  atomicWriteJson(answerPath, {
    version: APPROVAL_SCHEMA_VERSION,
    id: target.id,
    decision,
    reason: finalReason,
    ts,
    answeredAtMs: nowMs,
  });
  removePendingRequest(target.id, { env, dir: root });
  let loggedPath = null;
  let logError = null;
  try {
    loggedPath = appendAuditEntry({
      ts,
      id: target.id,
      session: target.session,
      cwd: target.cwd,
      tool: target.tool,
      request: target.request,
      answer: decision,
      reason: finalReason,
      source: 'tui',
    }, { env, dir: root, logFile });
  } catch (err) {
    logError = err && err.message ? err.message : String(err);
  }
  return {
    ok: true,
    rowIndex,
    entry: target,
    decision,
    reason: finalReason,
    answerPath,
    logPath: loggedPath,
    logError,
  };
}

function fingerprint(list) {
  return list.map((r) => `${r.id}:${r.createdAtMs ?? 0}:${r.expiresAtMs ?? 0}`).join('|');
}

/**
 * Watches the shared pending approval queue for live updates without restarting the TUI.
 * Uses fs.watch on pending/ once it exists plus a lightweight unref'd interval fallback.
 * Never creates directories eagerly when unused, and never keeps the event loop alive on exit.
 */
export function watchPendingApprovals({
  env = process.env,
  dir,
  onChange,
  initial,
  intervalMs = 250,
} = {}) {
  const root = dir || approvalDir(env);
  const pDir = pendingDirOf(root);
  let stopped = false;
  let watcher = null;
  let lastSig = Array.isArray(initial) ? fingerprint(initial) : fingerprint(listPendingApprovals({ env, dir: root }));

  const attachWatcher = () => {
    if (stopped || watcher || !existsSync(pDir)) return;
    try {
      watcher = watch(pDir, { persistent: false }, () => poll());
      watcher.on('error', () => {
        try { watcher?.close(); } catch { /* ignore */ }
        watcher = null;
      });
    } catch {
      watcher = null;
    }
  };

  const poll = () => {
    if (stopped) return;
    attachWatcher();
    const list = listPendingApprovals({ env, dir: root });
    const sig = fingerprint(list);
    if (sig !== lastSig) {
      lastSig = sig;
      try { onChange?.(list); } catch { /* a bad handler never kills the watcher */ }
    }
  };

  attachWatcher();
  const timer = setInterval(poll, Math.max(20, intervalMs));
  timer.unref?.();

  return {
    poll,
    stop() {
      stopped = true;
      clearInterval(timer);
      try { watcher?.close(); } catch { /* ignore */ }
      watcher = null;
    },
  };
}

/**
 * Builds the ~/.gemini/config/hooks.json object for one-time global agy setup.
 * @param {{hookScriptPath: string, matcher?: string, timeoutSec?: number}} opts
 */
export function recommendedHooksConfig({
  hookScriptPath,
  matcher = DEFAULT_HOOK_MATCHER,
  timeoutSec = DEFAULT_HOOK_TIMEOUT_SEC,
}) {
  const posixPath = String(hookScriptPath).replace(/\\/g, '/');
  return {
    'aesop-tui-approvals': {
      PreToolUse: [
        {
          matcher,
          hooks: [
            {
              type: 'command',
              command: `node "${posixPath}"`,
              timeout: timeoutSec,
            },
          ],
        },
      ],
    },
  };
}
