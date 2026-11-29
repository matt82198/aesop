// Launch kinds for the aesop chat TUI: builds a spawn spec for each worker kind on the roster
// (~/.claude/docs/worker-roster.md) and launches it detached. launchSpec() never runs anything;
// launch() starts one process with an injected spawn (default: shell:false) and never waits for it.
// The brief is always a pointer: one argv element that names the brief file the worker must read.
// Zero dependencies: Node built-ins only.
import { spawn as nodeSpawn } from 'node:child_process';
import { appendFileSync, closeSync, existsSync, lstatSync, mkdirSync, openSync, readFileSync, statSync } from 'node:fs';
import { homedir } from 'node:os';
import { basename, dirname, isAbsolute, join } from 'node:path';
import { randomBytes } from 'node:crypto';

/** Every kind this module knows. Each maps to one roster row (see ROSTER_LABEL). */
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

/** Kinds this machine cannot launch as a plain process, with what would be needed. */
const UNSUPPORTED = Object.freeze({
  'codex-app-headless': 'codex app-server speaks JSON-RPC over stdio (initialize, initialized, thread/start, turn/start). '
    + 'launch() attaches no stdin and sends no handshake, so the pointer cannot be delivered. '
    + 'Needed: a JSON-RPC driver that owns the stdin pipe and sends the pointer prompt in turn/start.',
  'codex-cli-runner': 'the roster launches this kind through the codex-runner Haiku agent (agents/codex-runner.md), '
    + 'which is a Claude Agent call, not a CLI. Needed: a Claude session that dispatches codex-runner with BRIEF, SHA256 and WORKTREE. '
    + 'For a plain process use kind codex-cli.',
  haiku: 'haiku is an Agent call with model haiku inside a Claude Code session (CLAUDE.md 1b), not a CLI. '
    + 'Needed: a Claude session to dispatch the Agent. No command line is invented here.',
});

const AGY_DEFAULT_MODEL = 'gemini-4-carbon-high';
const AGY_DEFAULT_TIMEOUT = '30m';
const DURATION = /^\d+(ms|s|m|h)$/;
/** Roster: the lane guard rejects worktree directory names containing these (case-insensitive here, fail closed). */
const FORBIDDEN_NAME = /ilure|task-f/i;

