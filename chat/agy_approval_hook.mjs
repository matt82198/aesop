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

import { createPublicKey, verify } from 'node:crypto';
import { execFileSync } from 'node:child_process';
import { mkdirSync, readFileSync, realpathSync, rmSync, watch } from 'node:fs';
import { join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import {
  answersDirOf,
  appendAuditEntry,
  approvalAnswerBytes,
  approvalDir,
  approvalRequestDigest,
  classifyApprovalScope,
  DEFAULT_APPROVAL_TIMEOUT_MS,
  DEFAULT_HOOK_TIMEOUT_SEC,
  enqueueApprovalRequest,
  isHeadlessAgyCommandLine,
  normalizeHookPayload,
  removePendingRequest,
  sanitizeApprovalText,
} from './agy_approvals.mjs';
import { maxApprovalTimeoutMs } from './agy_approval_resolver.mjs';

// Pin the operator's literal SPKI before publishing. Never discover a
// verifier in pending/, answers/, or a file selected by the queue writer.
function pinnedKey(pin) {
  try {
    const format = { format: 'der', type: 'spki' };
    const key = createPublicKey({ ...format, key: Buffer.from(pin, 'base64') });
    if (key.asymmetricKeyType === 'ed25519' && key.export(format).toString('base64') === pin) return key;
  } catch { /* Deny below. */ }
  return null;
}

function validSignature({ signature, ...answer }, key) {
  if (typeof signature !== 'string' || signature.length !== 88) return false;
  const bytes = Buffer.from(signature, 'base64');
  return bytes.length === 64 && bytes.toString('base64') === signature
    && verify(null, approvalAnswerBytes(answer), key, bytes);
}

function parsePositiveMs(raw, fallback) {
  if (raw === undefined || raw === null || raw === '') return { ok: true, value: fallback };
  const n = Number(raw);
  if (!Number.isFinite(n) || n <= 0) return { ok: false, value: fallback };
  return { ok: true, value: Math.trunc(n) };
}

function readAnswerFile(file) {
  try {
    const bytes = readFileSync(file);
    const text = new TextDecoder('utf-8', { fatal: true }).decode(bytes);
    return { ok: true, data: JSON.parse(text) };
  } catch (err) {
    // A newly published answer can be briefly locked. Retry within the original deadline.
    if (['ENOENT', 'EBUSY', 'EPERM', 'EACCES'].includes(err?.code)) return null;
    return { ok: false, error: err?.message || 'malformed answer file' };
  }
}

function enqueueAndWaitForAnswer({ enqueue, answerFile, answersDir, deadlineMs, pollMs, now }) {
  return new Promise((resolveWait) => {
    let settled = false;
    let watcher = null;
    let pollTimer = null;
    let deadlineTimer = null;

    const finish = (result) => {
      if (settled) return;
      settled = true;
      process.removeListener('SIGINT', cancel);
      process.removeListener('SIGTERM', cancel);
      if (pollTimer) clearInterval(pollTimer);
      if (deadlineTimer) clearTimeout(deadlineTimer);
      try { watcher?.close(); } catch { /* ignore */ }
      resolveWait(result);
    };
    const cancel = () => finish({ cancelled: true });
    process.on('SIGINT', cancel);
    process.on('SIGTERM', cancel);

    // A POSIX caller can signal the hook as soon as the pending file is visible.
    // Install both handlers before publishing it.
    try {
      enqueue();
    } catch (err) {
      finish({ enqueueError: err?.code || 'write error' });
      return;
    }
    if (settled) return;

    const check = () => {
      if (settled) return;
      if (now() >= deadlineMs) {
        finish({ timedOut: true });
        return;
      }
      const read = readAnswerFile(answerFile);
      if (read !== null) {
        finish(now() >= deadlineMs ? { timedOut: true } : read);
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

export function defaultDetectParentCommandLine(
  remainingMs,
  { platform = process.platform, ppid = process.ppid, readFile = readFileSync, execFile = execFileSync } = {},
) {
  const lines = [];
  try {
    if (platform === 'linux') {
      let pid = ppid;
      for (let i = 0; i < 6 && pid >= 1; i += 1) {
        // Quote each argv entry for the scope tokenizer, including embedded quotes and newlines.
        const rawCmd = readFile(`/proc/${pid}/cmdline`, 'utf8');
        if (rawCmd) lines.push(rawCmd.replace(/\0$/, '').split('\0').map(arg => JSON.stringify(arg)).join(' '));
        const stat = readFile(`/proc/${pid}/stat`, 'utf8');
        const rparen = stat.lastIndexOf(')');
        const fields = rparen >= 0 ? stat.slice(rparen + 2).split(' ') : [];
        const nextPid = Number(fields[1]);
        if (pid === 1 || !Number.isInteger(nextPid) || nextPid < 1 || nextPid === pid) break;
        pid = nextPid;
      }
    }
    if (platform === 'darwin') {
      // Share half the remaining budget across all ancestors, leaving time to queue.
      const lookupDeadline = Date.now() + Math.floor(remainingMs / 2);
      let pid = ppid;
      for (let i = 0; i < 6 && pid >= 1; i += 1) {
        const timeout = Math.min(1500, lookupDeadline - Date.now());
        if (timeout <= 0) break;
        const out = execFile('ps', ['-o', 'ppid=,args=', '-p', String(pid)], {
          encoding: 'utf8',
          timeout,
        }).trim();
        const m = out.match(/^(\d+)\s+(.*)$/s);
        if (!m) break;
        lines.push(m[2].trim());
        const nextPid = Number(m[1]);
        if (pid === 1 || !Number.isInteger(nextPid) || nextPid < 1 || nextPid === pid) break;
        pid = nextPid;
      }
    }
    if (platform === 'win32') {
      // Reserve at least half the remaining time for the queue and answer.
      // A zero execFileSync timeout would disable the limit entirely.
      const timeout = Math.min(2500, Math.floor(remainingMs / 2));
      if (timeout <= 0) return '';
      const script = [
        `$p = ${ppid};`,
        '$out = @();',
        'for ($i = 0; $i -lt 6 -and $p -gt 0; $i++) {',
        '  $pr = Get-CimInstance Win32_Process -Filter "ProcessId=$p" -ErrorAction SilentlyContinue;',
        '  if (-not $pr) { break };',
        '  if ($pr.CommandLine) { $out += $pr.CommandLine };',
        '  if ($pr.ParentProcessId -eq $p) { break };',
        '  $p = $pr.ParentProcessId',
        '};',
        'ConvertTo-Json -InputObject $out -Compress',
      ].join(' ');
      const result = execFile('powershell.exe', ['-NoProfile', '-NonInteractive', '-Command', script], {
        encoding: 'utf8',
        timeout,
        windowsHide: true,
      }).trim();
      const ancestors = JSON.parse(result);
      return Array.isArray(ancestors) ? ancestors : [];
    }
  } catch {
    // An older ancestor may have exited. Keep the command lines already read.
  }
  return lines;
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
 * @param {{stdinText?: string, stdin?: import('node:stream').Readable, runnerTimeoutSec?: number, env?: Record<string, string|undefined>, now?: () => number, pid?: number, settings?: object, parentCommandLine?: string, detectParentCommandLine?: () => string}} opts
 */
export async function runApprovalHook({
  stdinText,
  stdin,
  runnerTimeoutSec = DEFAULT_HOOK_TIMEOUT_SEC,
  env = process.env,
  now = Date.now,
  pid = process.pid,
  settings,
  parentCommandLine,
  detectParentCommandLine,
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

  const timeoutParsed = parsePositiveMs(env.AESOP_AGY_APPROVAL_TIMEOUT_MS, DEFAULT_APPROVAL_TIMEOUT_MS);
  const maxWaitMs = maxApprovalTimeoutMs(runnerTimeoutSec);
  if (!maxWaitMs) return deny('aesop agy approval hook: invalid runner timeout (default deny)');
  // A custom runner can be shorter than the configured approval timeout.
  // Bound stdin even before we know whether this call needs approval.
  const deadlineMs = entryNowMs + Math.min(timeoutParsed.value, maxWaitMs);
  if (stdin) {
    const timeout = new Error('stdin timeout');
    const timer = setTimeout(() => stdin.destroy(timeout), Math.max(0, deadlineMs - now()));
    try {
      stdinText = '';
      for await (const chunk of stdin.setEncoding('utf8')) stdinText += chunk;
    } catch (err) {
      if (err !== timeout) return deny('aesop agy approval hook: failed to read stdin (default deny)');
      stdinText = null;
    } finally {
      clearTimeout(timer);
    }
    if (stdinText === null || now() >= deadlineMs) {
      return deny('aesop agy approval hook: timed out reading stdin (default deny)', { source: 'timeout' });
    }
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

  if (parentCommandLine === undefined && !env.AESOP_AGY_PARENT_CMDLINE) {
    const ancestorCmds = detectParentCommandLine === undefined
      ? defaultDetectParentCommandLine(deadlineMs - now())
      : detectParentCommandLine();
    if (ancestorCmds && isHeadlessAgyCommandLine(ancestorCmds)) {
      return {};
    }
  }

  if (!timeoutParsed.ok || timeoutParsed.value < 1 || timeoutParsed.value > maxWaitMs) {
    return deny('aesop agy approval hook: invalid AESOP_AGY_APPROVAL_TIMEOUT_MS (expected 1-' + maxWaitMs + 'ms for runner timeout, default deny)', { source: 'error' });
  }
  const pollParsed = parsePositiveMs(env.AESOP_AGY_APPROVAL_POLL_MS, 100);
  const pollMs = pollParsed.ok ? pollParsed.value : 100;

  let req;
  try {
    req = normalizeHookPayload(payload, { nowMs: entryNowMs, timeoutMs: timeoutParsed.value, pid });
  } catch (err) {
    return deny(`aesop agy approval hook: ${err && err.message ? err.message : 'invalid payload'} (default deny)`, { source: 'error' });
  }

  if (deadlineMs - now() <= 0) {
    return deny(`aesop agy approval hook: timed out after ${timeoutParsed.value}ms waiting for TUI approval (default deny)`, {
      id: req.id, session: req.session, cwd: req.cwd, tool: req.tool, request: req.request, source: 'timeout',
    });
  }

  const key = pinnedKey(env.AESOP_AGY_APPROVAL_PUBLIC_KEY);
  if (!key) return deny('aesop agy approval hook: invalid or missing AESOP_AGY_APPROVAL_PUBLIC_KEY (default deny)', req);
  let root;
  try {
    root = approvalDir(env);
  } catch (err) {
    return deny(`aesop agy approval hook: ${err && err.message ? err.message : 'invalid approval dir'} (default deny)`, {
      id: req.id, session: req.session, cwd: req.cwd, tool: req.tool, request: req.request, source: 'error',
    });
  }
  const answersDir = answersDirOf(root);
  const answerFile = join(answersDir, `${req.id}.json`);

  try {
    const result = await enqueueAndWaitForAnswer({
      enqueue: () => enqueueApprovalRequest(req, { env, dir: root }),
      answerFile,
      answersDir,
      deadlineMs: req.expiresAtMs,
      pollMs,
      now,
    });

    if (result.enqueueError) {
      return deny(`aesop agy approval hook: failed to enqueue request (${result.enqueueError}; default deny)`, {
        id: req.id, session: req.session, cwd: req.cwd, tool: req.tool, request: req.request, source: 'error',
      });
    }
    removePendingRequest(req.id, { env, dir: root });
    try { rmSync(answerFile, { force: true }); } catch { /* ignore */ }

    if (result.cancelled) {
      return deny('aesop agy approval hook: cancelled by signal (default deny)', {
        id: req.id, session: req.session, cwd: req.cwd, tool: req.tool, request: req.request, source: 'error',
      });
    }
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
    if (result.data.id !== req.id) {
      return deny('aesop agy approval hook: answer id mismatch (default deny)', {
        id: req.id, session: req.session, cwd: req.cwd, tool: req.tool, request: req.request, source: 'error',
      });
    }
    if (result.data.session !== req.session || result.data.requestDigest !== approvalRequestDigest(req)) {
      return deny('aesop agy approval hook: answer does not match original request (default deny)', {
        id: req.id, session: req.session, cwd: req.cwd, tool: req.tool, request: req.request, source: 'error',
      });
    }
    const decision = result.data.decision;
    if (decision !== 'allow' && decision !== 'deny') {
      return deny(`aesop agy approval hook: invalid decision "${String(decision)}" (default deny)`, {
        id: req.id, session: req.session, cwd: req.cwd, tool: req.tool, request: req.request, source: 'error',
      });
    }
    if (!validSignature(result.data, key)) {
      return deny('aesop agy approval hook: invalid approval signature (default deny)', req);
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
  // Existing hooks without arguments use the recommended 300-second runner.
  const args = process.argv.slice(2);
  const runnerTimeoutSec = args.length === 0 ? DEFAULT_HOOK_TIMEOUT_SEC
    : Number(/^--runner-timeout-sec=(\d+)$/.exec(args.join(' '))?.[1]);
  const out = await runApprovalHook({ stdin: process.stdin, runnerTimeoutSec }).catch(() => ({
    decision: 'deny', reason: 'aesop agy approval hook: fatal error (default deny)',
  }));
  // Let Node drain piped stdout before exiting.
  process.exitCode = 0;
  process.stdout.write(`${JSON.stringify(out)}\n`);
}
