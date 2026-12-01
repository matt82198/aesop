/**
 * Chat session: owns the transcript and status, runs slash commands, and streams backend chunks.
 *
 * submit(line, chunks) returns a promise. Each chunk of an async-iterable backend is appended
 * to the streaming assistant message and onFrame is called with a fresh frame right away, so
 * the frame for chunk N is emitted while the stream is still open. That holds for an injected
 * source that yields incrementally. The default backend, pipeSource, also streams: it yields
 * each stdout write of the pipe turn as it arrives, so the reply repaints chunk by chunk.
 *
 * Node stdlib only. The default backend is the stdio pipe runtime (raw passthrough, no network
 * call); a test or embedder can inject another backend through the `source` option.
 *
 * @module chat/session
 */

import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { Readable, Writable } from 'node:stream';
import { StringDecoder } from 'node:string_decoder';
import { runPipe } from '../stdio/pipe.mjs';
import { runChatBridge } from './backends/orchestrator_source.mjs';
import { CasIntegrityError, inspectPtr, pinEnvelope, rawBytes, resolveShortPtr } from './cas_store.mjs';
import { parseSlash } from './input.mjs';
import { dispatchPoolTarget, parseTargetMention } from './peer_bus.mjs';
import { renderFrame } from './render.mjs';

const HELP_LINES = [
  'Slash commands:',
  '  /help                  list these commands',
  '  /workers, /roster      open Swarm Roster & Inspector (Shift+Tab / Alt+W)',
  '  /dispatch <id> <msg>   uniform mem-pointer dispatch to any pool worker (@<id> <msg>)',
  '  /bus [all]             filter stream to Cross-LLM interactions (Alt+1..5)',
  '  /ptrs                  list pinned lossless CAS mem pointers',
  '  /open <ptr>, /raw <p>  verify SHA-256 and expand/print lossless pointer bytes (Ctrl+O)',
  '  /approve <id>, /deny   approve or deny a gated orchestrator intent',
  '  /codex <task>          Codex CLI task in a visible window; start and end shown in the feed',
  '  /codex-app <msg>       send one message to the Codex app thread from peers config',
  '  /agy <msg>             send one printable ASCII line to the agy CLI pid from peers config',
  '  /peers                 peers config and the last status per peer',
  '  /model <prov>/<model>  switch provider and model (transcript is kept)',
  '  /models                list configured providers and models',
  '  /auth                  show credential status (no network call)',
  '  /detect                probe loopback candidates only, on request',
  '  /clear                 clear the transcript',
  '  /exit, /quit           leave chat (ctrl-c twice also quits)',
  'Keys:',
  '  enter submits; end a line with a backslash then enter to continue it',
  '  up/down walk history; ctrl-u clears the line; ctrl-d on an empty line exits',
  '  ctrl-c once shows a hint, twice quits; paste keeps its newlines',
  '  ctrl-o expands pointers; shift+tab toggles pool roster; alt+1..5 filters stream',
];

const DEFAULT_STATUS = {
  model: 'claude-haiku-5-5',
  provider: 'anthropic',
  cwd: process.cwd(),
  tokens: 0,
  elapsedMs: 0,
  spinnerTick: 0,
};

/** Interval between spinner and elapsed-time refreshes while a reply streams. */
const SPINNER_INTERVAL_MS = 100;

const POOL_TARGET_ALIASES = {
  codex: 'codex-cli',
  'codex-exec': 'codex-cli',
  'agy-headless': 'agy-cli',
  'agy-interactive': 'agy',
  claude: 'claude:orch',
  'claude-orch': 'claude:orch',
  orchestrator: 'claude:orch',
};

function normalizePoolTarget(raw) {
  const t = String(raw || '').trim();
  if (POOL_TARGET_ALIASES[t]) return POOL_TARGET_ALIASES[t];
  if (t.startsWith('codex-exec')) return `codex-cli:${t.slice('codex-exec'.length).replace(/^[-:]/, '')}`;
  if (t.startsWith('agy-slot-') || t.startsWith('agy-headless:')) return `agy-cli:${t.replace(/^agy-(?:slot-|headless:)/, '')}`;
  return t;
}