/** Typed refusal. `code` is one of the stable codes documented in chat/CLAUDE.md. */
export class LaunchError extends Error {
  /**
   * @param {string} code stable refusal code (UNKNOWN_KIND, BRIEF_MISSING, WORKTREE_PRIMARY, ...)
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
 * Fails closed unless the roster can be read and has an exact table row for the kind.
 * @param {string} kind
 * @param {NodeJS.ProcessEnv} env
 */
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
  if (typeof value !== 'string' || value.trim() === '' || /[\r\n]/.test(value)) {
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
 * The one pointer line handed to a worker. The brief path and title are data inside one argv element.
 * @param {string} brief absolute brief path
 * @param {string} title worker title
 * @returns {string}
 */
function pointerPrompt(brief, title) {
  return `Worker "${title}": read your brief at ${brief} and carry it out.`;
}

/** Log file for one launch under AESOP_STATE_ROOT/launch-logs (else ~/.aesop/launch-logs). */
function logFileFor(kind, title, env) {
  const dir = env.AESOP_STATE_ROOT
    ? join(env.AESOP_STATE_ROOT, 'launch-logs')
    : join(homedir(), '.aesop', 'launch-logs');
  const safe = title.replace(/[^A-Za-z0-9_-]+/g, '-').replace(/^-+|-+$/g, '').slice(0, 60) || 'worker';
  return join(dir, `${kind}-${safe}-${Date.now().toString(36)}-${randomBytes(3).toString('hex')}.log`);
}

/**
 * Builds the spawn spec for one roster kind. Pure: it validates inputs and returns data, nothing runs.
 * Built kinds return {kind, command, args, cwd, env, visible, logFile}. Kinds that need Claude return
 * {kind, unsupported: true, reason}. Options not applicable to a kind are refused (model) or ignored (timeout).
 *
 * @param {string} kind one of KINDS
 * @param {{brief: string, worktree: string, title?: string, model?: string, timeout?: string, settings?: string}} opts
 *   brief: absolute path to the brief file (passed as a pointer, never inlined).
 *   worktree: absolute path to a sibling linked worktree.
 *   title: worker title (default 'worker').
 *   model: agy interactive only (default gemini-4-carbon-high).
 *   timeout: agy headless --print-timeout duration such as 30m (default 30m).
 *   settings: agy headless allow-list file (required for agy headless).
 * @param {NodeJS.ProcessEnv} [env] read for WORKER_ROSTER_FILE and AESOP_STATE_ROOT
 * @returns {object} the spec, or an unsupported marker
 * @throws {LaunchError} typed refusal
 */
export function launchSpec(kind, opts = {}, env = process.env) {
  if (!KINDS.includes(kind)) {
    throw new LaunchError('UNKNOWN_KIND', `unknown worker kind "${kind}"; known kinds: ${KINDS.join(', ')}`);
  }
  assertRosterKind(kind, env);
  const { brief, worktree, title = 'worker', model, timeout, settings } = opts;
  assertBrief(brief);
  assertWorktree(worktree);
  requireLine(title, 'title');
  if (UNSUPPORTED[kind]) return { kind, unsupported: true, reason: UNSUPPORTED[kind] };

  if (model !== undefined && kind !== 'agy-interactive') {
    throw new LaunchError('BAD_ARG', `model applies to agy interactive only, not ${kind}`);
  }
  const prompt = pointerPrompt(brief, title);
  const base = { kind, cwd: worktree, env: { AESOP_WORKER_KIND: kind, AESOP_WORKER_BRIEF: brief, AESOP_WORKER_TITLE: title } };
  let shape;
  switch (kind) {
    case 'codex-cli':
      shape = { command: 'codex', args: ['exec', '-s', 'workspace-write', '-C', worktree, prompt], visible: false };
      break;
    case 'codex-interactive':
      shape = { command: 'codex', args: ['--yolo', prompt], visible: true };
      break;
    case 'agy-interactive':
      requireLine(model ?? AGY_DEFAULT_MODEL, 'model');
      shape = { command: 'agy', args: ['-i', prompt, '--model', model ?? AGY_DEFAULT_MODEL], visible: true };
      break;
    case 'agy-headless': {
      assertSettings(settings);
      const duration = timeout ?? AGY_DEFAULT_TIMEOUT;
      if (typeof duration !== 'string' || !DURATION.test(duration)) {
        throw new LaunchError('BAD_ARG', `timeout must look like 30m, 90s or 2h: ${duration}`);
      }
      shape = {
        command: 'agy',
        args: ['-p', prompt, '--output-format', 'json', '--print-timeout', duration, '--settings', settings],
        visible: false,
      };
      break;
    }
    default:
      throw new LaunchError('UNKNOWN_KIND', `no builder for kind "${kind}"`);
  }
  return { ...base, ...shape, logFile: logFileFor(kind, title, env) };
}

/**
 * Starts the spec's process detached, with stdout and stderr going to spec.logFile. Never waits.
 * @param {object} spec a spec from launchSpec()
 * @param {{spawn?: Function, now?: () => Date}} [deps] spawn defaults to child_process.spawn with shell:false
 * @returns {{pid: number, logFile: string, kind: string, startedAt: string}}
 * @throws {LaunchError} UNSUPPORTED, BAD_ARG or SPAWN_FAILED
 */
export function launch(spec, { spawn = nodeSpawn, now = () => new Date() } = {}) {
  if (!spec || typeof spec !== 'object') throw new LaunchError('BAD_ARG', 'launch needs a spec object');
  if (spec.unsupported) {
    throw new LaunchError('UNSUPPORTED', `kind ${spec.kind ?? '?'} cannot be launched as a process: ${spec.reason}`);
  }
  if (typeof spec.command !== 'string' || !Array.isArray(spec.args) || typeof spec.logFile !== 'string') {
    throw new LaunchError('BAD_ARG', 'spec needs a command, an args array and a logFile');
  }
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
