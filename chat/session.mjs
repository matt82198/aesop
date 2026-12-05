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

import { readFile } from 'node:fs/promises';
import { homedir } from 'node:os';
import { join } from 'node:path';
import { Readable, Writable } from 'node:stream';
import { StringDecoder } from 'node:string_decoder';
import { stripVTControlCharacters } from 'node:util';
import { renderFrame } from './render.mjs';
import { parseSlash } from './input.mjs';
import { runPipe } from '../stdio/pipe.mjs';

const HELP_LINES = [
  'Slash commands:',
  '  /help                  list these commands',
  '  /status [all]          show the status board (first 40 rows, or all)',
  '  /codex <task>          Codex CLI task in a visible window; start and end shown in the feed',
  '  /codex-app <msg>       send one message to the Codex app thread from peers config',
  '  /agy <msg>             send one printable ASCII line to the agy CLI pid from peers config',
  '  /peers                 peers config and the last status per peer',
  '  /approvals             list pending agy approval requests across all sessions',
  '  /approve [#|id]        approve a pending agy approval request',
  '  /deny [#|id] [reason]  deny a pending agy approval request',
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

async function readStatusBoard(env, showAll) {
  const file = env.AESOP_STATUS_FILE || join(env.HOME || env.USERPROFILE || homedir(), 'conductor3', 'state', 'STATUS.md');
  let text;
  try {
    text = await readFile(file, 'utf8');
  } catch (error) {
    return `Status board ${error.code === 'ENOENT' ? 'missing' : 'unreadable'}. ${file}`;
  }

  const [header, separator, ...rows] = stripVTControlCharacters(text).trim().split(/\r?\n/).filter((line) => line.trim());
  if (!rows.length) return `Status board empty. ${file}`;
  const statusColumn = header.split('|').findIndex((cell) => cell.trim().toLowerCase() === 'status');
  const active = [];
  const done = [];
  for (const row of rows) {
    // Ignore Markdown-escaped pipes and backslashes when locating the cell, but display the original row.
    const status = row.replace(/\\[\\|]/g, '').split('|')[statusColumn]?.trim();
    if (status === 'DONE') done.push(row);
    else active.push(row);
  }
  const ordered = [...active, ...done];
  const visible = showAll ? ordered : ordered.slice(0, 40);
  const omitted = rows.length - visible.length;
  return [header, separator, ...visible, `${omitted} ${omitted === 1 ? 'row' : 'rows'} omitted. ${file}`].join('\n');
}

/**
 * Default backend: runs the stdio pipe runtime in raw passthrough mode for one turn. The turn text
 * is the pipe's stdin (or `opts.stdin` when injected) and the reply is the pipe's stdout bytes.
 * Each stdout write is decoded (UTF-8 kept whole across writes) and yielded as it arrives, so the
 * renderer sees the first chunk before the backend closes stdin. No network call.
 * A non-zero pipe exit throws after the chunks yielded so far, which the caller renders as a stream error.
 * @param {string} line
 * @param {{stdin?: NodeJS.ReadableStream}} [opts] `stdin` injects the pipe's input stream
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
  /**
   * @param {{columns?: number, rows?: number, color?: boolean, unicode?: boolean,
   *          env?: object, status?: object, onFrame?: (frame: string) => void,
   *          source?: (line: string) => AsyncIterable<string>|Iterable<string>}} [opts]
   *   `source` is the default backend for plain turns (default: pipeSource).
   */
  constructor({
    columns = 80,
    rows = 24,
    color = false,
    unicode = false,
    status = {},
    onFrame = () => {},
    source = pipeSource,
    env = process.env,
    hooks = {},
  } = {}) {
    this.opts = { columns, rows, color, unicode };
    this.env = env;
    this.onFrame = onFrame;
    this.source = source;
    // Optional registry hooks (harness mode): setModel(arg) -> error text or null; listModels() -> lines.
    this.hooks = hooks;
    // Committed totals from finished turns (see refreshTokens).
    this.committedTokens = 0;
    this.committedEstimated = false;
    this.committedCost = undefined;
    this.state = {
      transcript: [],
      pendingApprovals: [],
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

  /**
   * Records a new terminal size. The next emitted frame uses it; resize itself emits nothing,
   * so the caller re-renders (cli.mjs does this on the stdout resize event).
   * @param {number} columns
   * @param {number} rows
   */
  resize(columns, rows) {
    this.opts.columns = Math.max(1, Math.trunc(columns) || 1);
    this.opts.rows = Math.max(1, Math.trunc(rows) || 1);
  }

  /**
   * Copies the line-editor buffer and cursor into the session state, then emits a frame.
   * @param {{inputBuffer: string, cursor: number}} input
   */
  setInput(input) {
    this.state.inputBuffer = input.inputBuffer;
    this.state.cursor = input.cursor;
    this.emit();
  }

  /**
   * Updates the list of pending agy approval requests and emits a fresh frame.
   * @param {object[]} list
   */
  setPendingApprovals(list) {
    this.state.pendingApprovals = Array.isArray(list) ? list : [];
    this.emit();
  }

  /**
   * Sets or clears the one-line hint shown above the status bar, then emits a frame.
   * @param {string|null} text
   */
  setHint(text) {
    this.state.hint = text ?? null;
    this.emit();
  }

  /**
   * Submits one line. Slash commands run locally; anything else is a turn whose reply streams
   * from `chunks` (default: this.source, which is the pipe runtime).
   * @param {string} line
   * @param {AsyncIterable<string>|Iterable<string>} [chunks]
   * @returns {Promise<void>}
   */
  async submit(line, chunks) {
    const text = String(line ?? '');
    // A turn with an injected chunk (a harness route turn such as `/code ...`) is never a slash command.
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
    } else if (cmd.command === 'status') {
      const text = await readStatusBoard(this.env, cmd.arg === 'all');
      this.state.transcript.push({ role: 'system', text });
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
      // Harness mode probes loopback candidates on request only (H-R23); otherwise there is nothing to probe.
      const lines = this.hooks.detect ? await this.hooks.detect() : ['detect: harness backend not enabled (AESOP_CHAT_BACKEND=harness)'];
      for (const text of lines) this.state.transcript.push({ role: 'system', text });
    } else if (cmd.command === 'clear') {
      this.state.transcript = [];
    } else if (cmd.command === 'auth') {
      // Harness mode: one status line per provider, computed offline (H-R24). Otherwise the fixed line.
      const lines = this.hooks.auth
        ? this.hooks.auth()
        : ['auth: no credentials are configured in this build; no network call is made'];
      for (const text of lines) this.state.transcript.push({ role: 'system', text });
    } else if (cmd.command === 'exit' || cmd.command === 'quit') {
      this.state.exit = true;
    }
  }

  /**
   * Sets status.provider and status.model from "provider/model" (or a bare model name, which
   * keeps the current provider). The transcript is never touched.
   * @param {string} arg
   */
  setModel(arg) {
    const slash = arg.indexOf('/');
    if (slash > 0) {
      this.state.status.provider = arg.slice(0, slash);
      this.state.status.model = arg.slice(slash + 1);
    } else {
      this.state.status.model = arg;
    }
  }

  /**
   * Records the provider's usage report for the turn in flight (H-R22). `usage.total` is the token
   * count; `usage.cost` (number or null) adds to the running cost. Without a report the turn is
   * estimated from its reply length (chars/4, shown with a leading ~).
   * @param {{total: number, cost?: number|null}} usage
   */
  setUsage(usage) {
    this.state.turnUsage = usage;
  }

  /**
   * Refreshes the token and cost fields of the status bar from the committed totals plus this turn.
   * @param {number} chars reply characters so far in this turn
   */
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
    const reply = { role: 'assistant', text: '', streaming: true };
    this.state.transcript.push({ role: 'user', text }, reply);
    this.state.mode = 'streaming';
    this.state.hint = null;
    this.state.turnUsage = null;
    const started = Date.now();
    let chars = 0;
    // The spinner and elapsed counter tick on a timer, so they keep moving while the backend stalls.
    // The timer is unref'd and cleared when the reply finishes, whichever way it ends.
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
      if (chars === 0 && reply.text === '') {
        const idx = this.state.transcript.indexOf(reply);
        if (idx !== -1) this.state.transcript.splice(idx, 1);
      }
      this.state.mode = 'idle';
      this.state.status.elapsedMs = Date.now() - started;
      this.refreshTokens(chars);
      // Commit this turn's tokens and cost so the next turn builds on them.
      this.committedTokens = this.state.status.tokens;
      this.committedEstimated = this.state.status.tokensEstimated;
      this.committedCost = this.state.status.cost;
      this.state.turnUsage = null;
    }
    this.emit();
  }
}
