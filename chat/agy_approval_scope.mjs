/**
 * Interactive-only scope filter for chat/agy_approval_hook.mjs.
 * Passes through headless `agy -p` / `--print` / `acp` / auto modes and non-prompting
 * interactive calls untouched while queueing interactive prompts for TUI approval.
 * Node stdlib only; never imports ui/.
 *
 * @module chat/agy_approval_scope
 */

import { existsSync, lstatSync, readFileSync, realpathSync, statSync } from 'node:fs';
import { homedir } from 'node:os';
import { basename, dirname, join, sep, win32 } from 'node:path';

const PATH_APPROVAL_TOOLS = new Set([
  'write_file',
  'edit_file',
  'write_to_file',
  'replace_file_content',
  'multi_replace_file_content',
]);
const CMD_APPROVAL_TOOLS = new Set(['run_command', 'run_shell_command', 'shell', 'bash']);
export const DEFAULT_HOOK_MATCHER = [...CMD_APPROVAL_TOOLS, ...PATH_APPROVAL_TOOLS].join('|');
const SHELL_CHAIN_RE = /[&;|`\r\n><()]/;
const AGY_VALUE_FLAGS = new Set([
  '--add-dir', '--agent', '--conversation', '-r', '--resume', '--effort',
  '--input-format', '--json-schema', '--log-file', '--mode', '--model',
  '--output-format', '--print-timeout', '--project', '--prompt-interactive',
  '-i', '--settings',
]);

function homeOf(env = process.env) {
  return env.HOME || env.USERPROFILE || homedir();
}

export function isTruthyFlag(val) {
  return /^(?:1|true|yes|on)$/i.test(String(val ?? '').trim());
}

export function agySettingsPath(env = process.env) {
  const raw = env && typeof env.AESOP_AGY_SETTINGS_PATH === 'string' ? env.AESOP_AGY_SETTINGS_PATH.trim() : '';
  if (raw) return raw;
  return join(homeOf(env), '.gemini', 'antigravity-cli', 'settings.json');
}

export function loadAgySettings(env = process.env) {
  const file = agySettingsPath(env);
  try {
    if (!existsSync(file)) return {};
    const parsed = JSON.parse(readFileSync(file, 'utf8'));
    return parsed && typeof parsed === 'object' && !Array.isArray(parsed) ? parsed : {};
  } catch {
    return {};
  }
}

/** Splits a shell/Windows command line while respecting single and double quotes. */
export function tokenizeCommandLine(cmdline, { platform } = {}) {
  const s = String(cmdline ?? '');
  const hasExplicitPlatform = typeof platform === 'string' && platform !== '';
  const isWinExe = /^\s*(?:"[^"\r\n]*\.exe"|[^\s"']*\.exe)(?=\s|$)/i.test(s);
  const allowSingleQuote = hasExplicitPlatform
    ? platform !== 'win32'
    : process.platform !== 'win32' && !isWinExe;
  const tokens = [];
  let cur = '';
  let inToken = false;
  let quote = '';
  for (let i = 0; i < s.length; i += 1) {
    const ch = s[i];
    if (quote) {
      if (ch === quote) {
        quote = '';
      } else if (quote === '"' && ch === '\\' && i + 1 < s.length && (s[i + 1] === '"' || s[i + 1] === '\\')) {
        cur += s[i + 1];
        i += 1;
      } else {
        cur += ch;
      }
      continue;
    }
    if (ch === '"' || (allowSingleQuote && ch === "'")) {
      quote = ch;
      inToken = true;
      continue;
    }
    if (/\s/.test(ch)) {
      if (inToken) {
        tokens.push(cur);
        cur = '';
        inToken = false;
      }
      continue;
    }
    cur += ch;
    inToken = true;
  }
  if (inToken) tokens.push(cur);
  return tokens;
}

function isHeadlessAgySingleLine(cmdline, opts) {
  const tokens = tokenizeCommandLine(cmdline, opts);
  if (tokens.length === 0) return null;
  if (!/^(?:.*[\\/])?agy(?:\.exe)?$/i.test(tokens[0])) return null;
  let seenFirstPositional = false;
  for (let i = 1; i < tokens.length; i += 1) {
    const tok = tokens[i];
    if (tok === '--') break;
    if (tok === '-p' || tok === '--print' || tok === '--prompt' || tok === '--dangerously-skip-permissions') {
      return true;
    }
    if (tok.startsWith('--print=') || tok.startsWith('--prompt=')) return true;
    if (tok.startsWith('--mode=')) {
      if (tok.slice('--mode='.length).toLowerCase() === 'auto') return true;
      continue;
    }
    if (tok === '--mode') {
      const val = tokens[i + 1];
      if (typeof val === 'string' && val.toLowerCase() === 'auto') return true;
      if (i + 1 < tokens.length) i += 1;
      continue;
    }
    if (AGY_VALUE_FLAGS.has(tok)) {
      if (i + 1 < tokens.length) i += 1;
      continue;
    }
    if (tok.startsWith('-')) continue;
    if (!seenFirstPositional) {
      seenFirstPositional = true;
      if (tok.toLowerCase() === 'acp') return true;
    }
  }
  return false;
}

/**
 * Returns true when the nearest agy command line indicates non-interactive / headless agy execution
 * (`agy -p`, `--print`, `--prompt`, `--dangerously-skip-permissions`, `--mode auto`, or `agy acp`).
 */
export function isHeadlessAgyCommandLine(cmdline, opts) {
  // Only the platform probe knows process boundaries. A quoted argument
  // may contain a newline followed by what looks like a new invocation.
  for (const line of Array.isArray(cmdline) ? cmdline : [cmdline]) {
    const headless = isHeadlessAgySingleLine(line, opts);
    if (headless !== null) return headless;
  }
  return false;
}

function absoluteScopePath(rawPath, cwd = '') {
  if (!rawPath || rawPath !== rawPath.trim() || rawPath.includes('\0')) return '';
  // A drive-relative path depends on per-drive state. Rooted backslashes and
  // UNC/device paths also cannot be resolved against a workspace directory.
  if (/^[A-Za-z]:(?![\\/])|^\\|^\/[\\/]/.test(rawPath)) return '';
  let path = rawPath;
  if (!win32.isAbsolute(path)) {
    const base = absoluteScopePath(cwd);
    if (!base) return '';
    path = `${base}/${path}`;
  }
  // A literal POSIX backslash must never create a directory boundary.
  if (!/^[A-Za-z]:/.test(path) && path.includes('\\')) return '';
  return path;
}

function normalizeScopePath(rawPath, cwd = '') {
  let path = absoluteScopePath(rawPath, cwd);
  if (!path) return '';
  const drive = /^[A-Za-z]:/.test(path);
  // A Windows payload on POSIX has no corresponding local drive.
  if (drive && process.platform !== 'win32') {
    return win32.normalize(path).replace(/\\/g, '/').toLowerCase();
  }

  try {
    // POSIX follows links before '..'. Windows can collapse the pair first,
    // so queue ambiguous junction traversals before normalizing them away.
    if (process.platform === 'win32') {
      const rootPrefix = drive ? path.slice(0, 2) : '';
      const rest = drive ? path.slice(2) : path;
      const segs = rest.split(/[\\/]+/).filter((s) => s !== '' && s !== '.');
      const lastDotDot = segs.lastIndexOf('..');
      if (lastDotDot !== -1) {
        const prefix = [];
        for (let i = 0; i <= lastDotDot; i++) {
          if (segs[i] === '..') {
            if (prefix.length > 0) prefix.pop();
          } else {
            prefix.push(segs[i]);
            const probe = rootPrefix ? `${rootPrefix}\\${prefix.join('\\')}` : `\\${prefix.join('\\')}`;
            if (lstatSync(probe).isSymbolicLink()) return '';
          }
        }
      }
      path = win32.normalize(path);
    } else {
      // A trailing slash makes lstat follow the final symlink. Strip empty
      // components so the same holds for each ancestor of 'link//new'.
      path = '/' + path.split('/').filter(Boolean).join('/');
    }
    const missing = [];
    while (!lstatSync(path, { throwIfNoEntry: false })) {
      const parent = dirname(path);
      const name = basename(path);
      if (parent === path || name === '..') return '';
      missing.push(name);
      path = parent;
    }
    // lstat sees a dangling link. Its failed realpath must queue the edit
    // instead of treating that link as another missing component.
    const real = realpathSync.native(path);
    if (missing.length && !statSync(real).isDirectory()) return '';
    const target = join(real, ...missing.reverse()).split(sep).join('/');
    return drive ? target.toLowerCase() : target;
  } catch {
    return '';
  }
}

function isPathInsideRoot(targetPath, rootPath) {
  if (!targetPath || !rootPath) return false;
  const cleanRoot = rootPath.length > 1 && !/^[a-z]:\/$/.test(rootPath) ? rootPath.replace(/\/+$/, '') : rootPath;
  if (targetPath === cleanRoot) return true;
  const sep = cleanRoot.endsWith('/') ? '' : '/';
  return targetPath.startsWith(`${cleanRoot}${sep}`);
}

function matchesAllowCommandRule(rule, cmdline) {
  if (typeof rule !== 'string') return false;
  const m = rule.trim().match(/^command\((.*)\)$/s);
  if (!m) return false;
  const pattern = m[1].trim();
  const cmd = cmdline.trim();
  if (!pattern || !cmd) return false;
  if (pattern.endsWith(':*')) {
    const prefix = pattern.slice(0, -2).trim();
    if (!prefix || SHELL_CHAIN_RE.test(cmd)) return false;
    return cmd === prefix || cmd.startsWith(`${prefix} `) || cmd.startsWith(`${prefix}\t`);
  }
  return cmd === pattern;
}

/**
 * Classifies whether a PreToolUse invocation would prompt in interactive agy and therefore
 * belongs in the TUI approval queue, or passes through `{}` untouched.
 */
export function classifyApprovalScope(payload, { env = process.env, settings, parentCommandLine } = {}) {
  if (
    isTruthyFlag(env.AESOP_AGY_APPROVAL_PASSTHROUGH)
    || isTruthyFlag(env.AESOP_AGY_HEADLESS)
    || isTruthyFlag(env.AGY_HEADLESS)
    || isTruthyFlag(env.ANTIGRAVITY_HEADLESS)
  ) {
    return { queue: false, reason: 'headless-env' };
  }
  const p = payload && typeof payload === 'object' ? payload : {};
  const modeStr = String(p.mode ?? p.executionMode ?? '').trim();
  const approvalModeStr = String(p.approvalMode ?? '').trim();
  if (
    p.headless === true
    || p.nonInteractive === true
    || p.printMode === true
    || p.dangerouslySkipPermissions === true
    || /^(?:print|headless|non[-_]?interactive|auto|yolo)$/i.test(modeStr)
    || /^(?:auto|bypass|never|skip)$/i.test(approvalModeStr)
  ) {
    return { queue: false, reason: 'headless-payload' };
  }
  const parentCmd = parentCommandLine !== undefined ? parentCommandLine : env.AESOP_AGY_PARENT_CMDLINE;
  if (parentCmd && isHeadlessAgyCommandLine(parentCmd)) {
    return { queue: false, reason: 'headless-parent-argv' };
  }

  const tc = p.toolCall && typeof p.toolCall === 'object' ? p.toolCall : {};
  const toolName = String(tc.name ?? '').trim().toLowerCase();
  const args = tc.args && typeof tc.args === 'object' && !Array.isArray(tc.args) ? tc.args : {};
  if (args.requiresApproval === true || (args.BypassSandbox === true && !CMD_APPROVAL_TOOLS.has(toolName))) {
    return { queue: true, reason: 'explicit-approval-tool' };
  }
  const cfg = settings && typeof settings === 'object' ? settings : loadAgySettings(env);

  if (CMD_APPROVAL_TOOLS.has(toolName)) {
    const rawCmd = args.CommandLine ?? args.command ?? args.cmd;
    if (typeof rawCmd !== 'string' || !rawCmd.trim() || rawCmd.includes('\0')) {
      return { queue: true, reason: 'invalid-command' };
    }
    const needsPrompt = args.BypassSandbox === true || args.SafeToAutoRun === false;
    if (!needsPrompt) return { queue: false, reason: 'sandboxed-command' };
    const allowList = Array.isArray(cfg.permissions?.allow) ? cfg.permissions.allow : [];
    if (allowList.some((rule) => matchesAllowCommandRule(rule, rawCmd))) {
      return { queue: false, reason: 'settings-allow' };
    }
    return { queue: true, reason: 'elevated-command' };
  }

  if (PATH_APPROVAL_TOOLS.has(toolName)) {
    const targetRaw = args.Path ?? args.TargetFile ?? args.AbsolutePath ?? args.path ?? args.file_path ?? '';
    if (typeof targetRaw !== 'string' || targetRaw.trim() === '') {
      return { queue: true, reason: 'missing-target-path' };
    }
    const cwd = typeof p.cwd === 'string' ? p.cwd : '';
    const targetNorm = normalizeScopePath(targetRaw, cwd);
    if (!targetNorm) return { queue: true, reason: 'unresolved-target-path' };
    if (cfg.allowNonWorkspaceAccess === true) {
      return { queue: false, reason: 'allow-non-workspace-access' };
    }
    const rootsRaw = [];
    if (Array.isArray(p.workspacePaths) && p.workspacePaths.length > 0) {
      for (const wp of p.workspacePaths) {
        if (typeof wp === 'string' && wp.trim() !== '') rootsRaw.push(wp);
      }
    } else if (cwd.trim() !== '') {
      rootsRaw.push(cwd);
    }
    if (Array.isArray(cfg.trustedWorkspaces)) {
      for (const tw of cfg.trustedWorkspaces) {
        if (typeof tw === 'string' && tw.trim() !== '') rootsRaw.push(tw);
      }
    }
    const allowedRoots = rootsRaw.map((r) => normalizeScopePath(r)).filter(Boolean);
    if (allowedRoots.some((root) => isPathInsideRoot(targetNorm, root))) {
      return { queue: false, reason: 'in-workspace-edit' };
    }
    return { queue: true, reason: 'outside-workspace-edit' };
  }

  return { queue: false, reason: 'non-prompting-tool' };
}
