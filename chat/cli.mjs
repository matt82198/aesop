/**
 * Entry for the `aesop chat` verb: runChat({argv, stdin, stdout, stderr, env}) -> exit code.
 *
 * Node stdlib only; never imports ui/.
 *
 * @module chat/cli
 */

import { existsSync, mkdirSync, readFileSync, renameSync, rmSync, writeFileSync } from 'node:fs';
import os from 'node:os';
import { dirname, join } from 'node:path';
import readline from 'node:readline';
import { detectMode } from '../stdio/tty.mjs';
import { applyFeedEvent, feedPath, lastJobs, tailFeed } from './activity_feed.mjs';
import { orchestratorSource } from './backends/orchestrator_source.mjs';
import { driverSource } from './driver_source.mjs';
import { createFleetClient } from './fleet_client.mjs';
import { applyDefaultProvider, authLines, detectLines, harnessSource, listModelLines, loadRegistry, matchRoute, probeProvider, resolveSelection } from './harness.mjs';
import { PASTE_IDLE_MS, SLASH_COMMANDS, applyKey, createInputState, parseSlash } from './input.mjs';
import { PEER_COMMANDS, parseTargetMention, runPeerCommand, useReceiptLine } from './peer_bus.mjs';
import { resolveColor, resolveUnicode } from './render.mjs';
import { Session, pipeSource } from './session.mjs';
import { renderPatch, resolveSyncOutput } from './viewport.mjs';

const BACKEND_VALUES = new Set(['pipe', 'orchestrator', 'harness', 'driver']);
const HISTORY_FILE_LIMIT = 500;
const PASTE_ON = '\x1b[?2004h';
const PASTE_OFF = '\x1b[?2004l';

function selectionFile(settings) {
  return join(settings.AESOP_STATE_ROOT || join(os.homedir(), '.aesop'), 'chat-selection.json');
}
function loadSelection(file, registry) {
  try {
    const parsed = JSON.parse(readFileSync(file, 'utf8'));
    if (typeof parsed?.provider !== 'string' || typeof parsed?.model !== 'string') return null;
    const picked = resolveSelection(registry, `${parsed.provider}/${parsed.model}`);
    return picked.error ? null : { provider: picked.provider, model: picked.model };
  } catch {
    return null;
  }
}
function saveSelection(file, selection) {
  const tmp = `${file}.${process.pid}.tmp`;
  try {
    mkdirSync(dirname(file), { recursive: true });
    writeFileSync(tmp, `${JSON.stringify({ provider: selection.provider, model: selection.model })}\n`, 'utf8');
    renameSync(tmp, file);
  } catch {
    try { rmSync(tmp, { force: true }); } catch { /* best effort */ }
  }
}

function loadHistory(file) {
  if (!file) return [];
  try {
    const parsed = JSON.parse(readFileSync(file, 'utf8'));
    return Array.isArray(parsed) ? parsed.filter((l) => typeof l === 'string').slice(-HISTORY_FILE_LIMIT) : [];
  } catch {
    return [];
  }
}
function readHistoryForSave(file) {
  let text;
  try {
    text = readFileSync(file, 'utf8');
  } catch (err) {
    if (err && err.code === 'ENOENT') return [];
    throw err;
  }
  try {
    const parsed = JSON.parse(text);
    return Array.isArray(parsed) ? parsed.filter((l) => typeof l === 'string').slice(-HISTORY_FILE_LIMIT) : [];
  } catch {
    return [];
  }
}
function saveHistory(file, line) {
  if (!file) return null;
  const tmp = `${file}.${process.pid}.tmp`;
  try {
    mkdirSync(dirname(file), { recursive: true });
    const merged = readHistoryForSave(file);
    if (merged[merged.length - 1] !== line) merged.push(line);
    writeFileSync(tmp, `${JSON.stringify(merged.slice(-HISTORY_FILE_LIMIT), null, 2)}\n`, 'utf8');
    renameSync(tmp, file);
    return null;
  } catch (err) {
    try { rmSync(tmp, { force: true }); } catch { /* best effort */ }
    return (err && err.code) || 'unknown error';
  }
}