function friendlyWorkerLabel(routed, display) {
  if (routed === 'claude:orch') return 'Claude (orchestrator)';
  if (routed === 'agy' || routed.startsWith('agy:interactive')) return 'Agy';
  if (routed.startsWith('codex-app')) return 'Codex App';
  if (routed.startsWith('codex-cli')) return 'Codex';
  if (routed.startsWith('agy-cli')) return 'Agy Headless';
  if (routed.startsWith('qwen')) return 'Qwen';
  return display;
}

function cleanHex(id) {
  const s = String(id || '').trim();
  return s.startsWith('sha256:') ? s.slice(7) : s;
}

/**
 * Default backend: runs the stdio pipe runtime in raw passthrough mode for one turn.
 * @param {string} line
 * @param {{stdin?: NodeJS.ReadableStream}} [opts]
 * @returns {AsyncGenerator<string>}
 */
export async function* pipeSource(line, { stdin: injected } = {}) {
  const stdin = injected ?? Readable.from([Buffer.from(String(line), 'utf8')]);
  const decoder = new StringDecoder('utf8');
  const queue = [];
  const err = [];
  let wake = null;
  let finished = false;
  let failure = null;
  const notify = () => {
    const resume = wake;
    wake = null;
    if (resume) resume();
  };
  const stdout = new Writable({
    write(chunk, _enc, cb) {
      queue.push(Buffer.from(chunk));
      notify();
      cb();
    },
  });
  const stderr = new Writable({
    write(chunk, _enc, cb) {
      err.push(Buffer.from(chunk));
      cb();
    },
  });
  runPipe({ stdin, stdout, stderr, argv: [] })
    .then((code) => {
      if (code !== 0) {
        const detail = Buffer.concat(err).toString('utf8').trim();
        failure = new Error(`pipe exited with code ${code}${detail ? `: ${detail}` : ''}`);
      }
    })
    .catch((e) => {
      failure = e;
    })
    .finally(() => {
      finished = true;
      notify();
    });

  while (true) {
    if (queue.length > 0) {
      const text = decoder.write(Buffer.concat(queue.splice(0)));
      if (text !== '') yield text;
      continue;
    }
    if (finished) break;
    await new Promise((resolve) => {
      wake = resolve;
    });
  }
  const tail = decoder.end();
  if (tail !== '') yield tail;
  if (failure) throw failure;
}

/**
 * Stateful chat session. Rendering is delegated to renderFrame; this class never writes to a stream.
 */
export class Session {
  constructor({
    columns = 80,
    rows = 24,
    color = false,
    unicode = false,
    chrome = 'classic',
    pointerMode = false,
    env = process.env,
    status = {},
    onFrame = () => {},
    source = pipeSource,
    hooks = {},
  } = {}) {
    this.opts = { columns, rows, color, unicode };
    this.onFrame = onFrame;
    this.source = source;
    this.hooks = hooks;
    this.pointerMode = Boolean(pointerMode);
    this.env = env;
    this.committedTokens = 0;
    this.committedEstimated = false;
    this.committedCost = undefined;
    this.state = {
      chrome,
      transcript: [],
      ptrs: [],
      expandedPtrs: [],
      focusedPtrId: null,
      workers: [],
      busThreads: [],
      filter: 'all',
      drawerMode: 'closed',
      selectedWorkerId: null,
      scrollOffset: 0,
      popup: null,
      inputBuffer: '',
      cursor: 0,
      mode: 'idle',
      hint: null,
      exit: false,
      status: { ...DEFAULT_STATUS, ...status },
    };
  }

  /** Renders the current state and hands the frame to onFrame. */
  emit() {
    this.onFrame(renderFrame(this.state, this.opts));
  }

  resize(columns, rows) {
    this.opts.columns = Math.max(1, Math.trunc(columns) || 1);
    this.opts.rows = Math.max(1, Math.trunc(rows) || 1);
  }

