/**
 * Resolver, live watcher, and hooks.json builder for cross-session agy PreToolUse approvals.
 * Node stdlib only; never imports ui/.
 *
 * @module chat/agy_approval_resolver
 */

import { createPrivateKey, sign } from 'node:crypto';
import { existsSync, mkdirSync, readFileSync, realpathSync, rmdirSync, watch } from 'node:fs';
import { isAbsolute, join, relative, sep } from 'node:path';
import {
  APPROVAL_SCHEMA_VERSION,
  DEFAULT_HOOK_MATCHER,
  DEFAULT_HOOK_TIMEOUT_SEC,
  answersDirOf,
  appendAuditEntry,
  approvalAnswerBytes,
  approvalDir,
  approvalRequestDigest,
  atomicWriteJson,
  isFullyAbsolute,
  listPendingApprovals,
  pendingDirOf,
  removePendingRequest,
  sanitizeApprovalText,
} from './agy_approvals.mjs';

// Only the TUI opens this operator-provisioned key. The queue is untrusted.
// A process with unrestricted same-UID access needs separate OS isolation.
function signAnswer(answer, root, file) {
  if (!file || !isFullyAbsolute(file)) return null;
  const path = realpathSync(file);
  const rel = relative(realpathSync(root), path);
  if (!isAbsolute(rel) && !rel.startsWith('..' + sep)) return null;
  const key = createPrivateKey(readFileSync(path));
  if (key.asymmetricKeyType !== 'ed25519') return null;
  return sign(null, approvalAnswerBytes(answer), key).toString('base64');
}

const VALID_DECISIONS = new Set(['allow', 'deny']);

// Only programmatic callers without a snapshot may address the live queue directly.
// TUI rows carry the original record so even a reused ID cannot change session or command.
function displayedRows(pending, displayedIds, displayedRowMap) {
  if (displayedRowMap !== undefined) {
    const rows = displayedRowMap instanceof Map
      ? displayedRowMap
      : new Map(Object.entries(displayedRowMap ?? {}).map(([n, value]) => [Number(n), value]));
    if (displayedIds !== undefined) {
      const ids = [...rows.values()].map((value) => value?.id ?? value);
      if (!Array.isArray(displayedIds) || ids.length !== displayedIds.length ||
          ids.some((id, i) => id !== displayedIds[i])) return new Map();
    }
    return rows;
  }
  const items = displayedIds === undefined ? pending : displayedIds;
  return new Map(Array.isArray(items) ? items.map((item, i) => [i + 1, item]) : []);
}

function selectApproval(key, pending, rows, decision) {
  const stale = { ok: false, error: 'approvals: request not displayed or no longer pending; run /approvals to refresh' };
  if (!rows.size) return stale;
  // A disappeared row could turn an ambiguous prefix into a unique match.
  const byId = new Map(pending.map((r) => [r.id, r]));
  const displayed = new Map();
  for (const [row, expected] of rows) {
    const current = byId.get(expected?.id ?? expected);
    if (!current || !Number.isSafeInteger(row) || row < 1) return stale;
    if (typeof expected !== 'string' && JSON.stringify(expected) !== JSON.stringify(current)) return stale;
    displayed.set(row, current);
  }
  let rowIndex;
  if (!key) {
    if (pending.length !== 1) {
      const verb = decision === 'allow' ? '/approve' : '/deny';
      return { ok: false, error: `approvals: multiple pending requests (${pending.length}); specify ${verb} <#|id>` };
    }
    if (rows.size !== 1) return stale;
    rowIndex = rows.keys().next().value;
  } else if (/^\d+$/.test(key)) {
    rowIndex = Number(key);
  } else {
    const exact = pending.find((r) => r.id === key);
    const matches = exact ? [exact] : pending.filter((r) =>
      r.id.startsWith(key) || (typeof r.session === 'string' && r.session.startsWith(key)));
    if (matches.length > 1) {
      return { ok: false, error: `approvals: "${key}" matches ${matches.length} pending requests; be more specific` };
    }
    if (!matches.length) return stale;
    rowIndex = [...displayed].find(([, value]) => value === matches[0])?.[0];
  }
  const target = displayed.get(rowIndex);
  if (typeof target?.session !== 'string' || !target.session.trim()) return stale;
  return { ok: true, target, rowIndex };
}

