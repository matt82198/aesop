// Launch kinds for the aesop chat TUI: turns each worker kind on the roster (~/.claude/docs/worker-roster.md)
// into one of four routes, and launches it:
//   process      a plain command, started detached with output to a log file (launch())
//   visible      launch_tui.py opens a window that runs a generated bash script (launch() writes the script)
//   codex-app    codex app-server over stdio with a JSON-RPC handshake that returns a thread id (launchCodexApp())
//   orchestrator a Claude Agent call the TUI cannot run itself; the request is handed to the orchestrator
// launchSpec() validates and returns data only; nothing runs. The brief is always a one-line pointer
// argument, never inlined. Option values are passed as `--name=value` so a value that starts with a dash
// cannot be read as an option. Executables are resolved to an absolute file (a .exe, or node plus an npm
// shim's JavaScript entry) and started with shell:false. Zero dependencies: Node built-ins only.
import { execFileSync, spawn as nodeSpawn } from 'node:child_process';
import { appendFileSync, closeSync, existsSync, lstatSync, mkdirSync, openSync, readdirSync, readFileSync, realpathSync, rmSync, statSync, writeFileSync, writeSync } from 'node:fs';
import { homedir } from 'node:os';
import { basename, dirname, isAbsolute, join, posix, win32 } from 'node:path';
import { createHash, randomBytes } from 'node:crypto';

/** Every kind this module knows. Each maps to exactly one roster row (see ROSTER_LABELS). */
export const KINDS = Object.freeze([
  'codex-app-headless',
  'agy-headless',
  'agy-interactive',
  'codex-interactive',
  'codex-cli',
  'haiku',
]);

/** Roster table row label (first cell) for each kind. The roster file is the authority that the kind exists. */
export const ROSTER_LABELS = Object.freeze({
  'codex-app-headless': 'codex app headless',
  'agy-headless': 'agy headless',
  'agy-interactive': 'agy',
  'codex-interactive': 'codex',
  'codex-cli': 'codex cli',
  haiku: 'haiku',
});

/** The route each kind takes. Tests check this table against the roster snapshot in both directions. */
export const KIND_ROUTES = Object.freeze({
  'codex-app-headless': 'codex-app',
  'agy-headless': 'process',
  'agy-interactive': 'visible',
  'codex-interactive': 'visible',
  'codex-cli': 'process',
  haiku: 'orchestrator',
});

const KIND_BY_LABEL = new Map(Object.entries(ROSTER_LABELS).map(([kind, label]) => [label, kind]));