const HELP_TEXT = [
  'aesop chat - interactive chat TUI (needs a terminal on stdin and stdout)',
  '',
  'Slash commands:',
  '  /help                  list these commands',
  '  /workers, /roster      open Swarm Roster & Inspector (Shift+Tab / Alt+W)',
  '  /dispatch <id> <msg>   uniform mem-pointer dispatch to any pool worker (@<id> <msg>)',
  '  /bus [all]             filter stream to Cross-LLM interactions (Alt+1..5)',
  '  /ptrs, /open, /raw     inspect lossless SHA-256 CAS mem pointers (Ctrl+O)',
  '  /approve <id>, /deny   approve or deny a gated orchestrator intent',
  '  /model <prov>/<model>  switch provider and model (transcript is kept)',
  '  /models                list configured providers and models',
  '  /auth                  show credential status (no network call)',
  '  /detect                probe loopback candidates only, on request',
  '  /clear                 clear the transcript',
  '  /feed on|off|<N>       show background `aesop ask` jobs (N: replay the last N jobs)',
  '  /codex <task>          Codex CLI task in a visible window; start and end shown in the feed',
  '  /codex-app <msg>       send one message to the Codex app thread from peers config',
  '  /agy <msg>             send one printable ASCII line to the agy CLI pid from peers config',
  '  /use <kind> <task>     request a roster worker kind from the orchestrator inbox (sender "matt" is an unverified label)',
  '  /peers                 worker roster, peer-bus commands, peers config, and last peer status',
  '  /exit, /quit           leave chat (ctrl-c twice also quits)',
  '',
  'Keys: enter submits; end a line with a backslash then enter to continue it;',
  'up/down walk history; ctrl-u clears the line; ctrl-c once shows a hint, twice quits;',
  'ctrl-o expands pointers; shift+tab toggles pool roster; alt+1..5 filters stream.',
  '',
  'Options: --no-color disables color (NO_COLOR also does).',
].join('\n');

function toKey(str, key) {
  if (key && typeof key === 'object') return key;
  const seq = typeof str === 'string' ? str : '';
  return { name: seq, ctrl: false, meta: false, sequence: seq };
}

function livePopupFor(input, workers) {
  const buf = input.inputBuffer ?? '';
  const cur = input.cursor ?? buf.length;
  const head = buf.slice(0, cur);
  const at = /(?:^|\s)@([^\s@]*)$/.exec(head);
  if (at) {
    const prefix = at[1];
    const items = (workers ?? []).map((w) => `@${w.id}`).filter((id) => id.startsWith(`@${prefix}`));
    return items.length > 0 ? { trigger: '@', prefix, items, index: 0 } : null;
  }
  if (buf.startsWith('/') && buf.length > 1 && !/\s/.test(buf) && cur === buf.length) {
    const prefix = buf.slice(1);
    const items = SLASH_COMMANDS.filter((c) => c.startsWith(prefix)).map((c) => `/${c}`);
    return items.length > 0 ? { trigger: '/', prefix, items, index: 0 } : null;
  }
  return null;
}

export async function runChat({
  argv = [],
  stdin = process.stdin,
  stdout = process.stdout,
  stderr = process.stderr,
  env = process.env,
  source,
} = {}) {
  if (argv.includes('--help') || argv.includes('-h')) {
    stdout.write(`${HELP_TEXT}\n`);
    return 0;
  }
  const unknown = argv.find((arg) => arg.startsWith('-') && arg !== '--no-color');
  if (unknown !== undefined) {
    stderr.write(`aesop chat: unknown option ${unknown} (try aesop chat --help)\n`);
    return 2;
  }
  if (detectMode({ stdin, stdout }) !== 'interactive') {
    stderr.write('aesop chat needs an interactive terminal; use `aesop pipe` for piped streams\n');
    return 2;
  }
  return runInteractive({ argv, stdin, stdout, env, source });
}

