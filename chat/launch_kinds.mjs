// Launch kinds for the aesop chat TUI: turns each worker kind on the roster (~/.claude/docs/worker-roster.md)
// into one of four routes, and launches it:
//   process      a plain command, started detached with output to a log file (launch())
//   visible      launch_tui.py opens a window that runs a generated bash script (launch() writes the script)
//   codex-app    codex app-server over stdio with a JSON-RPC handshake that returns a thread id (launchCodexApp())
//   orchestrator a Claude Agent call the TUI cannot run itself; the request is handed to the orchestrator
// launchSpec() validates and returns data only; nothing runs. The brief is always a one-line pointer
// argument, never inlined. Executables are resolved to a real file (a .exe, or node plus an npm shim's
// JavaScript entry) and started with shell:false. Zero dependencies: Node built-ins only.
import { spawn as nodeSpawn } from 'node:child_process';
import { appendFileSync, closeSync, existsSync, lstatSync, mkdirSync, openSync, readFileSync, statSync, writeFileSync } from 'node:fs';
import { homedir } from 'node:os';
import { basename, dirname, isAbsolute, join, posix, win32 } from 'node:path';
import { randomBytes } from 'node:crypto';

/** Every kind this module knows. Each maps to exactly one roster row (see ROSTER_LABEL). */
export const KINDS = Object.freeze([
  'codex-app-headless',
  'agy-headless',
  'agy-interactive',
  'codex-interactive',
  'codex-cli',
  'codex-cli-runner',
  'haiku',
]);

/** Roster table row label (first cell) for each kind. The roster file is the authority that the kind exists. */
const ROSTER_LABEL = Object.freeze({
  'codex-app-headless': 'codex app headless',
  'agy-headless': 'agy headless',
  'agy-interactive': 'agy',
  'codex-interactive': 'codex',
  'codex-cli': 'codex cli',
  'codex-cli-runner': 'codex cli (launched through agent)',
  haiku: 'haiku',
});
const KIND_BY_LABEL = new Map(Object.entries(ROSTER_LABEL).map(([kind, label]) => [label, kind]));