  setInput(input) {
    this.state.inputBuffer = input.inputBuffer;
    this.state.cursor = input.cursor;
    if ('popup' in input) this.state.popup = input.popup;
    this.emit();
  }

  setHint(text) {
    this.state.hint = text ?? null;
    this.emit();
  }

  /** Updates live 6-surface worker roster and correlated Cross-LLM bus events. */
  setFleetSnapshot({ workers, bus } = {}) {
    if (Array.isArray(workers)) {
      this.state.workers = workers.map((w) => ({
        ...w,
        id: w.id || w.worker_id,
        state: w.state || w.status,
      }));
    }
    if (Array.isArray(bus) && bus.length > 0) {
      const seen = new Set(this.state.busThreads.map((b) => b.id).filter(Boolean));
      for (const item of bus) {
        const entry = {
          ...item,
          id: item.id || `${item.correlation_id || 'bus'}:${item.ts_ms || ''}:${item.sender || item.from_agent || ''}`,
          from_agent: item.from_agent || item.sender || item.from,
          to_agent: item.to_agent || item.recipient || item.to,
        };
        const rawPid = cleanHex(item.ptr_id || item.output_ptr || item.input_ptr || '');
        if (!entry.ptr && /^[0-9a-f]{64}$/.test(rawPid)) {
          try {
            const envObj = inspectPtr(rawPid, { env: this.env });
            const raw = rawBytes(rawPid, { env: this.env }).toString('utf8');
            entry.ptr = { id: rawPid, bytes: envObj.byte_len, lines: envObj.line_count, raw, verified: true, quiet: true };
          } catch { /* external or non-envelope sha */ }
        }
        if (entry.id && seen.has(entry.id)) continue;
        if (entry.id) seen.add(entry.id);
        this.state.busThreads.push(entry);
        if (['tui', 'you', 'user'].includes(String(entry.to_agent || '').toLowerCase()) && entry.from_agent !== 'tui' && String(entry.body || '').trim()) {
          const senderLabel = entry.from_agent === 'orchestrator' ? 'claude' : (entry.from_agent || 'peer');
          this.state.transcript.push({ role: 'worker', workerId: senderLabel, state: 'active', text: String(entry.body).trim() });
        }
      }
      if (this.state.busThreads.length > 200) this.state.busThreads.splice(0, this.state.busThreads.length - 200);
    }
    this.emit();
  }

  /** Applies pure UI key actions (`Shift+Tab`, `Ctrl+O`, `Alt+[/]`, `Alt+Y`, `Alt+1..5`, `PgUp/PgDn`). */
  handleUiAction(effect = {}) {
    const allPtrIds = [
      ...this.state.ptrs.map((p) => p.id),
      ...this.state.transcript.map((m) => m.ptr?.id),
      ...this.state.busThreads.map((b) => b.ptr?.id),
    ].filter(Boolean);
    const uniquePtrs = [...new Set(allPtrIds)];

    if (effect.action === 'cycle-drawer') {
      this.state.drawerMode = this.state.drawerMode === 'open' ? 'closed' : 'open';
    } else if (effect.action === 'toggle-pointer') {
      const targetId = this.state.focusedPtrId && uniquePtrs.includes(this.state.focusedPtrId)
        ? this.state.focusedPtrId
        : uniquePtrs.at(-1);
      if (targetId) {
        this.state.focusedPtrId = targetId;
        const idx = this.state.expandedPtrs.indexOf(targetId);
        if (idx >= 0) this.state.expandedPtrs.splice(idx, 1);
        else this.state.expandedPtrs.push(targetId);
      }
    } else if (effect.action === 'focus-pointer' && uniquePtrs.length > 0) {
      const cur = Math.max(0, uniquePtrs.indexOf(this.state.focusedPtrId));
      const next = (cur + (effect.delta || 1) + uniquePtrs.length) % uniquePtrs.length;
      this.state.focusedPtrId = uniquePtrs[next];
      this.state.hint = `ptr:${uniquePtrs[next].slice(0, 8)} focused (^O expand, Alt+Y cite)`;
    } else if (effect.action === 'cite-pointer') {
      const targetId = this.state.focusedPtrId || uniquePtrs.at(-1);
      if (targetId) return { insert: `⟦ptr:${targetId.slice(0, 8)}⟧` };
    } else if (effect.action === 'filter' && effect.value) {
      this.state.filter = effect.value;
      this.state.scrollOffset = 0;
    } else if (effect.action === 'scroll') {
      this.state.scrollOffset = Math.max(0, (this.state.scrollOffset || 0) + (effect.delta || 0));
    }
    this.emit();
    return null;
  }