/** Resolve by displayed row, exact ID or unique ID/session prefix. */
export function resolveApprovalRequest({
  idOrIndex = '',
  decision,
  reason = '',
  displayedIds,
  displayedRowMap,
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
  const rows = displayedRows(pending, displayedIds, displayedRowMap);
  const chosen = selectApproval(key, pending, rows, decision);
  if (!chosen.ok) return chosen;
  const { target, rowIndex } = chosen;

  const finalReason = sanitizeApprovalText(
    reason || (decision === 'allow' ? 'approved by user in aesop chat TUI' : 'denied by user in aesop chat TUI'),
    512,
  );
  const answerPath = join(answersDirOf(root), `${target.id}.json`);
  // Serialize the recheck and publication across TUIs. The hook may consume
  // and delete an answer before a stale resolver gets here.
  const claim = join(pendingDirOf(root), `${target.id}.lock`);
  try {
    mkdirSync(claim);
  } catch (err) {
    if (err.code !== 'EEXIST') throw err;
    return { ok: false, error: 'approvals: request is being resolved' };
  }
  let ts;
  try {
    const answeredAtMs = now();
    const current = listPendingApprovals({ dir: root, nowMs: answeredAtMs });
    const checked = selectApproval(key, current, rows, decision);
    if (!checked.ok || JSON.stringify(checked.target) !== JSON.stringify(target)) {
      return { ok: false, error: 'approvals: request changed or no longer pending' };
    }
    ts = new Date(answeredAtMs).toISOString();
    const answer = {
      version: APPROVAL_SCHEMA_VERSION,
      id: target.id,
      session: target.session,
      requestDigest: approvalRequestDigest(target),
      decision,
      reason: finalReason,
      ts,
      answeredAtMs,
    };
    try {
      answer.signature = signAnswer(answer, root, env.AESOP_AGY_APPROVAL_SIGNING_KEY_FILE);
    } catch { /* Never forward key material or filesystem errors to the UI. */ }
    if (!answer.signature) return { ok: false, error: 'approvals: missing or invalid Ed25519 signing key outside queue' };
    atomicWriteJson(answerPath, answer);
    removePendingRequest(target.id, { dir: root });
  } finally {
    try { rmdirSync(claim); } catch { /* stale claim fails closed */ }
  }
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
    }, { env, dir, logFile });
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
  return JSON.stringify(list);
}

/**
 * Watches the shared pending approval queue for live updates without restarting the TUI.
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

// Reserve 10% (30s with the default runner), at least 1s, for process
// startup, cleanup and writing the denial. Node timers use signed 32-bit ms.
export function maxApprovalTimeoutMs(timeoutSec) {
  if (!Number.isSafeInteger(timeoutSec) || timeoutSec < 2 || timeoutSec * 1000 > 0x7fffffff) return 0;
  const runnerMs = timeoutSec * 1000;
  return runnerMs - Math.max(1000, runnerMs / 10);
}

/**
 * Builds the ~/.gemini/config/hooks.json object for one-time global agy setup.
 */
export function recommendedHooksConfig({
  hookScriptPath,
  matcher = DEFAULT_HOOK_MATCHER,
  timeoutSec = DEFAULT_HOOK_TIMEOUT_SEC,
  platform = process.platform,
}) {
  if (!maxApprovalTimeoutMs(timeoutSec)) throw new RangeError('invalid hook runner timeoutSec');
  const raw = String(hookScriptPath);
  // Normalize Windows separators first. A doubled quote keeps cmd.exe in
  // quoted mode and passes a literal quote to Node. POSIX single quotes
  // already preserve backslashes, so only apostrophes need special handling.
  const command = platform === 'win32'
    ? `node "${raw.replaceAll('\\', '/').replaceAll('"', '""')}"`
    : `node '${raw.replace(/'/g, `'\\''`)}'`;
  return {
    'aesop-tui-approvals': {
      PreToolUse: [
        {
          matcher,
          hooks: [
            {
              type: 'command',
              command: timeoutSec === DEFAULT_HOOK_TIMEOUT_SEC
                ? command : command + ' --runner-timeout-sec=' + timeoutSec,
              timeout: timeoutSec,
            },
          ],
        },
      ],
    },
  };
}
