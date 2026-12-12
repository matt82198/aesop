/**
 * PURPOSE: this artifact exists to let Matt approve agy permission requests from every agy session inside the aesop chat TUI; status: real
 *
 * PreToolUse lifecycle hook for agy (configured in ~/.gemini/config/hooks.json or .agents/hooks.json).
 *
 * Contract (from agy hooks.md):
 *   - Receives PreToolUse JSON payload on stdin (conversationId, cwd, toolCall: {id, name, args}, ...).
 *   - Writes one JSON decision object on stdout and exits 0.
 *   - IMPORTANT: agy's hook runner fails OPEN on non-zero exit, hook timeout, or malformed JSON.
 *     This script therefore enforces its own internal wait deadline strictly shorter than hooks.json's
 *     timeout, catches every error, appends a denial to audit.jsonl, and ALWAYS exits 0 with
 *     {"decision":"deny","reason":"..."} on timeout or any error.
 *
 * Node stdlib only; never imports ui/.
 *
 * @module chat/agy_approval_hook
 */

import { execFileSync } from 'node:child_process';
import { existsSync, mkdirSync, readFileSync, realpathSync, rmSync, watch } from 'node:fs';
import { join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import {
  answersDirOf,
  appendAuditEntry,
  approvalDir,
  classifyApprovalScope,
  DEFAULT_APPROVAL_TIMEOUT_MS,
  enqueueApprovalRequest,
  isHeadlessAgyCommandLine,
  normalizeHookPayload,
  removePendingRequest,
  sanitizeApprovalText,
} from './agy_approvals.mjs';

function parsePositiveMs(raw, fallback) {
  if (raw === undefined || raw === null || raw === '') return { ok: true, value: fallback };
  const n = Number(raw);
  if (!Number.isFinite(n) || n <= 0) return { ok: false, value: fallback };
  return { ok: true, value: Math.trunc(n) };
}

function readAnswerFile(file) {
  if (!existsSync(file)) return null;
  for (let attempt = 0; attempt < 3; attempt += 1) {
    try {
      const text = readFileSync(file, 'utf8');
      if (text.trim() === '') continue;
      return { ok: true, data: JSON.parse(text) };
    } catch (err) {
      if (err && err.code === 'ENOENT') return null;
      if (attempt === 2) return { ok: false, error: err && err.message ? err.message : 'malformed answer file' };
    }
  }
  return null;
}

function waitForAnswer({ answerFile, answersDir, deadlineMs, pollMs, now }) {
  return new Promise((resolveWait) => {
    let settled = false;
    let watcher = null;
    let pollTimer = null;
    let deadlineTimer = null;

    const finish = (result) => {
      if (settled) return;
      settled = true;
      if (pollTimer) clearInterval(pollTimer);
      if (deadlineTimer) clearTimeout(deadlineTimer);
      try { watcher?.close(); } catch { /* ignore */ }
      resolveWait(result);
    };

    const check = () => {
      if (now() >= deadlineMs) {
        finish({ timedOut: true });
        return;
      }
      const read = readAnswerFile(answerFile);
      if (read !== null) {
        finish(read);
      }
    };

    try {
      mkdirSync(answersDir, { recursive: true });
      watcher = watch(answersDir, () => check());
      watcher.on('error', () => {});
    } catch {
      // Polling interval still detects the answer file.
    }

    const remaining = Math.max(0, deadlineMs - now());
    deadlineTimer = setTimeout(() => {
      finish({ timedOut: true });
    }, remaining);
    pollTimer = setInterval(check, Math.max(15, pollMs));
    check();
  });
}

function defaultDetectParentCommandLine() {
  try {
    if (process.platform === 'linux') {
      const lines = [];
      let pid = process.ppid;
      for (let i = 0; i < 6 && pid > 1; i += 1) {
        const rawCmd = readFileSync(`/proc/${pid}/cmdline`);
        const text = rawCmd.toString('utf8').replace(/\0+/g, ' ').trim();
        if (text) lines.push(text);
        const stat = readFileSync(`/proc/${pid}/stat`, 'utf8');
        const rparen = stat.lastIndexOf(')');
        const fields = rparen >= 0 ? stat.slice(rparen + 2).split(' ') : [];
        const nextPid = Number(fields[1]);
        if (!Number.isInteger(nextPid) || nextPid <= 1 || nextPid === pid) break;
        pid = nextPid;
      }
      return lines.join('\n');
    }
    if (process.platform === 'darwin') {
      const lines = [];
      let pid = process.ppid;
      for (let i = 0; i < 6 && pid > 1; i += 1) {
        const out = execFileSync('ps', ['-o', 'ppid=,args=', '-p', String(pid)], {
          encoding: 'utf8',
          timeout: 1500,
        }).trim();
        const m = out.match(/^(\d+)\s+(.*)$/s);
        if (!m) break;
        lines.push(m[2].trim());
        const nextPid = Number(m[1]);
        if (!Number.isInteger(nextPid) || nextPid <= 1 || nextPid === pid) break;
        pid = nextPid;
      }
      return lines.join('\n');
    }
    if (process.platform === 'win32') {
      const script = [
        `$p = ${process.ppid};`,
        '$out = @();',
        'for ($i = 0; $i -lt 6 -and $p -gt 0; $i++) {',
        '  $pr = Get-CimInstance Win32_Process -Filter "ProcessId=$p" -ErrorAction SilentlyContinue;',
        '  if (-not $pr) { break };',
        '  if ($pr.CommandLine) { $out += $pr.CommandLine };',
        '  if ($pr.ParentProcessId -eq $p) { break };',
        '  $p = $pr.ParentProcessId',
        '};',
        '$out -join "`n"',
      ].join(' ');
      return execFileSync('powershell.exe', ['-NoProfile', '-NonInteractive', '-Command', script], {
        encoding: 'utf8',
        timeout: 2500,
        windowsHide: true,
      }).trim();
    }
  } catch {
    // Best-effort ancestor inspection never fails open when another error occurs.
  }
  return '';
}

function bestEffortAudit(record, env) {
  try {
    appendAuditEntry(record, { env });
  } catch {
    // Audit write failure never turns a denial into an uncaught error / fail-open exit.
  }
}

/**
 * Core hook logic (importable for unit tests and invoked by the CLI entrypoint).
 * Returns `{}` (pass-through) for headless `agy -p` runs or interactive calls that agy would not
 * prompt for; otherwise queues for TUI approval and always resolves to `{decision: 'allow'|'deny', reason}`.
 * @param {{stdinText: string, env?: Record<string, string|undefined>, now?: () => number, pid?: number, settings?: object, parentCommandLine?: string, detectParentCommandLine?: () => string}} opts
 */
export async function runApprovalHook({
  stdinText,
  env = process.env,
  now = Date.now,
  pid = process.pid,
  settings,
  parentCommandLine,
  detectParentCommandLine = defaultDetectParentCommandLine,
} = {}) {
  const entryNowMs = now();
  const deny = (reason, meta = {}) => {
    const clean = sanitizeApprovalText(reason || 'denied (default deny)', 512);
    if (meta.log !== false) {
      bestEffortAudit({
        ts: new Date(now()).toISOString(),
        id: meta.id || '',
        session: meta.session || 'unknown',
        cwd: meta.cwd || 'unknown',
        tool: meta.tool || 'unknown',
        request: meta.request || '',
        answer: 'deny',
        reason: clean,
        source: meta.source || 'error',
      }, env);
    }
    return { decision: 'deny', reason: clean };
  };

  if (
    /^(?:1|true|yes|on)$/i.test(String(env.AESOP_AGY_APPROVAL_PASSTHROUGH ?? '').trim())
    || /^(?:1|true|yes|on)$/i.test(String(env.AESOP_AGY_HEADLESS ?? '').trim())
    || /^(?:1|true|yes|on)$/i.test(String(env.AGY_HEADLESS ?? '').trim())
    || /^(?:1|true|yes|on)$/i.test(String(env.ANTIGRAVITY_HEADLESS ?? '').trim())
  ) {
    return {};
  }

  let payload;
  try {
    payload = JSON.parse(String(stdinText ?? ''));
  } catch {
    return deny('aesop agy approval hook: malformed PreToolUse stdin JSON (default deny)', { source: 'error' });
  }

  if (!payload || typeof payload !== 'object' || Array.isArray(payload) || !payload.toolCall || typeof payload.toolCall.name !== 'string' || payload.toolCall.name.trim() === '') {
    return deny('aesop agy approval hook: invalid PreToolUse payload (default deny)', { source: 'error' });
  }

  const scope = classifyApprovalScope(payload, { env, settings, parentCommandLine });
  if (!scope.queue) {
    return {};
  }

  const timeoutParsed = parsePositiveMs(env.AESOP_AGY_APPROVAL_TIMEOUT_MS, DEFAULT_APPROVAL_TIMEOUT_MS);
  if (!timeoutParsed.ok) {
    return deny('aesop agy approval hook: invalid AESOP_AGY_APPROVAL_TIMEOUT_MS (default deny)', { source: 'error' });
  }
  const deadlineMs = entryNowMs + timeoutParsed.value;
  const pollParsed = parsePositiveMs(env.AESOP_AGY_APPROVAL_POLL_MS, 100);
  const pollMs = pollParsed.ok ? pollParsed.value : 100;

  let req;
  try {
    req = normalizeHookPayload(payload, { nowMs: entryNowMs, timeoutMs: timeoutParsed.value, pid });
  } catch (err) {
    return deny(`aesop agy approval hook: ${err && err.message ? err.message : 'invalid payload'} (default deny)`, { source: 'error' });
  }

  if (parentCommandLine === undefined && !env.AESOP_AGY_PARENT_CMDLINE) {
    const ancestorCmds = detectParentCommandLine();
    if (ancestorCmds && isHeadlessAgyCommandLine(ancestorCmds)) {
      return {};
    }
  }

  if (deadlineMs - now() <= 0) {
    return deny(`aesop agy approval hook: timed out after ${timeoutParsed.value}ms waiting for TUI approval (default deny)`, {
      id: req.id, session: req.session, cwd: req.cwd, tool: req.tool, request: req.request, source: 'timeout',
    });
  }

  const root = approvalDir(env);
  const answersDir = answersDirOf(root);
  const answerFile = join(answersDir, `${req.id}.json`);

  try {
    enqueueApprovalRequest(req, { env, dir: root });
  } catch (err) {
    return deny(`aesop agy approval hook: failed to enqueue request (${err && err.code ? err.code : 'write error'}; default deny)`, {
      id: req.id, session: req.session, cwd: req.cwd, tool: req.tool, request: req.request, source: 'error',
    });
  }

  const cleanupSignal = () => {
    removePendingRequest(req.id, { env, dir: root });
  };
  process.once('SIGINT', cleanupSignal);
  process.once('SIGTERM', cleanupSignal);

  try {
    const result = await waitForAnswer({
      answerFile,
      answersDir,
      deadlineMs: req.expiresAtMs,
      pollMs,
      now,
    });

    removePendingRequest(req.id, { env, dir: root });
    try { rmSync(answerFile, { force: true }); } catch { /* ignore */ }

    if (result.timedOut) {
      return deny(`aesop agy approval hook: timed out after ${timeoutParsed.value}ms waiting for TUI approval (default deny)`, {
        id: req.id, session: req.session, cwd: req.cwd, tool: req.tool, request: req.request, source: 'timeout',
      });
    }
    if (!result.ok || !result.data || typeof result.data !== 'object') {
      return deny(`aesop agy approval hook: unreadable approval answer (${result.error || 'invalid'}; default deny)`, {
        id: req.id, session: req.session, cwd: req.cwd, tool: req.tool, request: req.request, source: 'error',
      });
    }
    if (result.data.id && result.data.id !== req.id) {
      return deny('aesop agy approval hook: answer id mismatch (default deny)', {
        id: req.id, session: req.session, cwd: req.cwd, tool: req.tool, request: req.request, source: 'error',
      });
    }
    const decision = result.data.decision;
    if (decision !== 'allow' && decision !== 'deny') {
      return deny(`aesop agy approval hook: invalid decision "${String(decision)}" (default deny)`, {
        id: req.id, session: req.session, cwd: req.cwd, tool: req.tool, request: req.request, source: 'error',
      });
    }
    const reason = sanitizeApprovalText(
      result.data.reason || (decision === 'allow' ? 'approved in aesop chat TUI' : 'denied in aesop chat TUI'),
      512,
    );
    return { decision, reason };
  } catch (err) {
    removePendingRequest(req.id, { env, dir: root });
    return deny(`aesop agy approval hook: internal error (${err && err.message ? err.message : 'unknown'}; default deny)`, {
      id: req.id, session: req.session, cwd: req.cwd, tool: req.tool, request: req.request, source: 'error',
    });
  } finally {
    process.removeListener('SIGINT', cleanupSignal);
    process.removeListener('SIGTERM', cleanupSignal);
  }
}

function resolveRealPath(p) {
  const abs = resolve(p);
  try {
    return realpathSync(abs);
  } catch {
    return abs;
  }
}

export function isHookMainModule(metaUrl = import.meta.url, argv1 = process.argv[1], platform = process.platform) {
  if (!argv1) return false;
  const self = resolveRealPath(fileURLToPath(metaUrl));
  const invoked = resolveRealPath(argv1);
  return platform === 'win32'
    ? self.toLowerCase() === invoked.toLowerCase()
    : self === invoked;
}

if (isHookMainModule()) {
  let stdinText = '';
  try {
    stdinText = readFileSync(0, 'utf8');
  } catch {
    stdinText = '';
  }
  runApprovalHook({ stdinText, env: process.env })
    .then((out) => {
      process.stdout.write(`${JSON.stringify(out)}\n`);
      process.exit(0);
    })
    .catch(() => {
      process.stdout.write(`${JSON.stringify({ decision: 'deny', reason: 'aesop agy approval hook: fatal error (default deny)' })}\n`);
      process.exit(0);
    });
}