  pinTurnArtifact(body, meta = {}) {
    if (!this.pointerMode) return null;
    try {
      const envObj = pinEnvelope({ body: String(body ?? ''), ...meta }, { env: this.env });
      const chip = {
        id: envObj.ptr_id,
        bytes: envObj.byte_len,
        lines: envObj.line_count,
        raw: String(body ?? ''),
        verified: true,
      };
      this.state.ptrs.push(chip);
      this.state.focusedPtrId = chip.id;
      return chip;
    } catch {
      return null;
    }
  }

  markPtrTampered(ptrId) {
    for (const p of this.state.ptrs) if (p.id === ptrId || p.id.startsWith(ptrId)) p.verified = false;
    for (const m of this.state.transcript) if (m.ptr && (m.ptr.id === ptrId || m.ptr.id.startsWith(ptrId))) m.ptr.verified = false;
    for (const b of this.state.busThreads) if (b.ptr && (b.ptr.id === ptrId || b.ptr.id.startsWith(ptrId))) b.ptr.verified = false;
  }

  resolvePoolOutputChip(rawOut, target) {
    if (!rawOut) return null;
    if (typeof rawOut === 'string') {
      const id = cleanHex(rawOut);
      const envObj = inspectPtr(id, { env: this.env });
      const raw = rawBytes(id, { env: this.env }).toString('utf8');
      return { id: envObj.ptr_id, bytes: envObj.byte_len, lines: envObj.line_count, raw, verified: true };
    }
    if (typeof rawOut === 'object' && rawOut.path) {
      const buf = readFileSync(rawOut.path);
      const envObj = pinEnvelope({
        body: buf,
        kind: 'worker_return',
        from: { actor: 'worker', id: target },
        to: { actor: 'user', id: 'tui' },
      }, { env: this.env });
      return { id: envObj.ptr_id, bytes: envObj.byte_len, lines: envObj.line_count, raw: buf.toString('utf8'), verified: true };
    }
    return null;
  }

