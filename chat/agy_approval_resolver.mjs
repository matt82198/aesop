/**
 * Resolver, live watcher, and hooks.json builder for cross-session agy PreToolUse approvals.
 * Node stdlib only; never imports ui/.
 *
 * @module chat/agy_approval_resolver
 */

import { existsSync, watch } from 'node:fs';
import { join } from 'node:path';
import {
  APPROVAL_SCHEMA_VERSION,
  DEFAULT_HOOK_MATCHER,
  DEFAULT_HOOK_TIMEOUT_SEC,
  answersDirOf,
  appendAuditEntry,
  approvalDir,
  atomicWriteJson,
  listPendingApprovals,
  pendingDirOf,
  removePendingRequest,
  sanitizeApprovalText,
} from './agy_approvals.mjs';

const VALID_DECISIONS = new Set(['allow', 'deny']);

function resolveNumericTarget({ idx, pending, displayedIds, displayedRowMap }) {
  if (displayedRowMap && typeof displayedRowMap === 'object') {
    const expectedId = displayedRowMap instanceof Map ? displayedRowMap.get(idx) : displayedRowMap[idx];
    if (!expectedId) {
      return { ok: false, error: `approvals: row #${idx} is not in the displayed list; run /approvals to refresh` };
    }
    const foundIdx = pending.findIndex((r) => r.id === expectedId);
    if (foundIdx === -1) {
      return { ok: false, error: `approvals: row #${idx} (${expectedId}) is no longer pending; run /approvals to refresh` };
    }
    return { ok: true, target: pending[foundIdx], rowIndex: idx };
  }
  if (Array.isArray(displayedIds) && displayedIds.length > 0) {
    if (idx < 1 || idx > displayedIds.length) {
      return { ok: false, error: `approvals: row #${idx} out of range (1..${displayedIds.length})` };
    }
    const expectedId = displayedIds[idx - 1];
    const foundIdx = pending.findIndex((r) => r.id === expectedId);
    if (foundIdx === -1) {
      return { ok: false, error: `approvals: row #${idx} (${expectedId}) is no longer pending; run /approvals to refresh` };
    }
    return { ok: true, target: pending[foundIdx], rowIndex: idx };
  }
  if (idx >= 1 && idx <= pending.length) {
    return { ok: true, target: pending[idx - 1], rowIndex: idx };
  }
  return { ok: false, error: `approvals: row #${idx} out of range (1..${pending.length})` };
}

function resolveEmptyKeyTarget({ pending, displayedIds, displayedRowMap, decision }) {
  if (displayedRowMap && typeof displayedRowMap === 'object') {
    const entries = displayedRowMap instanceof Map
      ? [...displayedRowMap.entries()]
      : Object.entries(displayedRowMap).map(([k, v]) => [Number(k), v]);
    if (entries.length === 1) {
      const [rowNum, expectedId] = entries[0];
      const foundIdx = pending.findIndex((r) => r.id === expectedId);
      if (foundIdx === -1) {
        return { ok: false, error: `approvals: displayed request (${expectedId}) is no longer pending; run /approvals to refresh` };
      }
      return { ok: true, target: pending[foundIdx], rowIndex: rowNum };
    }
    if (entries.length > 1) {
      const verb = decision === 'allow' ? '/approve' : '/deny';
      return { ok: false, error: `approvals: multiple pending requests (${entries.length}); specify ${verb} <#|id>` };
    }
  }
  if (Array.isArray(displayedIds) && displayedIds.length === 1) {
    const expectedId = displayedIds[0];
    const foundIdx = pending.findIndex((r) => r.id === expectedId);
    if (foundIdx === -1) {
      return { ok: false, error: `approvals: displayed request (${expectedId}) is no longer pending; run /approvals to refresh` };
    }
    return { ok: true, target: pending[foundIdx], rowIndex: foundIdx + 1 };
  }
  if (Array.isArray(displayedIds) && displayedIds.length > 1) {
    const verb = decision === 'allow' ? '/approve' : '/deny';
    return { ok: false, error: `approvals: multiple pending requests (${displayedIds.length}); specify ${verb} <#|id>` };
  }
  if (pending.length === 1) return { ok: true, target: pending[0], rowIndex: 1 };
  const verb = decision === 'allow' ? '/approve' : '/deny';
  return { ok: false, error: `approvals: multiple pending requests (${pending.length}); specify ${verb} <#|id>` };
}

/**
 * Resolves a pending request by displayed row number, exact id, or unique id prefix.
 * When `displayedRowMap` / `displayedIds` is provided, numeric row lookups bind strictly to the displayed snapshot ID.
 */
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
  let target = null;
  let rowIndex = -1;
  if (key === '') {
    const chosen = resolveEmptyKeyTarget({ pending, displayedIds, displayedRowMap, decision });
    if (!chosen.ok) return chosen;
    target = chosen.target;
    rowIndex = chosen.rowIndex;
  } else if (/^\d+$/.test(key)) {
    const chosen = resolveNumericTarget({ idx: Number(key), pending, displayedIds, displayedRowMap });
    if (!chosen.ok) return chosen;
    target = chosen.target;
    rowIndex = chosen.rowIndex;
  } else {
    const exactIdx = pending.findIndex((r) => r.id === key);
    if (exactIdx >= 0) {
      target = pending[exactIdx];
      rowIndex = exactIdx + 1;
    } else {
      const prefixMatches = pending
        .map((r, i) => ({ r, i }))
        .filter(({ r }) => r.id.startsWith(key) || (typeof r.session === 'string' && r.session.startsWith(key)));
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
  return list.map((r) => `${r.id}:${r.createdAtMs ?? 0}:${r.expiresAtMs ?? 0}`).join('|');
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

/**
 * Builds the ~/.gemini/config/hooks.json object for one-time global agy setup.
 */
export function recommendedHooksConfig({
  hookScriptPath,
  matcher = DEFAULT_HOOK_MATCHER,
  timeoutSec = DEFAULT_HOOK_TIMEOUT_SEC,
  platform = process.platform,
}) {
  const raw = String(hookScriptPath);
  const command = platform === 'win32'
    ? `node "${raw.replace(/\\/g, '/').replace(/"/g, '\\"')}"`
    : `node '${raw.replace(/'/g, `'\\''`)}'`;
  return {
    'aesop-tui-approvals': {
      PreToolUse: [
        {
          matcher,
          hooks: [
            {
              type: 'command',
              command,
              timeout: timeoutSec,
            },
          ],
        },
      ],
    },
  };
}