const AGY_DEFAULT_MODEL = 'gemini-4-carbon-high';
const AGY_DEFAULT_TIMEOUT = '30m';
const DURATION = /^\d+(ms|s|m|h)$/;
/** Roster: the lane guard rejects worktree directory names containing these (case-insensitive here, fail closed). */
const FORBIDDEN_NAME = /ilure|task-f/i;
/** Line breaks a one-line pointer must not contain: CR, LF, and the Unicode line and paragraph separators. */
const LINE_BREAK = new RegExp('[\\r\\n\\u2028\\u2029]');
const CODEX_HANDSHAKE_MS = 30000;
const CLIENT_INFO = Object.freeze({ name: 'aesop-chat', version: '0' });
/** npm shims: the .cmd names its JavaScript entry as %dp0%\...\x.js, the .ps1 and sh shims as $basedir/...\x.js. */
const SHIM_CMD = /%dp0%\\([^"\r\n]+?\.(?:c|m)?js)"/i;
const SHIM_SH = /\$basedir\/([^"\r\n]+?\.(?:c|m)?js)"/;

/** Typed refusal. `code` is a stable code: UNKNOWN_KIND, BRIEF_MISSING, WORKTREE_PRIMARY, SPAWN_FAILED, ... */
export class LaunchError extends Error {
  /**
   * @param {string} code stable refusal code
   * @param {string} message what was refused and why
   */
  constructor(code, message) {
    super(message);
    this.name = 'LaunchError';
    this.code = code;
  }
}

/**
 * Roster file path: WORKER_ROSTER_FILE, else ~/.claude/docs/worker-roster.md.
 * @param {NodeJS.ProcessEnv} [env]
 * @returns {string}
 */
export function rosterFilePath(env = process.env) {
  return env.WORKER_ROSTER_FILE || join(homedir(), '.claude', 'docs', 'worker-roster.md');
}

/**
 * The kind for one roster row label. A label with no handler throws, so a roster row added later
 * fails until it is given a route here.
 * @param {string} label first cell of a roster table row
 * @returns {string} kind
 */
export function kindForRosterLabel(label) {
  const kind = KIND_BY_LABEL.get(label);
  if (kind === undefined) {
    throw new LaunchError('UNHANDLED_ROSTER_KIND', `roster row "${label}" has no launch route; add one in chat/launch_kinds.mjs`);
  }
  return kind;
}

/** Fails closed unless the roster can be read and has an exact table row for the kind. */
function assertRosterKind(kind, env) {
  const file = rosterFilePath(env);
  let text;
  try {
    text = readFileSync(file, 'utf8');
  } catch (err) {
    throw new LaunchError('ROSTER_UNREADABLE', `cannot read worker roster ${file} (${err.message}); nothing launched`);
  }
  const label = ROSTER_LABEL[kind];
  const found = text.split(/\r?\n/).some((line) => line.startsWith('|') && line.split('|')[1]?.trim() === label);
  if (!found) throw new LaunchError('ROSTER_KIND_MISSING', `roster ${file} has no row "${label}" for kind ${kind}`);
}

/** A string that is non-empty and single-line; anything else is BAD_ARG. */
function requireLine(value, name) {
  if (typeof value !== 'string' || value.trim() === '' || LINE_BREAK.test(value)) {
    throw new LaunchError('BAD_ARG', `${name} must be a non-empty single-line string`);
  }
  return value;
}

/** The brief must be an absolute path to an existing file. */
function assertBrief(brief) {
  requireLine(brief, 'brief');
  if (!isAbsolute(brief)) throw new LaunchError('BAD_ARG', `brief must be an absolute path: ${brief}`);
  if (!existsSync(brief) || !statSync(brief).isFile()) {
    throw new LaunchError('BRIEF_MISSING', `brief file does not exist: ${brief}`);
  }
}

/** The worktree must be an existing sibling linked worktree (.git is a file), not a primary checkout. */
function assertWorktree(worktree) {
  requireLine(worktree, 'worktree');
  if (!isAbsolute(worktree)) throw new LaunchError('BAD_ARG', `worktree must be an absolute path: ${worktree}`);
  if (!existsSync(worktree) || !statSync(worktree).isDirectory()) {
    throw new LaunchError('WORKTREE_MISSING', `worktree directory does not exist: ${worktree}`);
  }
  if (FORBIDDEN_NAME.test(basename(worktree))) {
    throw new LaunchError('WORKTREE_NAME', `worktree name contains "ilure" or "task-f" (lane guard rejects it): ${worktree}`);
  }
  const gitPath = join(worktree, '.git');
  if (!existsSync(gitPath)) {
    throw new LaunchError('WORKTREE_NOT_WORKTREE', `${worktree} has no .git entry; it is not a sibling worktree`);
  }
  const st = lstatSync(gitPath);
  if (st.isDirectory()) {
    throw new LaunchError('WORKTREE_PRIMARY', `${worktree} is a primary checkout (.git is a directory); use a sibling worktree`);
  }
  if (!st.isFile()) throw new LaunchError('WORKTREE_NOT_WORKTREE', `${worktree}: .git is not a worktree pointer file`);
}

/** agy headless needs a settings allow-list file (bash, cd and each CLI the worker runs). */
function assertSettings(settings) {
  if (settings === undefined) {
    throw new LaunchError('SETTINGS_MISSING', 'agy headless needs a settings allow-list file (option settings)');
  }
  requireLine(settings, 'settings');
  if (!isAbsolute(settings) || !existsSync(settings) || !statSync(settings).isFile()) {
    throw new LaunchError('SETTINGS_MISSING', `agy settings allow-list file does not exist: ${settings}`);
  }
}

/**
 * Finds the file a command name runs. On Windows it searches each PATH directory for .exe, .com, .cmd,
 * .bat, .ps1 and then the bare name (npm's sh shim). A binary is used directly. An npm shim is replaced
 * by process.execPath plus the JavaScript entry the shim names, so it runs as `node <entry> ...` with no
 * shell. On POSIX the first PATH match is used directly. Never falls back to a shell or a cmd.exe string.
 * @param {string} name command name, e.g. 'codex'
 * @param {{env?: object, platform?: string, exists?: (p: string) => boolean, readFile?: (p: string) => string}} [o]
 * @returns {{command: string, prefixArgs: string[]}} the command and the arguments that come before the caller's
 * @throws {LaunchError} EXECUTABLE_NOT_FOUND (names the PATH entries and extensions searched) or EXECUTABLE_UNRESOLVED
 */
export function resolveExecutable(name, {
  env = process.env,
  platform = process.platform,
  exists = existsSync,
  readFile = (p) => readFileSync(p, 'utf8'),
} = {}) {
  const win = platform === 'win32';
  const P = win ? win32 : posix;
  const pathKey = Object.keys(env).find((k) => k.toUpperCase() === 'PATH');
  const rawPath = pathKey ? env[pathKey] : '';
  const dirs = rawPath.split(win ? ';' : ':')
    .map((d) => d.trim().replace(/^"(.*)"$/, '$1'))
    .filter((d) => d !== '');
  const exts = win ? ['.exe', '.com', '.cmd', '.bat', '.ps1', ''] : [''];
  for (const dir of dirs) {
    for (const ext of exts) {
      const candidate = P.join(dir, `${name}${ext}`);
      if (!exists(candidate)) continue;
      if (!win || ext === '.exe' || ext === '.com') return { command: candidate, prefixArgs: [] };
      return shimTarget(candidate, P, exists, readFile);
    }
  }
  const names = exts.map((e) => `${name}${e}`).join(', ');
  throw new LaunchError('EXECUTABLE_NOT_FOUND',
    `cannot resolve "${name}": searched PATH entries [${dirs.join(' ; ')}] for ${names}; nothing launched`);
}

/** The node-plus-entry form of an npm shim. Refuses when the shim names no entry or the entry is absent. */
function shimTarget(shimPath, P, exists, readFile) {
  let text;
  try {
    text = readFile(shimPath);
  } catch (err) {
    throw new LaunchError('EXECUTABLE_UNRESOLVED', `cannot read shim ${shimPath} (${err.message}); nothing launched`);
  }
  const match = SHIM_CMD.exec(text) ?? SHIM_SH.exec(text);
  if (!match) {
    throw new LaunchError('EXECUTABLE_UNRESOLVED', `found shim ${shimPath} but it names no JavaScript entry; nothing launched`);
  }
  const entry = P.join(P.dirname(shimPath), ...match[1].split(/[\\/]/));
  if (!exists(entry)) {
    throw new LaunchError('EXECUTABLE_UNRESOLVED', `shim ${shimPath} names ${entry}, which does not exist; nothing launched`);
  }
  return { command: process.execPath, prefixArgs: [entry] };
}

/**
 * The one pointer line handed to a worker. The brief path and title sit inside one argv element.
 * @param {string} brief absolute brief path
 * @param {string} title worker title
 * @returns {string}
 */
function pointerPrompt(brief, title) {
  return `Worker "${title}": read your brief at ${brief} and carry it out.`;
}

/** Log path without extension: <AESOP_STATE_ROOT>/launch-logs/<kind>-<title>-<stamp> (else ~/.aesop). */
function logBaseFor(kind, title, env) {
  const dir = env.AESOP_STATE_ROOT
    ? join(env.AESOP_STATE_ROOT, 'launch-logs')
    : join(homedir(), '.aesop', 'launch-logs');
  const safe = title.replace(/[^A-Za-z0-9_-]+/g, '-').replace(/^-+|-+$/g, '').slice(0, 60) || 'worker';
  return join(dir, `${kind}-${safe}-${Date.now().toString(36)}-${randomBytes(3).toString('hex')}`);
}

/**
 * Renders the bash script a visible window runs. Every argument is single-quoted (embedded quotes
 * escaped), so nothing expands. Backslashes become forward slashes only in the program and cwd paths.
 * @param {{program: string[], args: string[], cwd: string}} s
 * @returns {string}
 */
export function renderShellScript({ program, args, cwd }) {
  const quote = (s) => `'${s.replace(/'/g, "'\\''")}'`;
  const posixPath = (p) => p.replace(/\\/g, '/');
  return [
    '#!/usr/bin/env bash',
    `cd -- ${quote(posixPath(cwd))} || exit 1`,
    `exec ${[...program.map((p) => quote(posixPath(p))), ...args.map(quote)].join(' ')}`,
    '',
  ].join('\n');
}

/**
 * Builds the spec for one roster kind. Pure: it validates inputs and returns data, nothing runs.
 * @param {string} kind one of KINDS
 * @param {{brief: string, worktree: string, title?: string, model?: string, timeout?: string, settings?: string}} opts
 *   brief: absolute brief path (a pointer, never inlined). worktree: absolute sibling linked worktree.
 *   title: worker title (default 'worker'). model: agy interactive only (default gemini-4-carbon-high).
 *   timeout: agy headless --print-timeout (default 30m; ignored for other kinds). settings: agy headless allow-list.
 * @param {NodeJS.ProcessEnv} [env] WORKER_ROSTER_FILE, AESOP_STATE_ROOT, AESOP_LAUNCH_TUI
 * @param {{resolve?: (name: string) => {command: string, prefixArgs: string[]}}} [deps] executable resolver
 * @returns {object} a spec with route 'process' | 'visible' | 'codex-app', or {via: 'orchestrator', request}
 * @throws {LaunchError} typed refusal
 */
export function launchSpec(kind, opts = {}, env = process.env, deps = {}) {
  if (!KINDS.includes(kind)) {
    throw new LaunchError('UNKNOWN_KIND', `unknown worker kind "${kind}"; known kinds: ${KINDS.join(', ')}`);
  }
  assertRosterKind(kind, env);
  const { brief, worktree, title = 'worker', model, timeout, settings } = opts;
  assertBrief(brief);
  assertWorktree(worktree);
  requireLine(title, 'title');
  if (model !== undefined && kind !== 'agy-interactive') {
    throw new LaunchError('BAD_ARG', `model applies to agy interactive only, not ${kind}`);
  }
  const resolve = deps.resolve ?? ((name) => resolveExecutable(name, { env }));
  const prompt = pointerPrompt(brief, title);
  const logBase = logBaseFor(kind, title, env);
  const common = {
    kind,
    cwd: worktree,
    env: { AESOP_WORKER_KIND: kind, AESOP_WORKER_BRIEF: brief, AESOP_WORKER_TITLE: title },
    logFile: `${logBase}.log`,
  };

  /** A window: launch_tui.py runs the generated script, which runs the worker in the worktree. */
  const visible = (name, innerArgs) => {
    const launcher = env.AESOP_LAUNCH_TUI || join(homedir(), 'scripts', 'launch_tui.py');
    if (!existsSync(launcher)) {
      throw new LaunchError('TUI_LAUNCHER_MISSING', `launch_tui.py not found at ${launcher}; set AESOP_LAUNCH_TUI`);
    }
    const py = resolve('python');
    const worker = resolve(name);
    const scriptPath = `${logBase}.sh`;
    return {
      ...common,
      route: 'visible',
      visible: true,
      command: py.command,
      args: [...py.prefixArgs, launcher, '--script', scriptPath, '--title', title],
      scriptPath,
      script: { program: [worker.command, ...worker.prefixArgs], args: innerArgs, cwd: worktree },
    };
  };

  /** A plain process: the resolved command with its prefix args, then the roster arguments. */
  const plain = (name, args) => {
    const r = resolve(name);
    return { ...common, route: 'process', visible: false, command: r.command, args: [...r.prefixArgs, ...args] };
  };

  switch (kind) {
    case 'codex-cli':
      return plain('codex', ['exec', '-s', 'workspace-write', '-C', worktree, prompt]);
    case 'codex-app-headless': {
      const r = resolve('codex');
      return {
        ...common,
        route: 'codex-app',
        visible: false,
        command: r.command,
        args: [...r.prefixArgs, 'app-server', '--listen', 'stdio://'],
        prompt,
      };
    }
    case 'codex-interactive':
      return visible('codex', ['--yolo', prompt]);
    case 'agy-interactive':
      return visible('agy', ['-i', prompt, '--model', requireLine(model ?? AGY_DEFAULT_MODEL, 'model')]);
    case 'agy-headless': {
      assertSettings(settings);
      const duration = timeout ?? AGY_DEFAULT_TIMEOUT;
      if (typeof duration !== 'string' || !DURATION.test(duration)) {
        throw new LaunchError('BAD_ARG', `timeout must look like 30m, 90s or 2h: ${duration}`);
      }
      return plain('agy', ['-p', prompt, '--output-format', 'json', '--print-timeout', duration, '--settings', settings]);
    }
    case 'codex-cli-runner':
    case 'haiku':
      return { kind, via: 'orchestrator', request: { kind, brief, worktree, title } };
    default:
      throw new LaunchError('UNKNOWN_KIND', `no builder for kind "${kind}"`);
  }
}

/**
 * Renders an orchestrator request as one pointer line. Every value is JSON-quoted, so a hostile
 * path or title stays inside its quotes and cannot start a new line or a new field.
 * @param {{kind: string, brief: string, worktree: string, title: string}} request
 * @returns {string}
 * @throws {LaunchError} BAD_ARG for a missing or multi-line value, UNKNOWN_KIND for a kind not in KINDS
 */
export function formatOrchestratorRequest(request) {
  if (!request || typeof request !== 'object') throw new LaunchError('BAD_ARG', 'orchestrator request must be an object');
  for (const key of ['kind', 'brief', 'worktree', 'title']) requireLine(request[key], key);
  if (!KINDS.includes(request.kind)) throw new LaunchError('UNKNOWN_KIND', `unknown worker kind "${request.kind}"`);
  return `DISPATCH kind=${request.kind} brief=${JSON.stringify(request.brief)} `
    + `worktree=${JSON.stringify(request.worktree)} title=${JSON.stringify(request.title)}`;
}

/**
 * Starts the spec's process detached, with stdout and stderr going to spec.logFile. Never waits.
 * For a visible spec it first writes the generated script to spec.scriptPath.
 * @param {object} spec a 'process' or 'visible' spec from launchSpec()
 * @param {{spawn?: Function, now?: () => Date}} [deps] spawn defaults to child_process.spawn with shell:false
 * @returns {{pid: number, logFile: string, kind: string, startedAt: string}}
 * @throws {LaunchError} USE_DRIVER, NOT_A_PROCESS, BAD_ARG or SPAWN_FAILED
 */
export function launch(spec, { spawn = nodeSpawn, now = () => new Date() } = {}) {
  if (!spec || typeof spec !== 'object') throw new LaunchError('BAD_ARG', 'launch needs a spec object');
  if (spec.via === 'orchestrator') {
    throw new LaunchError('NOT_A_PROCESS', 'orchestrator requests go to the orchestrator channel, not a process');
  }
  if (spec.route === 'codex-app') {
    throw new LaunchError('USE_DRIVER', 'codex-app specs need launchCodexApp(), which runs the JSON-RPC handshake');
  }
  if (typeof spec.command !== 'string' || !Array.isArray(spec.args) || typeof spec.logFile !== 'string') {
    throw new LaunchError('BAD_ARG', 'spec needs a command, an args array and a logFile');
  }
  mkdirSync(dirname(spec.logFile), { recursive: true });
  if (spec.route === 'visible') writeFileSync(spec.scriptPath, renderShellScript(spec.script), { mode: 0o755 });
  const fd = openSync(spec.logFile, 'a');
  let child;
  try {
    child = spawn(spec.command, spec.args, {
      cwd: spec.cwd,
      env: { ...process.env, ...(spec.env ?? {}) },
      detached: true,
      shell: false,
      windowsHide: true,
      stdio: ['ignore', fd, fd],
    });
  } catch (err) {
    throw new LaunchError('SPAWN_FAILED', `spawn of ${spec.command} threw: ${err.message}`);
  } finally {
    closeSync(fd);
  }
  if (!child || !Number.isInteger(child.pid)) {
    throw new LaunchError('SPAWN_FAILED', `spawn of ${spec.command} gave no pid`);
  }
  if (typeof child.on === 'function') {
    child.on('error', (err) => {
      try { appendFileSync(spec.logFile, `spawn error: ${err.message}\n`); } catch { /* log is best effort */ }
    });
  }
  if (typeof child.unref === 'function') child.unref();
  return { pid: child.pid, logFile: spec.logFile, kind: spec.kind, startedAt: now().toISOString() };
}

/** Kills a child that failed the handshake; the child may already be gone, so errors are ignored. */
function killChild(child) {
  try { child.kill?.(); } catch { /* already gone */ }
}

/**
 * Runs the codex app-server JSON-RPC handshake on an open child: initialize, initialized (notification),
 * thread/start, turn/start. Resolves with the thread id once turn/start is acknowledged. Any failure
 * rejects with a LaunchError and kills the child. Each reply is a newline-delimited JSON object.
 * @returns {Promise<string>} thread id
 */
function handshake(child, spec, timeoutMs) {
  return new Promise((resolve, reject) => {
    let done = false;
    const pending = new Map();
    const finish = (err, value) => {
      if (done) return;
      done = true;
      clearTimeout(timer);
      pending.clear();
      if (err) {
        killChild(child);
        reject(err);
      } else {
        // Success: the server outlives this call. Unref the pipes too, or they keep the caller's event loop alive.
        child.unref?.();
        child.stdout?.unref?.();
        child.stdin?.unref?.();
        resolve(value);
      }
    };
    const timer = setTimeout(() => finish(new LaunchError('HANDSHAKE_TIMEOUT',
      `codex app-server did not finish the handshake within ${timeoutMs} ms; child killed`)), timeoutMs);
    child.on?.('exit', (code) => finish(new LaunchError('CHILD_EXITED',
      `codex app-server exited (${code}) before the handshake finished`)));
    child.on?.('error', (err) => finish(new LaunchError('SPAWN_FAILED', `codex app-server error: ${err.message}`)));
    child.stdin?.on?.('error', () => {});

    const send = (obj) => child.stdin.write(`${JSON.stringify(obj)}\n`);
    const ask = (id, method, params, next) => {
      pending.set(id, (msg) => {
        if (msg.error) {
          finish(new LaunchError('APP_ERROR', `codex app-server rejected ${method}: ${msg.error.message ?? JSON.stringify(msg.error)}`));
          return;
        }
        if (!('result' in msg)) {
          finish(new LaunchError('MALFORMED_REPLY', `reply to ${method} has neither result nor error`));
          return;
        }
        next(msg.result);
      });
      send({ id, method, params });
    };

    let buffer = '';
    child.stdout.on('data', (chunk) => {
      buffer += chunk.toString('utf8');
      let nl = buffer.indexOf('\n');
      while (nl !== -1) {
        const raw = buffer.slice(0, nl).replace(/\r$/, '');
        buffer = buffer.slice(nl + 1);
        nl = buffer.indexOf('\n');
        if (done || raw.trim() === '') continue;
        let msg;
        try {
          msg = JSON.parse(raw);
        } catch {
          finish(new LaunchError('MALFORMED_REPLY', `codex app-server wrote a line that is not JSON: ${raw.slice(0, 80)}`));
          continue;
        }
        if (!msg || typeof msg !== 'object' || Array.isArray(msg)) {
          finish(new LaunchError('MALFORMED_REPLY', 'codex app-server wrote a JSON value that is not an object'));
          continue;
        }
        if (msg.id === undefined || !pending.has(msg.id)) continue; // notifications and unrelated messages
        const handler = pending.get(msg.id);
        pending.delete(msg.id);
        handler(msg);
      }
    });

    ask(1, 'initialize', { clientInfo: CLIENT_INFO }, () => {
      send({ method: 'initialized' });
      ask(2, 'thread/start', { cwd: spec.cwd }, (started) => {
        const threadId = started?.thread?.id;
        if (typeof threadId !== 'string' || threadId === '') {
          finish(new LaunchError('MALFORMED_REPLY', 'thread/start reply has no thread.id'));
          return;
        }
        ask(3, 'turn/start', { threadId, input: [{ type: 'text', text: spec.prompt }] }, (turn) => {
          if (!turn || typeof turn.turn !== 'object') {
            finish(new LaunchError('MALFORMED_REPLY', 'turn/start reply has no turn'));
            return;
          }
          finish(null, threadId);
        });
      });
    });
  });
}

/**
 * Launches a codex-app spec: spawns `codex app-server --listen stdio://` (shell:false, detached, output to
 * the log file) and runs the JSON-RPC handshake that starts a thread with the pointer prompt. The child
 * is left running on success so the thread can take follow-ups.
 * @param {object} spec a 'codex-app' spec from launchSpec()
 * @param {{spawn?: Function, timeoutMs?: number}} [deps]
 * @returns {Promise<{pid: number, threadId: string, logFile: string}>}
 * @throws {LaunchError} BAD_ARG, SPAWN_FAILED, HANDSHAKE_TIMEOUT, CHILD_EXITED, APP_ERROR or MALFORMED_REPLY
 */
export async function launchCodexApp(spec, { spawn = nodeSpawn, timeoutMs = CODEX_HANDSHAKE_MS } = {}) {
  if (!spec || spec.route !== 'codex-app') throw new LaunchError('BAD_ARG', 'launchCodexApp needs a codex-app spec');
  mkdirSync(dirname(spec.logFile), { recursive: true });
  const fd = openSync(spec.logFile, 'a');
  let child;
  try {
    child = spawn(spec.command, spec.args, {
      cwd: spec.cwd,
      env: { ...process.env, ...(spec.env ?? {}) },
      detached: true,
      shell: false,
      windowsHide: true,
      stdio: ['pipe', 'pipe', fd],
    });
  } catch (err) {
    throw new LaunchError('SPAWN_FAILED', `spawn of ${spec.command} threw: ${err.message}`);
  } finally {
    closeSync(fd);
  }
  if (!child || !Number.isInteger(child.pid)) throw new LaunchError('SPAWN_FAILED', `spawn of ${spec.command} gave no pid`);
  const threadId = await handshake(child, spec, timeoutMs);
  return { pid: child.pid, threadId, logFile: spec.logFile };
}