  async runPoolDispatch(parsed) {
    const displayTarget = parsed.target;
    const routedTarget = normalizePoolTarget(displayTarget);
    if (!parsed.body || parsed.body.trim() === '') {
      this.state.transcript.push({ role: 'system', text: `error: usage: @${displayTarget} <message>` });
      this.emit();
      return;
    }
    const friendly = friendlyWorkerLabel(routedTarget, displayTarget);
    const isAsyncInbox = routedTarget === 'claude:orch'
      || routedTarget === 'agy'
      || routedTarget.startsWith('agy:interactive')
      || routedTarget.startsWith('codex-app');
    this.state.transcript.push({ role: 'user', text: `@${displayTarget} ${parsed.body}` });
    const entry = {
      role: 'worker',
      workerId: displayTarget,
      state: 'active',
      text: isAsyncInbox ? `sending to ${friendly}…` : `running on ${friendly}…`,
    };
    this.state.transcript.push(entry);
    this.emit();

    const res = await dispatchPoolTarget({
      ...parsed,
      target: routedTarget,
      env: this.env,
    });

    if (res.ok === false) {
      entry.state = 'error';
      entry.text = `error: ${res.error || res.status || 'dispatch failed'}`;
      this.emit();
      return;
    }

    if (isAsyncInbox && !res.summary) {
      let inChip = null;
      try {
        inChip = this.resolvePoolOutputChip(res.input_ptr, displayTarget);
        if (inChip) inChip.quiet = true;
      } catch {
        inChip = null;
      }
      if (inChip) {
        this.state.ptrs.push(inChip);
        this.state.focusedPtrId = inChip.id;
        entry.ptr = inChip;
      }
      entry.state = 'idle';
      entry.text = `sent to ${friendly} — reply will appear here when posted`;
      this.emit();
      return;
    }

    let chip = null;
    try {
      chip = this.resolvePoolOutputChip(res.output_ptr, displayTarget);
      if (chip) chip.quiet = true;
    } catch {
      chip = null;
    }
    if (chip) {
      this.state.ptrs.push(chip);
      this.state.focusedPtrId = chip.id;
      entry.ptr = chip;
    }

    let summaryText = res.summary || '';
    if (!summaryText && chip && typeof this.source?.digestReturn === 'function' && this.env.AESOP_QWEN_DIRECT !== '1') {
      try {
        const d = await this.source.digestReturn(chip.id, { direct: false });
        if (d && typeof d.text === 'string' && d.text.trim() !== '') summaryText = d.text.trim();
      } catch { /* fallback to clean raw excerpt below */ }
    }
    if (!summaryText && res.status === 'staggered') {
      summaryText = `queued in stagger slot (${Math.ceil((res.cooldown_ms || 0) / 1000)}s cooldown)`;
    }
    if (!summaryText && chip) {
      const cleanLines = chip.raw.split(/\r?\n/).map((l) => l.trim()).filter(Boolean);
      summaryText = cleanLines.slice(0, 2).join(' · ') || `completed (${chip.bytes}B, ${chip.lines} ln)`;
    }
    if (!summaryText) summaryText = `completed (${res.status || 'ok'})`;

    entry.state = res.status === 'staggered' ? 'staggering' : 'idle';
    entry.text = summaryText;
    this.emit();
  }

  async submit(line, chunks) {
    const text = String(line ?? '');
    if (chunks === undefined) {
      const mention = parseTargetMention(text.trim());
      if (mention) {
        await this.runPoolDispatch(mention);
        return;
      }
    }
    const cmd = chunks === undefined ? parseSlash(text) : null;
    if (cmd !== null) {
      await this.runCommand(cmd);
      this.emit();
      return;
    }
    if (text.trim() === '') return;
    await this.runTurn(text, chunks ?? this.source(text));
  }