const AGY_DEFAULT_MODEL = 'gemini-4-carbon-high';
const AGY_DEFAULT_TIMEOUT = '30m';
const DURATION = /^\d+(ms|s|m|h)$/;
/** Roster: the lane guard rejects worktree directory names containing these (case-insensitive here, fail closed). */
const FORBIDDEN_NAME = /ilure|task-f/i;
/** Line breaks a one-line pointer must not contain: CR, LF, and the Unicode line and paragraph separators. */
const LINE_BREAK = new RegExp('[\\r\\n\\u2028\\u2029]');
const CODEX_HANDSHAKE_MS = 30000;
/** How long launch() watches a fresh child before it reports the launch as started. */
export const LAUNCH_WINDOW_MS = 300;
/** Tombstones (<run id>.ended.json) older than this are removed on the next visible launch. */
export const TOMBSTONE_MAX_AGE_MS = 7 * 24 * 60 * 60 * 1000;
/** Start-time fingerprint probe timeout. */
const PROBE_TIMEOUT_MS = 10000;
/** How much of the log file a failed launch reports. */
const LOG_TAIL_BYTES = 2000;
/** Lifetime of a codex app-server started this way: its stdio pipes belong to the launching process. */
export const TUI_BOUND_LIFETIME = 'lives only while the TUI is open';
const CLIENT_INFO = Object.freeze({ name: 'aesop-chat', version: '0' });
/** npm shims: the .cmd names its JavaScript entry as %dp0%\...\x.js, the .ps1 and sh shims as $basedir/...\x.js. */
const SHIM_CMD = /%dp0%\\([^"\r\n]+?\.(?:c|m)?js)"/i;
const SHIM_SH = /\$basedir\/([^"\r\n]+?\.(?:c|m)?js)"/;

/** Filesystem reads the module makes. Tests inject a fake through deps.fs. */
const realFs = Object.freeze({
  exists: (p) => existsSync(p),
  lstat: (p) => lstatSync(p),
  isDirectory: (p) => statSync(p).isDirectory(),
  realpath: (p) => realpathSync(p),
});

/** Typed refusal. `code` is a stable code: UNKNOWN_KIND, BRIEF_MISSING, WORKTREE_PRIMARY, SCRIPT_EXISTS, ... */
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
  const label = ROSTER_LABELS[kind];
  const found = text.split(/\r?\n/).some((line) => line.startsWith('|') && line.split('|')[1]?.trim() === label);
  if (!found) throw new LaunchError('ROSTER_KIND_MISSING', `roster ${file} has no row "${label}" for kind ${kind}`);
}

/** A string that is non-empty and single-line; anything else is BAD_ARG. */
function requireLine(value, name) {
  if (typeof value !== 'string' || value.trim() === '' || LINE_BREAK.test(value) || /[\u0000-\u001f\u007f-\u009f\uD800-\uDFFF]/u.test(value)) {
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

/**
 * The worktree must be a linked worktree. The path is resolved to its real location first (a symlink or
 * junction is followed), then decided by what sits at that real location:
 *   .git is a DIRECTORY -> primary checkout, refused (WORKTREE_PRIMARY)
 *   .git is a FILE      -> linked worktree, allowed
 *   no .git at all      -> not a worktree, refused (WORKTREE_NOT_WORKTREE)
 * A name containing "ilure" or "task-f" is refused in any letter case, checked on both the given path and the real one.
 * @param {string} worktree
 * @param {typeof realFs} fs injected filesystem reads
 */
function assertWorktree(worktree, fs) {
  requireLine(worktree, 'worktree');
  if (!isAbsolute(worktree)) throw new LaunchError('BAD_ARG', `worktree must be an absolute path: ${worktree}`);
  if (!fs.exists(worktree)) throw new LaunchError('WORKTREE_MISSING', `worktree directory does not exist: ${worktree}`);
  let real;
  try {
    real = fs.realpath(worktree);
  } catch (err) {
    throw new LaunchError('WORKTREE_MISSING', `cannot resolve worktree ${worktree} (${err.message})`);
  }
  for (const name of new Set([basename(worktree), basename(real)])) {
    if (FORBIDDEN_NAME.test(name)) {
      throw new LaunchError('WORKTREE_NAME', `worktree name contains "ilure" or "task-f" (lane guard rejects it): ${worktree}`);
    }
  }
  if (!fs.isDirectory(real)) throw new LaunchError('WORKTREE_MISSING', `worktree resolves to a non-directory: ${real}`);
  const gitPath = join(real, '.git');
  if (!fs.exists(gitPath)) {
    throw new LaunchError('WORKTREE_NOT_WORKTREE', `${real} has no .git entry; it is not a linked worktree`);
  }
  const st = fs.lstat(gitPath);
  if (st.isDirectory()) {
    throw new LaunchError('WORKTREE_PRIMARY', `${real} is a primary checkout (.git is a directory); use a linked worktree`);
  }
  if (!st.isFile()) throw new LaunchError('WORKTREE_NOT_WORKTREE', `${real}: .git is not a worktree pointer file`);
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
 * Finds the file a command name runs. PATH entries are filtered first: an entry that is empty, relative
 * (including "."), or inside the current working directory or one of `avoid` (the target worktree) is
 * skipped, so a codex.cmd planted in a worktree is never chosen. On Windows the usable directories are
 * searched for .exe, .com, .cmd, .bat, .ps1 and then the bare name (npm's sh shim). A binary is used
 * directly. An npm shim becomes process.execPath plus the JavaScript entry it names, so it runs with no
 * shell. The result is always an absolute path.
 * @param {string} name command name, e.g. 'codex'
 * @param {{env?: object, platform?: string, exists?: (p: string) => boolean, readFile?: (p: string) => string,
 *   cwd?: string, avoid?: string[]}} [o]
 * @returns {{command: string, prefixArgs: string[]}}
 * @throws {LaunchError} EXECUTABLE_NOT_FOUND (names what was searched) or EXECUTABLE_UNRESOLVED
 */
export function resolveExecutable(name, {
  env = process.env,
  platform = process.platform,
  exists = existsSync,
  readFile = (p) => readFileSync(p, 'utf8'),
  cwd = process.cwd(),
  avoid = [],
} = {}) {
  const win = platform === 'win32';
  const P = win ? win32 : posix;
  const norm = (p) => (win ? P.normalize(p).toLowerCase() : P.normalize(p));
  const roots = [cwd, ...avoid];
  const insideRoot = (dir) => roots.some((root) => {
    const rel = P.relative(norm(root), norm(dir));
    return rel === '' || (rel !== '..' && !rel.startsWith(`..${P.sep}`) && !P.isAbsolute(rel));
  });
  const pathKey = Object.keys(env).find((k) => k.toUpperCase() === 'PATH');
  const rawPath = pathKey ? env[pathKey] : '';
  const usable = [];
  let skipped = 0;
  for (const raw of rawPath.split(win ? ';' : ':')) {
    const dir = raw.trim().replace(/^"(.*)"$/, '$1');
    if (dir === '' || !P.isAbsolute(dir) || insideRoot(dir)) {
      skipped += 1;
      continue;
    }
    usable.push(dir);
  }
  const exts = win ? ['.exe', '.com', '.cmd', '.bat', '.ps1', ''] : [''];
  for (const dir of usable) {
    for (const ext of exts) {
      const candidate = P.join(dir, `${name}${ext}`);
      if (!exists(candidate)) continue;
      const picked = !win || ext === '.exe' || ext === '.com'
        ? { command: candidate, prefixArgs: [] }
        : shimTarget(candidate, P, exists, readFile);
      if (!P.isAbsolute(picked.command)) {
        throw new LaunchError('EXECUTABLE_UNRESOLVED', `${picked.command} is not an absolute path; nothing launched`);
      }
      return picked;
    }
  }
  const names = exts.map((e) => `${name}${e}`).join(', ');
  throw new LaunchError('EXECUTABLE_NOT_FOUND',
    `cannot resolve "${name}": searched ${usable.length} PATH entries [${usable.join(' ; ')}] `
    + `(skipped ${skipped} empty, relative or inside ${roots.join(' ; ')}) for ${names}; nothing launched`);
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
  if (!P.isAbsolute(entry) || !exists(entry)) {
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
let launchLayout;
function layout() {
  return launchLayout ??= JSON.parse(readFileSync(new URL('../templates/transfer-v1/launch.template.json', import.meta.url)));
}

function formatFields(template, fields) {
  return template.replace(/\{(\w+)\}/g, (_, key) => fields[key]);
}

/** Launch log directory: <AESOP_STATE_ROOT>/launch-logs (else ~/.aesop/launch-logs). */
function logDirFor(env) {
  return env.AESOP_STATE_ROOT
    ? join(env.AESOP_STATE_ROOT, 'launch-logs')
    : join(homedir(), '.aesop', 'launch-logs');
}

/**
 * Shell text the EXIT trap runs first for a handle: $rc is the worker's exit code. It appends one line to the
 * launcher log ({"type":"worker-exit", runId, exitCode, endedAt}) and writes the tombstone
 * ({"type":"worker-ended", runId, logFile, exitCode, endedAt}) through a temp name and mv, so a reader never sees
 * a partial tombstone. Built with JSON.stringify for each prefix, so a hostile path cannot break the JSON.
 * @returns {string}
 */
function endRecord(handle, quote, posixPath) {
  const logPrefix = JSON.stringify({ type: 'worker-exit', runId: handle.runId }).slice(0, -1);
  const tombPrefix = JSON.stringify({ type: 'worker-ended', runId: handle.runId, logFile: handle.logFile }).slice(0, -1);
  return [
    'rc=$?; ts=$(date -u +%Y-%m-%dT%H:%M:%SZ); ',
    'if [ "$worker_status" = unset ]; then ec=null; else ec=$worker_status; fi; ',
    'sg=null; if [ "$signal" != none ]; then sg="\\"$signal\\""; fi; ',
    `printf '%s,"exitCode":%s,"signal":%s,"endedAt":"%s"}\\n' ${quote(logPrefix)} "$ec" "$sg" "$ts" >> ${quote(posixPath(handle.logFile))}; `,
    `printf '%s,"exitCode":%s,"signal":%s,"endedAt":"%s"}\\n' ${quote(tombPrefix)} "$ec" "$sg" "$ts" > ${quote(posixPath(handle.tombstoneTmp))} `,
    `&& mv -f -- ${quote(posixPath(handle.tombstoneTmp))} ${quote(posixPath(handle.tombstone))}; `,
  ].join('');
}

/**
 * Renders the bash script a visible window runs. Every argument is single-quoted (embedded quotes escaped),
 * so nothing expands. When trapDir is given, an EXIT trap removes that directory after the worker ends. The
 * script is not exec'd, so the trap runs. Backslashes become forward slashes only in program, cwd and trapDir.
 * @param {{program: string[], args: string[], cwd: string, trapDir?: string}} s
 * @returns {string}
 */
export function renderShellScript({ program, args, cwd, trapDir, handle }) {
  const quote = (s) => `'${s.replace(/'/g, "'\\''")}'`;
  const posixPath = (p) => p.replace(/\\/g, '/');
  const lines = ['#!/usr/bin/env bash'];
  if (trapDir !== undefined) {
    // With a handle, the trap first records the worker's exit code in the launcher log and in a tombstone (the
    // tombstone is what a later reader sees as "ended"), then removes the run directory and the handle files, and
    // exits with the worker's code. Without one, it only removes the run directory.
    const removals = [trapDir, ...(handle ? [handle.file, handle.tmp] : [])];
    const record = handle ? endRecord(handle, quote, posixPath) : '';
    const exit = handle ? '; exit "$rc"' : '';
    lines.push(`trap ${quote(`${record}rm -rf -- ${removals.map((p) => quote(posixPath(p))).join(' ')} 2>/dev/null; true${exit}`)} EXIT`);
  }
  lines.push(`cd -- ${quote(posixPath(cwd))} || exit 1`);
  const command = [...program.map((p) => quote(posixPath(p))), ...args.map(quote)].join(' ');
  if (handle === undefined) {
    lines.push(command);
    lines.push('');
    return lines.join('\n');
  }
  // Handle: the worker runs in the background with its stdin kept (0<&0, otherwise bash gives it /dev/null).
  // Its Windows pid comes from /proc/<msys pid>/winpid, which a probe showed equals the native process id.
  // If that cannot be read, no handle is written: a guessed pid is never recorded. The handle is written to a
  // temp name with noclobber and moved into place, so readers never see a partial file. Then the script waits
  // for the worker so the window stays attached, and exits, which runs the trap.
  const prefix = JSON.stringify({
    runId: handle.runId, kind: handle.kind, title: handle.title, startedAt: handle.startedAt, logFile: handle.logFile,
  }).slice(0, -1);
  // A signal that ends the script before the worker's status is known records exitCode null and the signal name,
  // never a clean exit. The worker's own status is recorded only once `wait` has returned it.
  lines.push('worker_status=unset; signal=none');
  lines.push("trap 'signal=HUP; exit 129' HUP");
  lines.push("trap 'signal=INT; exit 130' INT");
  lines.push("trap 'signal=TERM; exit 143' TERM");
  lines.push(`${command} 0<&0 &`);
  lines.push('worker_pid=$!');
  lines.push('winpid=$(cat "/proc/$worker_pid/winpid" 2>/dev/null)');
  // On native Linux $! is already the process id, so it is used there; Git Bash always has a winpid file.
  lines.push('if [ -z "$winpid" ] && [ "$(uname -s)" = Linux ]; then winpid=$worker_pid; fi');
  // Start-time fingerprint of the worker, taken now and written into the handle with the pid, so no reader ever sees
  // a handle without one. Same canonical format as probeProcess (Windows: Get-Process StartTime ToUniversalTime "o";
  // Linux: ps lstart). Anything that is not plain text or cannot be read becomes null, and the handle says so.
  lines.push('fp=""');
  lines.push('if [ -n "$winpid" ]; then if [ "$(uname -s)" = Linux ]; then fp=$(ps -o lstart= -p "$winpid" 2>/dev/null | sed \'s/^ *//;s/ *$//\'); else '
    + `fp=$(powershell.exe -NoProfile -NonInteractive -Command ${quote('$p = Get-Process -Id ')}"$winpid"${quote(' -ErrorAction SilentlyContinue; if ($null -eq $p) { "" } else { $p.StartTime.ToUniversalTime().ToString("o") }')} 2>/dev/null | tr -d '\\r'); fi; fi`);
  lines.push('case "$fp" in \'\'|*[!A-Za-z0-9:.+\\ -]*) fp=\'\';; esac');
  lines.push('if [ -n "$fp" ]; then fpj="\\"$fp\\""; else fpj=null; fi');
  lines.push(`if [ -n "$winpid" ]; then ( set -C; printf '%s,"pid":%s,"fingerprint":%s}\\n' ${quote(prefix)} "$winpid" "$fpj" > ${quote(posixPath(handle.tmp))} ) && mv -f -- ${quote(posixPath(handle.tmp))} ${quote(posixPath(handle.file))}; fi`);
  lines.push('wait "$worker_pid"');
  lines.push('worker_status=$?');
  lines.push('exit "$worker_status"');
  lines.push('');
  return lines.join('\n');
}

/**
 * Builds the spec for one roster kind. Pure: it validates inputs and returns data, nothing runs.
 * Option values are passed as --name=value. Positional values are prompts that begin with literal text,
 * so they can never start with a dash; codex exec also gets a `--` terminator (verified from its help).
 * @param {string} kind one of KINDS
 * @param {{brief: string, worktree: string, title?: string, model?: string, timeout?: string, settings?: string}} opts
 * @param {NodeJS.ProcessEnv} [env] WORKER_ROSTER_FILE, AESOP_STATE_ROOT, AESOP_LAUNCH_TUI
 * @param {{resolve?: (name: string) => {command: string, prefixArgs: string[]}, fs?: typeof realFs}} [deps]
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
  assertWorktree(worktree, deps.fs ?? realFs);
  requireLine(title, 'title');
  if (model !== undefined && kind !== 'agy-interactive') {
    throw new LaunchError('BAD_ARG', `model applies to agy interactive only, not ${kind}`);
  }
  const resolve = deps.resolve ?? ((name) => resolveExecutable(name, { env, avoid: [worktree] }));
  const sha256 = createHash('sha256').update(readFileSync(brief)).digest('hex');
  const prompt = formatFields(layout().pointer, { title, brief, sha256 });
  const logDir = logDirFor(env);
  const safe = title.replace(/[^A-Za-z0-9_-]+/g, '-').replace(/^-+|-+$/g, '').slice(0, 60) || 'worker';
  const logBase = join(logDir, `${kind}-${safe}-${Date.now().toString(36)}-${randomBytes(3).toString('hex')}`);
  const common = {
    kind,
    cwd: worktree,
    env: { AESOP_WORKER_KIND: kind, AESOP_WORKER_BRIEF: brief, AESOP_WORKER_TITLE: title },
    logFile: `${logBase}.log`,
  };

  /** A window: launch_tui.py runs a script that this module writes into a directory it creates for itself. */
  const visible = (name, innerArgs) => {
    const launcher = env.AESOP_LAUNCH_TUI || join(homedir(), 'scripts', 'launch_tui.py');
    if (!existsSync(launcher)) {
      throw new LaunchError('TUI_LAUNCHER_MISSING', `launch_tui.py not found at ${launcher}; set AESOP_LAUNCH_TUI`);
    }
    const py = resolve('python');
    const worker = resolve(name);
    const runId = `run-${randomBytes(16).toString('hex')}`;
    const scriptDir = join(logDir, runId);
    const scriptPath = join(scriptDir, 'launch.sh');
    // The handle lives under the same log directory but outside the run directory, so the EXIT trap removes
    // it explicitly. Its name comes only from the random run id.
    const handleFile = join(logDir, 'handles', `${runId}.json`);
    const tombstoneFile = join(logDir, 'handles', `${runId}.ended.json`);
    return {
      ...common,
      route: 'visible',
      visible: true,
      expectsLauncherExit: true,
      command: py.command,
      args: [...py.prefixArgs, launcher, `--script=${scriptPath}`, `--title=${title}`],
      scriptDir,
      scriptPath,
      runId,
      handleFile,
      handleTmp: `${handleFile}.tmp`,
      tombstoneFile,
      script: {
        program: [worker.command, ...worker.prefixArgs],
        args: innerArgs,
        cwd: worktree,
        trapDir: scriptDir,
        handle: {
          file: handleFile,
          tmp: `${handleFile}.tmp`,
          tombstone: tombstoneFile,
          tombstoneTmp: `${tombstoneFile}.tmp`,
          logFile: common.logFile,
          runId,
          kind,
          title,
        },
      },
    };
  };

  /** A plain process: the resolved command with its prefix args, then the roster arguments. */
  const plain = (name, args) => {
    const r = resolve(name);
    return {
      ...common,
      route: 'process',
      visible: false,
      expectsLauncherExit: false,
      command: r.command,
      args: [...r.prefixArgs, ...args],
    };
  };

  switch (kind) {
    case 'codex-cli':
      return plain('codex', ['exec', '-s', 'workspace-write', `--cd=${worktree}`, '--', prompt]);
    case 'codex-app-headless': {
      const r = resolve('codex');
      return {
        ...common,
        route: 'codex-app',
        visible: false,
        expectsLauncherExit: false,
        lifetime: TUI_BOUND_LIFETIME,
        command: r.command,
        args: [...r.prefixArgs, 'app-server', '--listen', 'stdio://'],
        prompt,
      };
    }
    case 'codex-interactive':
      return visible('codex', ['--yolo', prompt]);
    case 'agy-interactive':
      return visible('agy', [`--prompt-interactive=${prompt}`, `--model=${requireLine(model ?? AGY_DEFAULT_MODEL, 'model')}`]);
    case 'agy-headless': {
      assertSettings(settings);
      const duration = timeout ?? AGY_DEFAULT_TIMEOUT;
      if (typeof duration !== 'string' || !DURATION.test(duration)) {
        throw new LaunchError('BAD_ARG', `timeout must look like 30m, 90s or 2h: ${duration}`);
      }
      return plain('agy', [`--print=${prompt}`, '--output-format=json', `--print-timeout=${duration}`, `--settings=${settings}`]);
    }
    case 'haiku':
      return { kind, via: 'orchestrator', expectsLauncherExit: false, request: { kind, brief, worktree, title, brief_sha256: sha256 } };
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
  for (const key of layout().required) requireLine(request[key], key);
  if (!KINDS.includes(request.kind)) throw new LaunchError('UNKNOWN_KIND', `unknown worker kind "${request.kind}"`);
  const line = formatFields(layout().request, { kind: request.kind, brief: JSON.stringify(request.brief),
    worktree: JSON.stringify(request.worktree), title: JSON.stringify(request.title) });
  if (request.brief_sha256 === undefined) return line;
  if (typeof request.brief_sha256 !== 'string' || !/^[0-9a-f]{64}$/.test(request.brief_sha256)) {
    throw new LaunchError('BAD_ARG', 'invalid brief SHA-256');
  }
  return line + formatFields(layout().digest_suffix, { sha256: request.brief_sha256 });
}

/**
 * Writes a visible spec's script into the directory launchSpec named. Both the directory (mkdir without
 * recursion) and the file (open with the exclusive flag) must be new, so nothing existing is overwritten
 * or followed through a symlink. A pre-existing path is refused with SCRIPT_EXISTS and left untouched.
 * @returns {void}
 */
function writeScriptExclusive(spec) {
  mkdirSync(dirname(spec.handleFile), { recursive: true });
  for (const p of [spec.handleFile, spec.handleTmp, spec.tombstoneFile]) {
    if (existsSync(p)) throw new LaunchError('SCRIPT_EXISTS', `handle file already exists, refusing to write: ${p}`);
  }
  try {
    mkdirSync(spec.scriptDir, { mode: 0o700 });
  } catch (err) {
    if (err.code === 'EEXIST') throw new LaunchError('SCRIPT_EXISTS', `script directory already exists, refusing to write: ${spec.scriptDir}`);
    throw err;
  }
  let fd;
  try {
    fd = openSync(spec.scriptPath, 'wx', 0o700);
  } catch (err) {
    rmSync(spec.scriptDir, { recursive: true, force: true });
    if (err.code === 'EEXIST') throw new LaunchError('SCRIPT_EXISTS', `script file already exists, refusing to write: ${spec.scriptPath}`);
    throw err;
  }
  try {
    const handle = { ...spec.script.handle, startedAt: new Date().toISOString() };
    writeSync(fd, renderShellScript({ ...spec.script, handle }));
  } finally {
    closeSync(fd);
  }
}

/** The last LOG_TAIL_BYTES of a log file, or '' when there is none yet. */
function readLogTail(file) {
  try {
    const text = readFileSync(file, 'utf8');
    return text.length > LOG_TAIL_BYTES ? text.slice(-LOG_TAIL_BYTES) : text;
  } catch {
    return '';
  }
}

/**
 * Watches a fresh child for up to windowMs. Resolves {kind:'exit', code} if it exits first,
 * {kind:'error', error} on a spawn error, or {kind:'running'} when the window ends with the child alive.
 * @returns {Promise<{kind: string, code?: number|null, error?: Error}>}
 */
function observeWindow(child, windowMs) {
  return new Promise((resolve) => {
    let settled = false;
    const done = (outcome) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      child.removeListener?.('exit', onExit);
      child.removeListener?.('error', onError);
      resolve(outcome);
    };
    const onExit = (code) => done({ kind: 'exit', code });
    const onError = (error) => done({ kind: 'error', error });
    const timer = setTimeout(() => done({ kind: 'running' }), windowMs);
    child.on?.('exit', onExit);
    child.on?.('error', onError);
  });
}

/**
 * Starts the spec's process detached, with stdout and stderr going to spec.logFile. For a visible spec it
 * first writes the script exclusively. Then it watches the child for LAUNCH_WINDOW_MS (or deps.windowMs):
 *  - a child still running at the end of the window is a started job, returned as {pid, logFile, kind, startedAt};
 *  - a child that exits inside the window with a non-zero code, or any spawn error (ENOENT included),
 *    returns {failed: true, exitCode, logTail, reason} and the visible script directory is removed;
 *  - a visible launcher that exits 0 inside the window has opened its window, so it is a started job.
 * The worker itself is never waited on beyond the window.
 * @param {object} spec a 'process' or 'visible' spec from launchSpec()
 * @param {{spawn?: Function, now?: () => Date, windowMs?: number}} [deps]
 * @returns {Promise<object>} the job, or the failure object
 * @throws {LaunchError} USE_DRIVER, NOT_A_PROCESS, BAD_ARG or SCRIPT_EXISTS (nothing is spawned)
 */
export async function launch(spec, {
  spawn = nodeSpawn,
  now = () => new Date(),
  windowMs = LAUNCH_WINDOW_MS,
  pruneFs = realPruneFs,
} = {}) {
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
  const visibleSpec = spec.route === 'visible';
  if (visibleSpec) {
    // Pruning is housekeeping: whatever goes wrong in it is logged and the launch goes on.
    // Every skipped entry and every error gets one line. Names and messages come from the filesystem, so line breaks
    // and control characters are replaced first: a hostile name cannot start a second log line.
    const lines = [];
    try {
      const report = pruneTombstones(dirname(spec.handleFile), Date.now(), TOMBSTONE_MAX_AGE_MS, pruneFs);
      for (const s of report.skippedEntries) lines.push(`tombstone prune skipped ${logSafe(s.name)} (${s.kind})`);
      for (const e of report.errors) lines.push(`tombstone prune error ${logSafe(e.name)}: ${logSafe(e.message)}`);
    } catch (err) {
      lines.push(`tombstone prune error prune: ${logSafe(err.message)}`);
    }
    for (const line of lines) {
      try { appendFileSync(spec.logFile, `${line}\n`); } catch { /* log is best effort */ }
    }
    writeScriptExclusive(spec);
  }
  const fail = (exitCode, reason) => {
    if (visibleSpec) rmSync(spec.scriptDir, { recursive: true, force: true });
    return { failed: true, kind: spec.kind, exitCode, logTail: readLogTail(spec.logFile), reason, logFile: spec.logFile };
  };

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
    closeSync(fd);
    return fail(null, `spawn of ${spec.command} threw: ${err.message}`);
  }
  closeSync(fd);
  if (!child) return fail(null, `spawn of ${spec.command} returned no child`);
  child.on?.('error', (err) => {
    try { appendFileSync(spec.logFile, `spawn error: ${err.message}\n`); } catch { /* log is best effort */ }
  });

  const outcome = await observeWindow(child, windowMs);
  if (outcome.kind === 'error') return fail(null, `spawn of ${spec.command} failed: ${outcome.error.message}`);
  if (!Number.isInteger(child.pid)) return fail(null, `spawn of ${spec.command} gave no pid`);
  const startedAt = now().toISOString();
  if (outcome.kind === 'exit') {
    if (outcome.code !== 0) return fail(outcome.code, `${spec.command} exited ${outcome.code} within ${windowMs} ms`);
    if (spec.expectsLauncherExit) {
      // A visible spec's child is launch_tui.py: exit 0 means it opened the window. The worker runs inside that
      // window with no pid this process can track, so no pid is returned (a dead launcher pid must not be recorded).
      return {
        launched: true, tracked: false, handleFile: spec.handleFile, kind: spec.kind, logFile: spec.logFile, launcherExitCode: 0, startedAt,
      };
    }
    return { finished: true, exitCode: 0, logTail: readLogTail(spec.logFile), kind: spec.kind, logFile: spec.logFile, startedAt };
  }
  child.unref?.();
  if (spec.expectsLauncherExit) {
    // Still running at the end of the window: this is the window launcher, not the worker, so it is never returned as `pid`.
    return {
      launched: true, tracked: false, handleFile: spec.handleFile, launcherPid: child.pid, kind: spec.kind, logFile: spec.logFile, startedAt,
    };
  }
  return { pid: child.pid, tracked: true, logFile: spec.logFile, kind: spec.kind, startedAt };
}

/**
 * Start-time fingerprint of one process, in the same format as the job registry (chat/job_control.mjs in PR 1516,
 * matched here by hand, not imported, so this module has no dependency on an unmerged file):
 *   Windows: powershell.exe, Get-Process start time as ToUniversalTime().ToString("o"); "GONE" when absent, "ERR" when unreadable.
 *   Elsewhere: `ps -o lstart= -p <pid>`, the trimmed start-time text.
 * Returns {alive: true, fingerprint} | {alive: false} (positive evidence: the process list was read and the pid is absent)
 * | {alive: null} (the probe failed, or the start time could not be read). A failed probe is never "dead".
 * @param {number} pid
 * @returns {{alive: boolean|null, fingerprint?: string|null}}
 */
export function probeProcess(pid) {
  const win = process.platform === 'win32';
  try {
    if (win) {
      const script = `$p = Get-Process -Id ${pid} -ErrorAction SilentlyContinue; if ($null -eq $p) { "${pid}|GONE" } else { try { "${pid}|" + $p.StartTime.ToUniversalTime().ToString("o") } catch { "${pid}|ERR" } }`;
      const out = execFileSync('powershell.exe', ['-NoProfile', '-NonInteractive', '-Command', script],
        { encoding: 'utf8', timeout: PROBE_TIMEOUT_MS, windowsHide: true, stdio: ['ignore', 'pipe', 'ignore'] });
      for (const line of out.split(/\r?\n/)) {
        const m = /^(\d+)\|(.*)$/.exec(line.trim());
        if (!m || Number(m[1]) !== pid) continue;
        if (m[2] === 'GONE') return { alive: false };
        if (m[2] === 'ERR' || m[2] === '') return { alive: null };
        return { alive: true, fingerprint: m[2] };
      }
      return { alive: null };
    }
    const out = execFileSync('ps', ['-o', 'lstart=', '-p', String(pid)],
      { encoding: 'utf8', timeout: PROBE_TIMEOUT_MS, stdio: ['ignore', 'pipe', 'ignore'] });
    const text = out.trim();
    return text === '' ? { alive: null } : { alive: true, fingerprint: text };
  } catch (err) {
    // ps exits 1 with no output when the pid does not exist: positive evidence it is gone.
    if (!win && err.status === 1 && String(err.stdout ?? '').trim() === '') return { alive: false };
    return { alive: null };
  }
}

/** The tombstone path for a handle: <run id>.json -> <run id>.ended.json, in the same directory. */
function tombstoneOf(handleFile) {
  return handleFile.replace(/\.json$/, '.ended.json');
}

/** The worker-exit line the trap appended to the launcher log for this run, or undefined. */
function findExitLine(logFile, runId) {
  if (!existsSync(logFile)) return undefined;
  for (const line of readFileSync(logFile, 'utf8').split('\n')) {
    if (!line.includes('"type":"worker-exit"')) continue;
    try {
      const rec = JSON.parse(line);
      if (rec.type === 'worker-exit' && rec.runId === runId) return rec;
    } catch { /* not a JSON line */ }
  }
  return undefined;
}

/** The ended result from a tombstone. The exit line in the launcher log is preferred when it exists. */
function endedFromTombstone(tombFile, text) {
  let t;
  try {
    t = JSON.parse(text);
  } catch (err) {
    throw new LaunchError('HANDLE_MALFORMED', `tombstone ${tombFile} is not JSON (${err.message})`);
  }
  const line = typeof t.logFile === 'string' ? findExitLine(t.logFile, t.runId) : undefined;
  const exitCode = line ? (line.exitCode ?? null) : (t.exitCode ?? null);
  const signal = (line ? line.signal : t.signal) ?? null;
  return {
    state: 'ended',
    exitCode,
    signal,
    outcome: exitCode !== null ? 'exit' : signal !== null ? 'signal' : 'unknown',
    endedAt: t.endedAt,
    exitLine: line !== undefined,
  };
}

/** Control characters and Unicode line separators, which must never reach a log line as-is. */
const LOG_UNSAFE = new RegExp('[\\x00-\\x1f\\x7f\\u2028\\u2029]', 'g');
/** Makes a filesystem name or message safe for one log line: each such character becomes '?'. */
function logSafe(text) {
  return String(text).replace(LOG_UNSAFE, '?');
}

/** The filesystem operations pruning uses. Tests inject fakes for symlinks and unreadable entries. */
const realPruneFs = Object.freeze({
  readdir: (dir) => readdirSync(dir),
  lstat: (p) => lstatSync(p),
  rm: (p) => rmSync(p, { force: true }),
});

/**
 * Removes tombstones older than maxAgeMs (by mtime). Only regular files are considered: directories, symlinks and
 * anything else are skipped. Never throws: every problem is returned in `errors`, so pruning cannot break a launch.
 * @param {string} dir the handles directory
 * @param {number} nowMs
 * @param {number} maxAgeMs
 * @param {typeof realPruneFs} [fsOps]
 * @returns {{removed: number, skipped: number, errors: {name: string, message: string}[]}}
 */
export function pruneTombstones(dir, nowMs, maxAgeMs, fsOps = realPruneFs) {
  const result = { removed: 0, skipped: 0, skippedEntries: [], errors: [] };
  let names;
  try {
    names = fsOps.readdir(dir);
  } catch (err) {
    if (err.code !== 'ENOENT') result.errors.push({ name: dir, message: err.message });
    return result;
  }
  for (const name of names) {
    if (!name.endsWith('.ended.json')) continue;
    const file = join(dir, name);
    try {
      const st = fsOps.lstat(file);
      if (!st.isFile()) {
        result.skipped += 1;
        const kind = st.isSymbolicLink?.() ? 'symlink' : st.isDirectory?.() ? 'directory' : 'other';
        result.skippedEntries.push({ name, kind });
        continue;
      }
      if (nowMs - st.mtimeMs > maxAgeMs) {
        fsOps.rm(file);
        result.removed += 1;
      }
    } catch (err) {
      result.errors.push({ name, message: err.message });
    }
  }
  return result;
}

/** Reads a file as text. A read failure (a directory, permissions) is returned, not thrown. */
function readText(file) {
  try {
    return { text: readFileSync(file, 'utf8') };
  } catch (err) {
    return { error: err.code ?? err.message };
  }
}

/** Handle files this process has seen running. Used only when the trap could not write a tombstone. */
const seenHandles = new Set();

/**
 * Reads a visible worker's handle. The generated script writes the handle once the worker has started, and the
 * EXIT trap writes a tombstone and removes the handle when the worker ends.
 *  pending   no handle and no tombstone yet
 *  running   the handle's pid is alive AND its start time equals the fingerprint recorded on the first read
 *  unknown   the pid is alive but its start time cannot be read, or differs from the recorded fingerprint (pid reuse)
 *  ended     a tombstone exists (exitCode, endedAt, exitLine), or the pid is dead
 * The start-time fingerprint is written INTO the handle by the script, with the pid, when the handle is written.
 * A null or missing fingerprint with a live pid is unknown, never running. There is no side file.
 * @param {string} handleFile the handleFile from a visible launch
 * @param {{probe?: (pid: number) => {alive: boolean|null, fingerprint?: string|null}}} [deps]
 * @returns {object} {state, ...}
 * @throws {LaunchError} HANDLE_MALFORMED when a handle or tombstone is present but not valid
 */
export function readHandle(handleFile, { probe = probeProcess } = {}) {
  const tomb = tombstoneOf(handleFile);
  if (existsSync(tomb)) {
    const t = readText(tomb);
    if (t.error !== undefined) return { state: 'unknown', reason: `tombstone ${tomb} cannot be read (${t.error})` };
    return endedFromTombstone(tomb, t.text);
  }
  if (!existsSync(handleFile)) {
    if (seenHandles.has(handleFile)) {
      seenHandles.delete(handleFile);
      return { state: 'ended', exitCode: null, signal: null, outcome: 'unknown', exitLine: false };
    }
    return { state: 'pending' };
  }
  const h = readText(handleFile);
  if (h.error !== undefined) return { state: 'unknown', reason: `handle ${handleFile} cannot be read (${h.error})` };
  let obj;
  try {
    obj = JSON.parse(h.text);
  } catch (err) {
    throw new LaunchError('HANDLE_MALFORMED', `handle ${handleFile} is not JSON (${err.message})`);
  }
  if (!obj || !Number.isInteger(obj.pid) || obj.pid <= 0 || typeof obj.kind !== 'string' || typeof obj.title !== 'string') {
    throw new LaunchError('HANDLE_MALFORMED', `handle ${handleFile} lacks a valid pid, kind or title`);
  }
  if (obj.fingerprint !== undefined && obj.fingerprint !== null && typeof obj.fingerprint !== 'string') {
    throw new LaunchError('HANDLE_MALFORMED', `handle ${handleFile} has a fingerprint that is not text or null`);
  }
  const now = probe(obj.pid);
  if (now.alive === false) return { state: 'ended', exitCode: null, signal: null, outcome: 'unknown', exitLine: false };
  if (now.alive !== true || typeof now.fingerprint !== 'string' || now.fingerprint === '') {
    return { state: 'unknown', reason: 'the pid is alive but its start time could not be read' };
  }
  // The fingerprint was written into the handle by the script, with the pid. Null or missing means it was never
  // captured, and a live pid with no fingerprint is never reported as running.
  const recorded = typeof obj.fingerprint === 'string' ? obj.fingerprint : null;
  if (recorded === null) {
    return { state: 'unknown', reason: 'the handle has no start-time fingerprint, so the live pid cannot be confirmed as the worker' };
  }
  if (now.fingerprint !== recorded) {
    return { state: 'unknown', reason: 'the pid is alive but is a different process than the recorded worker (start time differs)' };
  }
  seenHandles.add(handleFile);
  return { state: 'running', pid: obj.pid, startedAt: obj.startedAt, kind: obj.kind, title: obj.title, runId: obj.runId };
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
    const decoder = new TextDecoder('utf-8', { fatal: true });
    child.stdout.on('data', (chunk) => {
      try { buffer += decoder.decode(Buffer.from(chunk), { stream: true }); }
      catch { finish(new LaunchError('MALFORMED_REPLY', 'invalid app-server UTF-8')); return; }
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
        if (typeof threadId !== 'string' || !threadId.trim() || LINE_BREAK.test(threadId)) {
          finish(new LaunchError('MALFORMED_REPLY', 'thread/start reply has no thread.id'));
          return;
        }
        ask(3, 'turn/start', { threadId, input: [{ type: 'text', text: spec.prompt }] }, (turn) => {
          if (typeof turn?.turn?.id !== 'string' || !turn.turn.id.trim() || LINE_BREAK.test(turn.turn.id)) {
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
 * Launches a codex-app spec: spawns `codex app-server --listen stdio://` (shell:false, detached, stderr to
 * the log file) and runs the JSON-RPC handshake that starts a thread with the pointer prompt.
 * Lifetime: the JSON-RPC channel is the child's stdin and stdout pipes, which cannot be redirected to a
 * file after spawn. The server exits when its stdin closes, which happens when the launching process exits
 * (observed live). So the worker lives only while the TUI is open; the spec says so in its `lifetime` field.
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
