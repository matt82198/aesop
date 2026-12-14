/**
 * PURPOSE: this artifact exists to let Matt approve agy permission requests from every agy session inside the aesop chat TUI; status: real
 *
 * Shared queue, payload normalization, and append-only audit log for cross-session agy PreToolUse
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

import { createHash, randomBytes } from 'node:crypto';
import {
  appendFileSync,
  existsSync,
  mkdirSync,
  readdirSync,
  readFileSync,
  renameSync,
  rmSync,
  writeFileSync,
} from 'node:fs';
import { homedir } from 'node:os';
import { dirname, isAbsolute, join, resolve } from 'node:path';
import { escapeApprovalText, renderApprovalLines } from './render.mjs';
export { renderApprovalLines };
export {
  DEFAULT_HOOK_MATCHER,
  agySettingsPath,
  classifyApprovalScope,
  isHeadlessAgyCommandLine,
  loadAgySettings,
  tokenizeCommandLine,
} from './agy_approval_scope.mjs';
export {
  recommendedHooksConfig,
  resolveApprovalRequest,
  watchPendingApprovals,
} from './agy_approval_resolver.mjs';

export const APPROVAL_SCHEMA_VERSION = 1;
export const DEFAULT_APPROVAL_TIMEOUT_MS = 270000;
export const DEFAULT_HOOK_TIMEOUT_SEC = 300;

const VALID_ID = /^[a-zA-Z0-9_-]{4,128}$/;
const ANSI_ESCAPE = /\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-Z\\-_]/g;

function homeOf(env = process.env) {
  return env.HOME || env.USERPROFILE || homedir();
}

export function isFullyAbsolute(p, platform = process.platform) {
  if (platform === 'win32') return /^(?:[A-Za-z]:[\\/]|\\\\[^\\/]+[\\/][^\\/]+)/.test(p);
  return isAbsolute(p);
}

export function isDriveRelative(p, platform = process.platform) {
  return platform === 'win32' && /^[A-Za-z]:(?![\\/])/.test(p);
}

/**
 * Shared machine-wide directory for agy approval requests and answers.
 * Relative AESOP_AGY_APPROVAL_DIR overrides resolve under ~/.aesop/state so different cwds share one queue.
 */
export function approvalDir(env = process.env, platform = process.platform) {
  const sharedBase = join(homeOf(env), '.aesop', 'state');
  const raw = env && typeof env.AESOP_AGY_APPROVAL_DIR === 'string' ? env.AESOP_AGY_APPROVAL_DIR.trim() : '';
  if (raw) {
    if (isDriveRelative(raw, platform)) {
      throw new Error('Drive-relative Windows path is not allowed for AESOP_AGY_APPROVAL_DIR: ' + raw);
    }
    return isFullyAbsolute(raw, platform) ? raw : resolve(sharedBase, raw);
  }
  return join(sharedBase, 'agy-approvals');
}

/**
 * Append-only JSONL audit log path.
 */
export function approvalLogPath(env = process.env, platform = process.platform) {
  const raw = env && typeof env.AESOP_AGY_APPROVAL_LOG === 'string' ? env.AESOP_AGY_APPROVAL_LOG.trim() : '';
  if (raw) {
    if (isDriveRelative(raw, platform)) {
      throw new Error('Drive-relative Windows path is not allowed for AESOP_AGY_APPROVAL_LOG: ' + raw);
    }
    return isFullyAbsolute(raw, platform) ? raw : resolve(approvalDir(env, platform), raw);
  }
  return join(approvalDir(env, platform), 'audit.jsonl');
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
  return `${Math.max(0, Math.trunc(nowMs)).toString(36)}-${Math.max(0, Math.trunc(pid)).toString(36)}-${randomBytes(16).toString('hex')}`;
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
 */
export function formatRequestSummary(toolName, args = {}) {
  const name = sanitizeApprovalText(toolName || 'unknown', 128) || 'unknown';
  const a = args && typeof args === 'object' && !Array.isArray(args) ? args : {};
  const lower = name.toLowerCase();
  if (lower === 'run_command' || lower === 'run_shell_command' || lower === 'shell' || lower === 'bash') {
    const cmd = a.CommandLine ?? a.command ?? a.cmd ?? '';
    const bypass = a.BypassSandbox === true ? ' [BypassSandbox]' : '';
    // Escape literal backslashes first so a typed "\n" differs from a line break.
    const cleanCmd = escapeApprovalText(String(cmd).replaceAll('\\', '\\\\'));
    return cleanCmd ? `${name}${bypass}: ${cleanCmd}` : `${name}${bypass}`;
  }
  const pathArg = a.Path ?? a.TargetFile ?? a.AbsolutePath ?? a.path ?? a.file_path ?? a.url ?? a.Url;
  if (typeof pathArg === 'string') {
    // Keep the entire target as one reversible JSON token. Spaces can disappear
    // at wrap boundaries, and the panel already refuses rows that do not fit.
    const target = JSON.stringify(pathArg).replace(/[^\x21-\x7e]/g,
      (ch) => '\\u' + ch.charCodeAt(0).toString(16).padStart(4, '0'));
    return `${name}: ${target}`;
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
    ? args.CommandLine
    : (typeof args.command === 'string'
      ? args.command
      : (typeof args.cmd === 'string' ? args.cmd : null));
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

/** Bind the answer to the entire normalized record as serialized in the queue. */
export function approvalRequestDigest(request) {
  return createHash('sha256').update(JSON.stringify(request)).digest('hex');
}

// Domain separate the complete decision, including the digest of the hook's
// fresh 128-bit request ID, original record and deadline. Keep wire key order.
export function approvalAnswerBytes(answer) {
  return Buffer.from(JSON.stringify(['aesop/agy-approval/v1', answer]));
}

export function atomicWriteJson(targetPath, data) {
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