  async runCommand(cmd) {
    if (cmd.error) {
      this.state.transcript.push({ role: 'system', text: cmd.error });
    } else if (cmd.command === 'help') {
      for (const text of HELP_LINES) this.state.transcript.push({ role: 'system', text });
    } else if (cmd.command === 'workers' || cmd.command === 'roster' || cmd.command === 'pool') {
      this.state.drawerMode = 'open';
      this.state.transcript.push({
        role: 'system',
        text: `Swarm Roster open: ${this.state.workers.length} tracked surfaces (Qwen · Codex App · Headless Codex · Agy · Claude)`,
      });
    } else if (cmd.command === 'bus') {
      this.state.filter = cmd.arg === 'all' ? 'all' : 'bus';
      this.state.scrollOffset = 0;
    } else if (cmd.command === 'filter') {
      const allowed = new Set(['all', 'chat', 'bus', 'workers', 'ptrs']);
      const mode = String(cmd.arg || 'all').trim().toLowerCase();
      if (!allowed.has(mode)) this.state.transcript.push({ role: 'system', text: 'usage: /filter all|chat|bus|workers|ptrs' });
      else { this.state.filter = mode; this.state.scrollOffset = 0; }
    } else if (cmd.command === 'ptrs') {
      if (this.state.ptrs.length === 0) {
        this.state.transcript.push({ role: 'system', text: 'ptrs: no CAS pointers pinned in this session yet' });
      } else {
        for (const p of this.state.ptrs) {
          this.state.transcript.push({
            role: 'system',
            text: `ptr:${p.id.slice(0, 8)} · ${p.bytes}B · ${p.lines} ln · ${p.verified === false ? 'sha256:bad' : 'sha256:ok'}`,
          });
        }
      }
    } else if (cmd.command === 'open' || cmd.command === 'ptr' || cmd.command === 'raw') {
      const prefix = cleanHex(cmd.arg || this.state.focusedPtrId || '');
      if (!prefix) {
        this.state.transcript.push({ role: 'system', text: `usage: /${cmd.command} <ptr_prefix>` });
        return;
      }
      let fullId = prefix;
      try {
        const known = this.state.ptrs.map((p) => p.id);
        fullId = known.length > 0 ? resolveShortPtr(prefix, known, { env: this.env }) : resolveShortPtr(prefix, null, { env: this.env });
        const envObj = inspectPtr(fullId, { env: this.env });
        const raw = rawBytes(fullId, { env: this.env }).toString('utf8');
        this.state.focusedPtrId = fullId;
        if (!this.state.expandedPtrs.includes(fullId)) this.state.expandedPtrs.push(fullId);
        if (cmd.command === 'raw') {
          this.state.transcript.push({
            role: 'tool',
            text: raw,
            ptr: { id: fullId, bytes: envObj.byte_len, lines: envObj.line_count, raw, verified: true },
          });
        } else {
          this.state.transcript.push({
            role: 'system',
            text: `opened ptr:${fullId.slice(0, 8)} (${envObj.byte_len}B, ${envObj.line_count} ln, sha256 verified)`,
          });
        }
      } catch (err) {
        if (err instanceof CasIntegrityError || /sha256 mismatch|missing CAS|symlink/i.test(err?.message || '')) {
          this.markPtrTampered(fullId);
          this.state.transcript.push({ role: 'system', text: `error: cas: ${err.message}` });
        } else {
          this.state.transcript.push({ role: 'system', text: `error: ${err?.message || err}` });
        }
      }
    } else if (cmd.command === 'dispatch') {
      const mention = parseTargetMention(`@${cmd.arg || ''}`);
      if (!mention) this.state.transcript.push({ role: 'system', text: 'error: usage: /dispatch <worker_id> <message>' });
      else await this.runPoolDispatch(mention);
    } else if (cmd.command === 'approve' || cmd.command === 'deny') {
      const id = String(cmd.arg || '').trim();
      if (!/^int-[a-z0-9]{6,24}$/.test(id)) {
        this.state.transcript.push({ role: 'system', text: `error: usage: /${cmd.command} <int-id>` });
        return;
      }
      const stateRoot = this.env.AESOP_STATE_ROOT || join(process.cwd(), 'state');
      try {
        const dec = await runChatBridge([cmd.command, '--id', id, '--state-root', stateRoot], { env: this.env });
        if (!dec.ok) {
          this.state.transcript.push({ role: 'system', text: `error: ${dec.error || 'decision refused'}` });
          return;
        }
        if (cmd.command === 'approve') {
          const ex = await runChatBridge(['exec', '--id', id, '--state-root', stateRoot], { env: this.env });
          this.state.transcript.push({ role: 'system', text: ex.reply || (ex.ok ? `approved ${id}` : `error: ${ex.reason}`) });
        } else {
          this.state.transcript.push({ role: 'system', text: `denied ${id}` });
        }
      } catch (err) {
        this.state.transcript.push({ role: 'system', text: `error: ${err?.message || err}` });
      }
    } else if (cmd.command === 'model') {
      if (this.hooks.setModel) {
        const error = await this.hooks.setModel(cmd.arg);
        if (error) this.state.transcript.push({ role: 'system', text: error });
      } else {
        this.setModel(cmd.arg);
      }
    } else if (cmd.command === 'models') {
      const lines = this.hooks.listModels ? await this.hooks.listModels() : ['models: harness backend not enabled (AESOP_CHAT_BACKEND=harness)'];
      for (const text of lines) this.state.transcript.push({ role: 'system', text });
    } else if (cmd.command === 'detect') {
      const lines = this.hooks.detect ? await this.hooks.detect() : ['detect: harness backend not enabled (AESOP_CHAT_BACKEND=harness)'];
      for (const text of lines) this.state.transcript.push({ role: 'system', text });
    } else if (cmd.command === 'clear') {
      this.state.transcript = [];
      this.state.scrollOffset = 0;
    } else if (cmd.command === 'auth') {
      const lines = this.hooks.auth
        ? this.hooks.auth()
        : ['auth: no credentials are configured in this build; no network call is made'];
      for (const text of lines) this.state.transcript.push({ role: 'system', text });
    } else if (cmd.command === 'exit' || cmd.command === 'quit') {
      this.state.exit = true;
    }
  }