export function shouldEnterChat({ interactive, args = [], env = {} } = {}) {
  if (interactive !== true) return false;
  return args.includes('--chat-default') || env.AESOP_DEFAULT === 'chat';
}

function runInteractive({ argv, stdin, stdout, env, source }) {
  const historyFile = env.AESOP_CHAT_HISTORY || join(os.homedir(), '.aesop', 'chat-history.json');
  const history = loadHistory(historyFile);
  let drawnLines = null;
  let justResized = false;

  const backendValue = env.AESOP_CHAT_BACKEND;
  const badBackend = backendValue !== undefined && backendValue !== '' && !BACKEND_VALUES.has(backendValue);
  const orchestrator = !source && backendValue === 'orchestrator';
  const driver = !source && backendValue === 'driver';
  const implicitHarness = !source && (backendValue === undefined || backendValue === '' || driver);
  const harness = backendValue === 'harness' || implicitHarness;

  let configPath = env.AESOP_CHAT_CONFIG;
  if (!configPath && implicitHarness) {
    const local = join(process.cwd(), 'aesop.config.json');
    if (existsSync(local)) configPath = local;
  }
  const registry = harness ? loadRegistry(configPath) : null;
  const defaulted = implicitHarness ? applyDefaultProvider(registry) : false;
  const stateFile = selectionFile(env);
  const selection = registry ? (loadSelection(stateFile, registry) ?? registry.defaultSelection) : null;
  const status = { cwd: process.cwd() };
  if (harness) Object.assign(status, { provider: selection ? selection.provider : null, model: selection ? selection.model : null });
  else if (orchestrator) Object.assign(status, { provider: 'aesop', model: 'orchestrator' });

  const backend = { source: source ?? pipeSource };
  if (badBackend) {
    backend.source = async function* () { /* no backend for an unknown value */ };
  }

  const hooks = harness
    ? {
      setModel: (arg) => {
        const picked = resolveSelection(registry, arg);
        if (picked.error) return picked.error;
        session.state.status.provider = picked.provider;
        session.state.status.model = picked.model;
        if (registry) saveSelection(stateFile, picked);
        return null;
      },
      listModels: () => listModelLines(registry, env),
      auth: () => authLines(registry, env),
      detect: () => detectLines(registry, env),
    }
    : {};

  let restored = false;
  const color = resolveColor({ env, argv, isTTY: true });
  const unicode = resolveUnicode({ env });
  const chrome = env.AESOP_TUI_CHROME === 'classic' ? 'classic' : 'claude-agy';
  const hideHwCursor = stdout === process.stdout && stdin === process.stdin && color && chrome === 'claude-agy';
  const syncOutput = resolveSyncOutput({ env, color }) || (hideHwCursor && env.AESOP_SYNC_OUTPUT !== '0');
  const pointerMode = env.AESOP_CHAT_POINTERS !== '0';

  const session = new Session({
    columns: stdout.columns || 80,
    rows: stdout.rows || 24,
    color,
    unicode,
    chrome,
    pointerMode,
    env,
    status,
    hooks,
    onFrame: (frame) => {
      if (restored) return;
      const cols = stdout.columns || 80;
      if (drawnLines === null && !syncOutput) {
        drawnLines = frame.split('\n');
        stdout.write(`\r\x1b[J${frame}`);
        return;
      }
      const res = renderPatch(drawnLines, frame, { columns: cols, syncOutput, resized: justResized });
      justResized = false;
      drawnLines = res.lines;
      if (res.patch !== '') stdout.write(res.patch);
    },
  });

  if (badBackend) {
    session.state.transcript.push({ role: 'system', text: `error: AESOP_CHAT_BACKEND: unknown value "${backendValue}" (use pipe, orchestrator, harness or driver)` });
  }
  if (orchestrator) {
    backend.source = orchestratorSource({
      env,
      notify: (text) => session.state.transcript.push({ role: 'system', text }),
    });
  }
  if (harness) {
    const notify = (text) => session.state.transcript.push({ role: 'system', text });
    const flash = (text) => { session.setHint(text); session.setHint(null); };
    backend.source = (driver ? driverSource : harnessSource)(registry, () => ({ provider: session.state.status.provider, model: session.state.status.model }), env, {
      notify,
      flash,
      usage: (u) => session.setUsage(u),
    });
    session.source = backend.source;
    for (const text of registry.notices) session.state.transcript.push({ role: 'system', text });
    if (defaulted) {
      const entry = registry.providers.get('ollama');
      probeProvider(entry, env, 1500).then((probeStatus) => {
        if (restored || probeStatus === 'reachable') return;
        notify('error: ollama: connect: cannot reach ollama at http://127.0.0.1:11434 — is it running?');
        session.emit();
      }).catch(() => {});
    }
    if (!selection) session.state.transcript.push({ role: 'system', text: 'no provider configured (see /help)' });
  }

  return new Promise((resolve) => {
    let input = { ...createInputState(), history, historyIndex: history.length };
    let chain = Promise.resolve();

    // Live 6-surface Fleet Presence + Cross-LLM Bus sidecar poller (driver/fleet_probe.py --serve).
    const enableFleetProbe = env.AESOP_FLEET_PROBE === '1'
      || (env.AESOP_FLEET_PROBE !== '0' && stdout === process.stdout && stdin === process.stdin && !source && backendValue !== 'pipe');
    let fleetClient = null;
    let fleetTimer = null;
    if (enableFleetProbe) {
      fleetClient = createFleetClient({ env });
      const pollOnce = () => {
        if (restored || !fleetClient) return;
        fleetClient.poll().then((snap) => {
          if (!restored && snap) session.setFleetSnapshot(snap);
        }).catch(() => {});
      };
      pollOnce();
      fleetTimer = setInterval(pollOnce, 1500);
      fleetTimer.unref?.();
    }
    const stopFleet = () => {
      if (fleetTimer) { clearInterval(fleetTimer); fleetTimer = null; }
      if (fleetClient) { const fc = fleetClient; fleetClient = null; fc.close().catch(() => {}); }
    };

    const feedFile = feedPath(env);
    const feedJobs = new Map();
    let feedOn = true;
    let peerTick = null;
    const runningPeers = () => session.state.transcript.filter((m) => m.kind === 'peer' && (m.status === null || m.status === undefined));
    const stopPeerTick = () => { if (peerTick) { clearInterval(peerTick); peerTick = null; } };
    const ensurePeerTick = () => {
      if (peerTick) return;
      peerTick = setInterval(() => {
        const running = runningPeers();
        if (running.length === 0) { stopPeerTick(); return; }
        const now = Date.now();
        for (const m of running) m.runningMs = now - m.startedAt;
        session.emit();
      }, 1000);
      peerTick.unref?.();
    };
    const feedEvent = (ev) => {
      if (chrome === 'claude-agy' && ev.via === 'worker_pool') return;
      if (!feedOn && ev.kind !== 'peer') return;
      if (applyFeedEvent(feedJobs, session.state.transcript, ev)) session.emit();
      if (ev.kind === 'peer') ensurePeerTick();
    };
    let feedTail = tailFeed({ file: feedFile, onEvent: feedEvent });
    const stopFeed = () => { stopPeerTick(); if (feedTail) { feedTail.stop(); feedTail = null; } };

    const peerCommand = (slash) => {
      const notifyPeer = (text) => { session.state.transcript.push({ role: 'system', text }); session.emit(); };
      // /use writes a request line and launches nothing, so its screen text is the plain receipt built from
      // the result (what was written, where, and that no worker started), never a feed row.
      runPeerCommand({ command: slash.command, arg: slash.arg ?? '', env, notify: notifyPeer })
        .then((res) => { if (slash.command === 'use' && res) notifyPeer(useReceiptLine(res)); })
        .catch((err) => notifyPeer(`error: ${err && err.message ? err.message : err}`));
    };
    const feedCommand = (arg) => {
      const sys = (text) => session.state.transcript.push({ role: 'system', text });
      if (arg === 'off') { feedOn = false; sys('activity feed off (/feed on to resume)'); }
      else if (arg === 'on') { feedOn = true; sys('activity feed on'); }
      else if (/^\d+$/.test(arg ?? '')) {
        const events = lastJobs(feedFile, Number(arg));
        const shown = new Map();
        for (const ev of events) applyFeedEvent(shown, session.state.transcript, ev);
        for (const [id, entry] of shown) feedJobs.set(id, entry);
        if (shown.size === 0) sys('activity feed: no jobs recorded');
      } else sys(`activity feed is ${feedOn ? 'on' : 'off'}; usage: /feed on|off|<N>`);
      session.emit();
    };

    let pasteFlushTimer = null;
    const clearPasteFlush = () => {
      if (pasteFlushTimer !== null) {
        clearTimeout(pasteFlushTimer);
        pasteFlushTimer = null;
      }
    };
    const restoreTerminal = () => {
      if (restored) return;
      restored = true;
      try { backend.source.close?.(); } catch { /* best effort */ }
      stopFleet();
      stopFeed();
      clearPasteFlush();
      stdin.removeListener('keypress', onKeypress);
      if (typeof stdout.removeListener === 'function') stdout.removeListener('resize', onResize);
      process.removeListener('exit', onProcessExit);
      process.removeListener('SIGTERM', onSigterm);
      process.removeListener('SIGHUP', onSighup);
      process.removeListener('SIGINT', onSigint);
      try {
        stdout.write(hideHwCursor ? `${PASTE_OFF}\x1b[?25h` : PASTE_OFF);
      } catch {
        // Best-effort: a failed PASTE_OFF write never changes the exit code.
      } finally {
        try {
          if (typeof stdin.setRawMode === 'function') stdin.setRawMode(false);
        } catch {
          // Best-effort: a closed or detached terminal never changes the exit code.
        }
      }
    };
    const onProcessExit = () => restoreTerminal();
    const onSignal = (code) => () => {
      restoreTerminal();
      process.exit(code);
    };
    const onSigterm = onSignal(143);
    const onSigupHandler = onSignal(129);
    const onSighup = onSigupHandler;
    const onSigint = onSignal(130);

    const finish = (code) => {
      restoreTerminal();
      stdin.pause();
      resolve(code);
    };

    let turnAbort = null;
    const submit = (line) => {
      const slash = harness && matchRoute(registry, line) ? null : parseSlash(line);
      if (
        slash &&
        !slash.error &&
        (slash.command === 'exit' || slash.command === 'quit') &&
        (turnAbort || session.state.mode === 'streaming')
      ) {
        if (turnAbort) turnAbort.abort();
        session.state.exit = true;
        finish(0);
        return;
      }
      let notice = null;
      if (line.trim() !== '') {
        if (history[history.length - 1] !== line) history.push(line);
        const failure = saveHistory(historyFile, line);
        if (failure) notice = `history not saved: ${failure}`;
      }

      // Uniform @<worker_id> and /dispatch <worker_id> pool dispatches run off the foreground chat queue
      // so background worker tasks never block typing or Qwen chat turns (AC-2).
      const trimmed = line.trim();
      const mention = parseTargetMention(trimmed);
      const isDispatchCmd = slash && !slash.error && slash.command === 'dispatch';
      if (mention || isDispatchCmd) {
        session.submit(trimmed).catch((err) => {
          session.state.transcript.push({ role: 'system', text: `error: ${err?.message || err}` });
          session.emit();
        });
        return;
      }

      chain = chain.then(async () => {
        if (/^\/feed(\s|$)/.test(trimmed)) {
          feedCommand(trimmed.split(/\s+/)[1]);
          return;
        }
        const peerSlash = parseSlash(trimmed);
        if (peerSlash && !peerSlash.error && PEER_COMMANDS.has(peerSlash.command)) {
          peerCommand(peerSlash);
          return;
        }
        turnAbort = harness || orchestrator ? new AbortController() : null;
        const routed = harness ? matchRoute(registry, line) : null;
        const signal = turnAbort?.signal;
        const turnOpts = { ...(signal ? { signal } : {}), ...(env.AESOP_CHAT_POINTERS === '1' ? { pointerMode: true } : {}) };
        const chunks = routed ? backend.source(routed.body, { task: routed.task, ...turnOpts })
          : line.startsWith('/') ? undefined : backend.source(line, Object.keys(turnOpts).length ? turnOpts : undefined);
        await session.submit(line, chunks);
        if (notice) {
          session.state.transcript.push({ role: 'system', text: notice });
          session.emit();
        }
        if (session.state.exit) finish(0);
      }).catch((err) => {
        session.state.transcript.push({ role: 'system', text: `error: ${err && err.message ? err.message : err}` });
        session.emit();
      }).finally(() => {
        turnAbort = null;
      });
    };

    const onResize = () => {
      justResized = true;
      session.resize(stdout.columns || 80, stdout.rows || 24);
      session.setInput(input);
    };

    const onKeypress = (str, key) => {
      const before = input;
      try {
        if (turnAbort && !turnAbort.signal.aborted && session.state.mode === 'streaming' && key && key.ctrl && key.name === 'c') {
          turnAbort.abort();
          return;
        }
        handleKey(str, key);
      } catch (err) {
        input = before;
        try {
          session.state.transcript.push({ role: 'system', text: `error: ${err && err.message ? err.message : err}` });
          session.setInput(input);
        } catch {
          // Next keypress re-renders the whole state.
        }
      }
    };

    const handleKey = (str, key) => {
      const workerIds = session.state.workers.map((w) => w.id);
      const keyObj = { ...toKey(str, key), now: Date.now(), workerIds };
      const result = applyKey(input, keyObj);
      input = result.state;
      const effect = result.effect;
      if (effect && effect.type === 'quit') {
        finish(0);
        return;
      }
      if (effect && effect.type === 'ui') {
        clearPasteFlush();
        const uiRes = session.handleUiAction(effect);
        if (uiRes?.insert) {
          const buf = input.inputBuffer.slice(0, input.cursor) + uiRes.insert + input.inputBuffer.slice(input.cursor);
          input = { ...input, inputBuffer: buf, cursor: input.cursor + uiRes.insert.length };
          session.setInput(input);
        }
        return;
      }
      if (effect && effect.type === 'hint') {
        clearPasteFlush();
        session.setHint(effect.text);
        session.setInput(input);
        return;
      }
      if (effect && effect.type === 'submit') {
        clearPasteFlush();
        session.setHint(null);
        input = { ...input, popup: null };
        session.setInput(input);
        submit(effect.line);
        return;
      }
      if (session.state.hint) {
        session.setHint(null);
      }
      if (keyObj.name !== 'escape' && chrome === 'claude-agy') {
        input = { ...input, popup: result.state.popup ?? livePopupFor(input, session.state.workers) };
      }
      if (input.pasting) {
        clearPasteFlush();
        pasteFlushTimer = setTimeout(() => {
          pasteFlushTimer = null;
          if (!restored) session.setInput(input);
        }, PASTE_IDLE_MS);
        pasteFlushTimer.unref?.();
        return;
      }
      clearPasteFlush();
      session.setInput(input);
    };

    readline.emitKeypressEvents(stdin);
    stdin.setRawMode(true);
    stdin.on('keypress', onKeypress);
    if (typeof stdout.on === 'function') stdout.on('resize', onResize);
    process.on('exit', onProcessExit);
    process.on('SIGTERM', onSigterm);
    process.on('SIGHUP', onSighup);
    process.on('SIGINT', onSigint);
    try {
      stdout.write(hideHwCursor ? `${PASTE_ON}\x1b[?25l` : PASTE_ON);
    } catch (err) {
      restoreTerminal();
      throw err;
    }
    stdin.resume();
    session.setInput(input);
  });
}