  setModel(arg) {
    const slash = arg.indexOf('/');
    if (slash > 0) {
      this.state.status.provider = arg.slice(0, slash);
      this.state.status.model = arg.slice(slash + 1);
    } else {
      this.state.status.model = arg;
    }
  }

  setUsage(usage) {
    this.state.turnUsage = usage;
  }

  refreshTokens(chars) {
    const u = this.state.turnUsage;
    const turn = u
      ? { n: u.total, est: false }
      : chars === 0
        ? { n: 0, est: false }
        : { n: Math.ceil(chars / 4), est: true };
    this.state.status.tokens = this.committedTokens + turn.n;
    this.state.status.tokensEstimated = this.committedEstimated || turn.est;
    if (u && typeof u.cost === 'number') {
      this.state.status.cost = (this.committedCost ?? 0) + u.cost;
    }
  }

  async runTurn(text, chunks) {
    const inChip = this.pinTurnArtifact(text, {
      kind: 'chat_turn',
      from: { actor: 'user', id: 'you' },
      to: { actor: 'model', id: this.state.status.model || 'qwen' },
    });
    const userMsg = { role: 'user', text, ...(inChip && inChip.bytes > 512 ? { ptr: inChip } : {}) };
    const reply = { role: 'assistant', text: '', streaming: true };
    this.state.transcript.push(userMsg, reply);
    this.state.mode = 'streaming';
    this.state.hint = null;
    this.state.turnUsage = null;
    const started = Date.now();
    let chars = 0;
    const ticker = setInterval(() => {
      this.state.status.spinnerTick += 1;
      this.state.status.elapsedMs = Date.now() - started;
      this.emit();
    }, SPINNER_INTERVAL_MS);
    ticker.unref?.();
    this.emit();
    try {
      for await (const chunk of chunks) {
        const piece = String(chunk);
        reply.text += piece;
        chars += piece.length;
        this.refreshTokens(chars);
        this.state.status.elapsedMs = Date.now() - started;
        this.emit();
      }
    } catch (err) {
      this.state.transcript.push({ role: 'system', text: `stream error: ${err.message}` });
    } finally {
      clearInterval(ticker);
      reply.streaming = false;
      this.state.mode = 'idle';
      if (chars === 0 && reply.text === '') {
        const idx = this.state.transcript.indexOf(reply);
        if (idx !== -1) this.state.transcript.splice(idx, 1);
      } else if (reply.text !== '') {
        const outChip = this.pinTurnArtifact(reply.text, {
          kind: 'model_reply',
          in_reply_to_ptr: inChip?.id ?? null,
          from: { actor: 'model', id: this.state.status.model || 'qwen' },
          to: { actor: 'user', id: 'you' },
        });
        if (outChip) reply.ptr = outChip;
      }
      this.state.status.elapsedMs = Date.now() - started;
      this.refreshTokens(chars);
      this.committedTokens = this.state.status.tokens;
      this.committedEstimated = this.state.status.tokensEstimated;
      this.committedCost = this.state.status.cost;
      this.state.turnUsage = null;
    }
    this.emit();
  }
}
