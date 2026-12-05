#!/usr/bin/env node

const fs = require('fs');
const path = require('path');
const os = require('os');
const readline = require('readline');
const { execSync, execFile } = require('child_process');
// The one TTY decision for the stdio pipeline (stdio/tty.mjs re-exports it as the ESM seam).
const { detectMode } = require('../stdio/tty-decision.js');

/**
 * Translate a spawnSync result into the exit code this CLI should propagate.
 *
 * FAIL CLOSED. spawnSync reports `status: null` (with `error` undefined) whenever the
 * child was terminated by a signal rather than exiting on its own -- SIGTERM/SIGKILL from
 * an operator, an OOM killer, or a CI job cancellation. The previous `result.status || 0`
 * collapsed that null to 0, so a signal-killed child reported SUCCESS. Every
 * `aesop <namespace> <verb>` dispatch shares this propagator, so a killed
 * `aesop gate secret-scan` looked like a passing secret gate.
 *
 * A child that never ran to completion produced no verdict; the only safe verdict is
 * failure. Real exit codes (including 0) are propagated verbatim.
 *
 * @param {{status?: number|null, signal?: string|null, error?: Error}} result spawnSync result
 * @returns {number} exit code to propagate (2 when the outcome is unknown)
 */
function exitCodeFromSpawnResult(result) {
  if (!result) return 2;
  if (result.error) return 2;
  if (typeof result.status !== 'number') return 2;  // null => signal-killed, undefined => unknown
  return result.status;
}

// When required as a module (tests), export the pure helpers instead of running the CLI.
if (require.main !== module) {
  module.exports = { exitCodeFromSpawnResult };
  return;
}

const args = process.argv.slice(2);
const helpFlag = args.includes('--help') || args.includes('-h');
const forceFlag = args.includes('--force');
const yesFlag = args.includes('--yes');
const noSkillsFlag = args.includes('--no-skills');
const installDepsFlag = args.includes('--install-deps');

// Python dispatch table: namespace -> { verb -> script_path }
const pythonNamespaces = {
  lint: {
    encoding: 'tools/encoding_lint.py',
    claudemd: 'tools/claudemd_lint.py',
    commit: 'tools/commit_lint.py',
    deadcode: 'tools/dead_code_check.py',
    docstring: 'tools/docstring_check.py',
    filesize: 'tools/file_size_lint.py',
    imports: 'tools/import_cycle_check.py',
    todos: 'tools/todo_tracker.py',
    bash: 'tools/bash_guard_check.py'
  },
  gate: {
    'secret-scan': 'tools/secret_scan.py',
    dispatch: 'tools/dispatch_lint.py',
    'spec-contract': 'tools/spec_contract_validator.py',
    portability: 'tools/portability_check.py',
    stateapi: 'tools/stateapi_lint.py',
    subprocess: 'tools/subprocess_guard.py',
    watcher: 'tools/watcher_linter.py',
    metrics: 'tools/metrics_gate.py'
  },
  verify: {
    dashboard: 'tools/verify_dash.py',
    'activity-filter': 'tools/verify_activity_filter.py',
    'cost-panel': 'tools/verify_cost_panel.py',
    'dispatch-panel': 'tools/verify_dispatch_panel.py',
    'failure-drilldown': 'tools/verify_failure_drilldown.py',
    prboard: 'tools/verify_prboard.py',
    scorecards: 'tools/verify_scorecards.py',
    'submit-encoding': 'tools/verify_submit_encoding.py',
    'wave-telemetry': 'tools/verify_wave_telemetry.py',
    'test-coverage': 'tools/verify_test_coverage.py',
    counts: 'tools/verify_test_suite_count.py'
  },
  wave: {
    check: 'driver/wave_checks.py',
    preflight: 'tools/wave_preflight.py',
    'manifest-lint': 'tools/wave_manifest_lint.py',
    template: 'tools/wave_templates.py',
    scorecard: 'tools/wave_scorecard.py',
    resume: 'tools/wave_resume.py'
  },
  state: {
    query: 'tools/state_query.py',
    rebuild: 'tools/state_rebuild.py',
    verify: 'tools/state_md_verifier.py',
    ensure: 'tools/ensure_state.py'
  },
  tracker: {
    autoclose: 'tools/tracker_autoclose.py',
    guard: 'tools/tracker_guard.py',
    reconcile: 'tools/tracker_reconcile.py'
  },
  cost: {
    ceiling: 'tools/cost_ceiling.py',
    projection: 'tools/cost_projection.py',
    forecast: 'tools/cost_forecast.py',
    econ: 'tools/cost_econ.py'
  },
  bench: {
    run: 'tools/bench_runner.py',
    results: 'tools/bench_results_cache.py'
  },
  health: {
    check: 'tools/healthcheck.py',
    score: 'tools/health_score.py',
    incidents: 'tools/incident_report.py',
    stall: 'tools/stall_check.py'
  },
  transcript: {
    timeline: 'tools/transcript_timeline.py',
    replay: 'tools/transcript_replay.py',
    digest: 'tools/transcript_digest.py'
  }
};

// Every flag the Node-level CLI documents (see printHelp and the runtime commands).
// Anything else starting with "-" is a typo and is rejected before any filesystem work.
// Python namespace dispatch (`aesop <namespace> <verb> ...`) is exempt: its arguments
// pass through untouched to the tool.
const DOCUMENTED_FLAGS = new Set([
  '--help', '-h', '--version', '-v',
  '--force', '--yes', '--no-skills', '--install-deps', '--no-git',
  '--name', '--domains', '--repos', '--repo-urls',
  '--ci-mode', '--self-hosted-labels', '--json', '--demo',
  '--repo', '--labels', '--instances', '--install-root', '--dry-run', '--set-fork-policy', '--global',
  '--chat-default'
]);

// Top-level gate: --version/-v and unknown-flag rejection. Runs before any filesystem work.
const VERSION = require('../package.json').version;
// With a TTY on both stdin and stdout, a bare `aesop` scaffolds (wizard). Without one it is the
// stdio filter, never a scaffold. This is the only TTY decision in the CLI (detectMode).
const interactiveSession = detectMode({ stdin: process.stdin, stdout: process.stdout }) === 'interactive';
// Stdio pipeline dispatch: `aesop pipe [stdio flags]`, and a bare `aesop` with no TTY on
// stdin/stdout (a filter, never a scaffold). Its flags pass through untouched, like Python dispatch.
// Interactive chat: `aesop chat`, or a bare `aesop` on a TTY when --chat-default or AESOP_DEFAULT=chat
// is set. A bare `aesop` on a non-TTY stays the pipe filter whatever those say.
const bareArgs = args.filter((arg) => arg !== '--chat-default');
const isBareInvocation = bareArgs.length === 0;
// A bare invocation on a TTY opens chat only through shouldEnterChat (the bareTtyEntry block below the chat verb).
const isChatDispatch = args[0] === 'chat';
const isPipeDispatch = args[0] === 'pipe' || (isBareInvocation && !interactiveSession);
// Auth and model verbs (auth/cli.mjs). Their arguments pass through untouched; they never scaffold.
const isAuthDispatch = args[0] === 'auth' || args[0] === 'model';
// One-shot offload to a local model: `aesop ask` (chat/ask.mjs). Its flags pass through untouched.
const isAskDispatch = args[0] === 'ask';
// Peer-bus post (`aesop post`) and roster/routing CLI (`aesop peers`) live in chat/peer_bus.mjs.
const isPostDispatch = args[0] === 'post';
const isPeersDispatch = args[0] === 'peers';
const isNamespaceDispatch = isPipeDispatch || isChatDispatch || isAuthDispatch || isAskDispatch || isPostDispatch || isPeersDispatch || (args.length >= 1 && Object.prototype.hasOwnProperty.call(pythonNamespaces, args[0]));
// Auth/model verbs: AUTH_CLI answers `auth ...` and `model ...` with the inherited stdio.
const AUTH_CLI = path.join(__dirname, '..', 'auth', 'cli.mjs');
/**
 * Run auth/cli.mjs synchronously with inherited stdio and exit with its code (fail closed on signal or spawn error).
 * @param {string[]} childArgs argv for auth/cli.mjs
 */
function runAuthChild(childArgs) {
  const { spawnSync } = require('child_process');
  if (!fs.existsSync(AUTH_CLI)) {
    console.error(`Error: auth CLI not found at ${AUTH_CLI}`);
    process.exit(2);
  }
  const result = spawnSync(process.execPath, [AUTH_CLI, ...childArgs], {
    stdio: 'inherit',
    windowsHide: true,
  });
  if (result.error) {
    console.error(`Error spawning ${process.execPath}: ${result.error.message}`);
    process.exit(2);
  }
  process.exit(exitCodeFromSpawnResult(result));
}

// Control records have one channel: the declared stream-json pipe. `--control` or `--control=<x>` is
// refused on every path (auth, model, pipe and namespace dispatch alike) before any other gate runs.
// This file is CommonJS and cannot import the ESM predicate (hasControlFlag, stdio/pipe.mjs) synchronously,
// so it only routes: the whole argv goes to the auth child, which applies hasControlFlag and prints the
// bare CONTROL_CHANNEL_MESSAGE line. The line and the predicate each have exactly one copy, in stdio/pipe.mjs.
if (args.some((arg) => arg === '--control' || arg.startsWith('--control='))) {
  runAuthChild(args);
}

if (args[0] === 'report') {
  import('../chat/report.mjs').then(mod => mod.runReport(args.slice(1)))
    .then(code => { process.exitCode = code; })
    .catch(err => { console.error(err.message); process.exitCode = 2; });
  return;
}

if (args[0] === 'excerpt') {
  return require('./excerpt').run(args.slice(1));
}

if (!isNamespaceDispatch) {
  if (args.includes('--version') || args.includes('-v')) {
    console.log(VERSION);
    process.exit(0);
  }
  // The unknown flag is never echoed: a pasted key may sit in argv.
  if (args.some((arg) => arg.startsWith('-') && !DOCUMENTED_FLAGS.has(arg))) {
    console.error('unknown option');
    printHelp(console.error);
    process.exit(2);
  }
}

if (isAuthDispatch) {
  runAuthChild(args);
}

// Stdio pipeline: runs before any scaffolding or filesystem work. stdio: 'inherit' so the bytes
// flow untouched (no output buffering); the child's exit code is propagated, and a signal or
// spawn failure maps to 2 through exitCodeFromSpawnResult.
if (isPipeDispatch) {
  if (args.length === 0) {
    // The one stderr line a bare non-TTY run writes at entry. stdout stays payload-only.
    console.error('aesop: no TTY detected, reading stdin as a pipe; run wizard to scaffold');
  }
  const stdioCli = path.join(__dirname, '..', 'stdio', 'cli.mjs');
  if (!fs.existsSync(stdioCli)) {
    console.error(`Error: stdio pipeline not found at ${stdioCli}`);
    process.exit(2);
  }
  const pipeArgs = args[0] === 'pipe' ? args.slice(1) : [];
  const { spawnSync } = require('child_process');
  // Preload auth/cli.mjs so the control-op registry answers control records on the stream-json channel.
  // stdio/ cannot import auth/ itself (zero-dependency gate), so the composition root wires it here.
  const authPreload = require('url').pathToFileURL(path.join(__dirname, '..', 'auth', 'cli.mjs')).href;
  const result = spawnSync(process.execPath, ['--import', authPreload, stdioCli, ...pipeArgs], { stdio: 'inherit', windowsHide: true });
  if (result.error) {
    console.error(`Error spawning ${process.execPath}: ${result.error.message}`);
  } else if (typeof result.status !== 'number') {
    console.error(`Error: stdio pipeline was terminated by ${result.signal || 'an unknown signal'} without producing an exit code.`);
  }
  process.exit(exitCodeFromSpawnResult(result));
}

// One-shot ask: dynamic-imports chat/ask.mjs and returns its code through process.exitCode (0 ok, 2 usage,
// 3 unreachable, 4 provider error, 5 timeout, 6 boundary refused). Works with no TTY; stdout is the answer only.
if (isAskDispatch) {
  const askCli = path.join(__dirname, '..', 'chat', 'ask.mjs');
  import(require('url').pathToFileURL(askCli).href)
    .then((mod) => mod.runAsk({
      argv: args.slice(1),
      stdin: process.stdin,
      stdout: process.stdout,
      stderr: process.stderr,
      env: process.env,
    }))
    .then((code) => {
      process.exitCode = code;
    })
    .catch((err) => {
      console.error(`Error: ask failed: ${err && err.message ? err.message : err}`);
      process.exitCode = 2;
    });
  return;
}

// Peer post (`aesop post`) and peer roster/routing (`aesop peers`) live in chat/peer_bus.mjs.
if (isPostDispatch || isPeersDispatch) {
  const peerBus = path.join(__dirname, '..', 'chat', 'peer_bus.mjs');
  const entry = isPeersDispatch ? 'peersCli' : 'postCli';
  import(require('url').pathToFileURL(peerBus).href)
    .then((mod) => mod[entry]({
      argv: args.slice(1),
      env: process.env,
      stdout: process.stdout,
      stderr: process.stderr,
    }))
    .then((code) => {
      process.exitCode = code;
    })
    .catch((err) => {
      console.error(`Error: ${args[0]} failed: ${err && err.message ? err.message : err}`);
      process.exitCode = 2;
    });
  return;
}

// Interactive chat: dynamic-imports chat/cli.mjs (ESM, so import() from this CommonJS file) and
// returns the exit code through process.exitCode, so stdout and stdin teardown finish first.
if (isChatDispatch) {
  const chatCli = path.join(__dirname, '..', 'chat', 'cli.mjs');
  if (!fs.existsSync(chatCli)) {
    console.error(`Error: chat not found at ${chatCli}`);
    process.exit(2);
  }
  const chatArgs = args[0] === 'chat' ? args.slice(1) : [];
  import(require('url').pathToFileURL(chatCli).href)
    .then((mod) => mod.runChat({
      argv: chatArgs,
      stdin: process.stdin,
      stdout: process.stdout,
      stderr: process.stderr,
      env: process.env,
    }))
    .then((code) => {
      process.exitCode = code;
    })
    .catch((err) => {
      console.error(`Error: chat failed: ${err && err.message ? err.message : err}`);
      process.exitCode = 2;
    });
  return;
}

// Bare TTY entry: shouldEnterChat in chat/cli.mjs is the ONE chat-entry decider (no predicate is
// re-derived here). It is ESM, so it is loaded with import() and the answer is async. The scaffold
// (startScaffold: target dir, template copy, wizard) therefore runs only in the continuation below,
// so a bare TTY invocation that enters chat never touches the scaffold. Off a TTY, bareTtyEntry is
// false and the scaffold is called synchronously, as before.
const bareTtyEntry = isBareInvocation && interactiveSession;
if (bareTtyEntry) {
  const chatCli = path.join(__dirname, '..', 'chat', 'cli.mjs');
  import(require('url').pathToFileURL(chatCli).href)
    .then((chatMod) => {
      if (chatMod.shouldEnterChat({ interactive: interactiveSession, args, env: process.env })) {
        return chatMod.runChat({
          argv: [],
          stdin: process.stdin,
          stdout: process.stdout,
          stderr: process.stderr,
          env: process.env,
        }).then((code) => {
          process.exitCode = code;
        }, (err) => {
          console.error(`Error: chat failed: ${err && err.message ? err.message : err}`);
          process.exitCode = 2;
        });
      }
      startScaffold();
      return undefined;
    }, (err) => {
      console.error(`Error: chat failed to load: ${err && err.message ? err.message : err}`);
      process.exitCode = 2;
    }).catch((err) => {
      // Error boundary for the onOk continuation: a synchronous throw from shouldEnterChat or
      // startScaffold lands here as one stderr line with no stack, and exits 2.
      console.error(`Error: ${err && err.message ? err.message : err}`);
      process.exitCode = 2;
    });
}

// Helper: resolve Python interpreter (try python3 then python)
function resolvePythonInterpreter() {
  for (const interpreter of ['python3', 'python']) {
    try {
      // Verify it actually executes and outputs something
      execSync(`${interpreter} --version`, { stdio: 'pipe', timeout: 2000, windowsHide: true });
      return interpreter;
    } catch (e) {
      // This interpreter doesn't work; try next
    }
  }
  return null;
}

// Check for Python dispatch (namespace pattern; activate for both valid and invalid verbs)
if (args[0] === 'wave' && args[1] === 'flat') {
  require('../skills/buildsystem/flat-host.cjs').main(args.slice(2))
    .then(code => { process.exitCode = code; })
    .catch(err => { console.error(err.message); process.exitCode = 2; });
  return;
}
const isPythonDispatch = args.length >= 1 && pythonNamespaces[args[0]];

if (isPythonDispatch && args.length >= 1) {
  const namespace = args[0];
  let verb = args[1];

  // Check for namespace-level --help (no verb, or verb is --help/-h)
  if (!verb || verb === '--help' || verb === '-h' || args.includes('--help') || args.includes('-h')) {
    if (args.length === 1 || verb === '--help' || verb === '-h' || (args.length >= 2 && (args[1] === '--help' || args[1] === '-h'))) {
      const verbs = Object.keys(pythonNamespaces[namespace]);
      console.log(`Usage: aesop ${namespace} <verb> [args...]\n`);
      console.log(`aesop ${namespace} — Available verbs:\n`);
      if (namespace === 'wave') console.log('  aesop wave flat --manifest <trusted-manifest.json>\n');
      verbs.forEach(v => {
        const scriptPath = pythonNamespaces[namespace][v];
        console.log(`  aesop ${namespace} ${v}`);
        console.log(`    → ${scriptPath}\n`);
      });
      process.exit(0);
    }
  }

  // Require verb for Python dispatch
  if (!verb) {
    console.error(`Error: Missing verb for namespace 'aesop ${namespace}'`);
    const validVerbs = Object.keys(pythonNamespaces[namespace]);
    console.error(`Valid verbs: ${validVerbs.join(', ')}`);
    console.error(`\nUsage: aesop ${namespace} <verb> [args...]`);
    console.error(`Help:  aesop ${namespace} --help`);
    process.exit(2);
  }

  // Dispatch to Python script if verb is valid
  if (pythonNamespaces[namespace][verb]) {
    const scriptPath = path.join(__dirname, '..', pythonNamespaces[namespace][verb]);

    // Verify script exists
    if (!fs.existsSync(scriptPath)) {
      console.error(`Error: Script not found at ${scriptPath}`);
      process.exit(2);
    }

    // Resolve Python interpreter
    const pythonInterp = resolvePythonInterpreter();
    if (!pythonInterp) {
      console.error('Error: Python interpreter not found. Please install Python 3 or Python.');
      console.error('Tried: python3, python');
      process.exit(2);
    }

    // Collect all remaining args after namespace and verb
    const scriptArgs = args.slice(2);

    // Spawn Python script with inherited stdio and propagate exit code
    const { spawnSync } = require('child_process');
    const result = spawnSync(pythonInterp, [scriptPath, ...scriptArgs], {
      stdio: 'inherit',
      timeout: 600000,  // 10 min timeout
      windowsHide: true
    });

    // Propagate exact exit code (0, 1, 2, ...); fail closed on error or signal-kill
    if (result.error) {
      console.error(`Error spawning ${pythonInterp}: ${result.error.message}`);
      process.exit(2);
    }
    if (result.signal || typeof result.status !== 'number') {
      console.error(`Error: ${pythonInterp} ${scriptPath} was terminated by ${result.signal || 'an unknown signal'} without producing an exit code.`);
      console.error('Treating this as a FAILURE (a command that never completed cannot report success).');
    }
    process.exit(exitCodeFromSpawnResult(result));
  }

  // Unknown verb in known namespace
  const validVerbs = Object.keys(pythonNamespaces[namespace]);
  console.error(`Error: Unknown verb '${verb}' for namespace 'aesop ${namespace}'`);
  console.error(`Valid verbs: ${validVerbs.join(', ')}`);
  console.error(`\nUsage: aesop ${namespace} <verb> [args...]`);
  console.error(`Help:  aesop ${namespace} --help`);
  process.exit(2);
}

// Check for runtime subcommands (doctor, watch, dash, status, fleet, health, health-score, reproduce, init, runner)
const runtimeCommands = ['doctor', 'watch', 'dash', 'status', 'fleet', 'health', 'health-score', 'reproduce', 'init', 'runner'];
const isRuntimeCommand = runtimeCommands.includes(args[0]);

// Per-subcommand usage for `<subcommand> --help|-h`. Printed BEFORE any side effect: `init`
// would otherwise scaffold files and `doctor` would run its readiness check. Each flag listed
// is one the subcommand already parses (init: the args loop below; doctor: tools/doctor.js).
const SUBCOMMAND_HELP = {
  init: {
    purpose: 'Initialize aesop orchestration in the current repo (CLAUDE.md, config, state, CI, hooks).',
    flags: ['--name NAME', '--force', '--ci-mode hosted|self-hosted-runner|local-receipt-gate', '--self-hosted-labels L1,L2'],
  },
  doctor: {
    purpose: 'Preflight readiness check (Node, Python, git, config, dirs, hook, port) plus a report-only CI capability table.',
    flags: ['--json', '--global'],
  },
  watch: {
    purpose: 'Launch the watchdog daemon (spawns daemons/run-watchdog.sh).',
    flags: [],
  },
  dash: {
    purpose: 'Launch the web dashboard (spawns python3 ui/serve.py, default localhost:8770).',
    flags: ['--demo'],
  },
  status: {
    purpose: 'One-shot snapshot: heartbeats, port, git branch.',
    flags: [],
  },
  fleet: {
    purpose: 'One-shot JSON snapshot of agents, heartbeats, tracker, and orchestrator (Node stdlib only).',
    flags: ['--json'],
  },
  'health-score': {
    purpose: 'Repository health score for the given working directory.',
    flags: ['--cwd DIR'],
  },
  reproduce: {
    purpose: 'Offline verification suite that mirrors reproduce.yml (REPO or INSTALLED mode; exit 0 = pass).',
    flags: [],
  },
  runner: {
    purpose: 'Install or remove the self-hosted GitHub Actions runner (install|remove; tools/runner_install.py).',
    flags: ['--repo OWNER/NAME', '--instances N', '--labels L1,L2', '--install-root DIR', '--dry-run', '--set-fork-policy', '--json'],
  },
};

/**
 * Print the usage block for a subcommand that has an entry in SUBCOMMAND_HELP.
 * @param {string} name subcommand name (a key of SUBCOMMAND_HELP)
 * @param {(line: string) => void} write writer, e.g. console.log
 */
function printSubcommandHelp(name, write) {
  const entry = SUBCOMMAND_HELP[name];
  const flagLines = entry.flags.map((flag) => `  ${flag}`).join('\n');
  write(`\nUsage: aesop ${name} [options]\n\n  ${entry.purpose}\n\nOptions:\n${flagLines}\n  --help, -h              Show this help message\n`);
}

if (isRuntimeCommand) {
  // Help check first: no subcommand side effect may run when --help or -h is passed.
  const subcommandHelpRequested = args.slice(1).some((arg) => arg === '--help' || arg === '-h');
  if (subcommandHelpRequested && Object.prototype.hasOwnProperty.call(SUBCOMMAND_HELP, args[0])) {
    printSubcommandHelp(args[0], console.log);
    process.exit(0);
  }

  // 'runner install|remove' is handled by tools/runner_install.py (preflight via the doctor's
  // capability probe; refuses on Smart App Control / UMCI boxes and on public repos without
  // all_external_contributors fork approval). All flags pass through untouched.
  if (args[0] === 'runner') {
    const sub = args[1];
    if (sub !== 'install' && sub !== 'remove') {
      console.error('Usage: aesop runner <install|remove> [--repo OWNER/NAME] [--instances N] [--labels L1,L2] [--install-root DIR] [--dry-run] [--set-fork-policy] [--json]');
      console.error('Run `aesop doctor` first: its "CI capability" table says whether this machine can run the runner.');
      process.exit(2);
    }
    const pythonInterp = resolvePythonInterpreter();
    if (!pythonInterp) {
      console.error('Error: Python interpreter not found. Please install Python 3 or Python.');
      process.exit(2);
    }
    const { spawnSync } = require('child_process');
    const runnerScript = path.join(__dirname, '..', 'tools', 'runner_install.py');
    const result = spawnSync(pythonInterp, [runnerScript, ...args.slice(1)], {
      stdio: 'inherit',
      timeout: 600000,
      windowsHide: true
    });
    if (result.error) {
      console.error(`Error spawning ${pythonInterp}: ${result.error.message}`);
      process.exit(2);
    }
    process.exit(exitCodeFromSpawnResult(result));
    return;
  }

  // 'init' is handled by a Python tool via spawnSync (scaffolds aesop into the current repo)
  if (args[0] === 'init') {
    const { spawnSync } = require('child_process');
    const initScript = path.join(__dirname, '..', 'tools', 'init_project.py');
    const initArgs = ['--dir', '.'];
    // Forward --name, --force, --ci-mode and --self-hosted-labels flags
    for (let i = 1; i < args.length; i++) {
      if (args[i] === '--name' && i + 1 < args.length) {
        initArgs.push('--name', args[i + 1]);
        i++;
      } else if (args[i] === '--force') {
        initArgs.push('--force');
      } else if (args[i] === '--ci-mode' && i + 1 < args.length) {
        initArgs.push('--ci-mode', args[i + 1]);
        i++;
      } else if (args[i] === '--self-hosted-labels' && i + 1 < args.length) {
        initArgs.push('--self-hosted-labels', args[i + 1]);
        i++;
      }
    }
    const result = spawnSync('python3', [initScript, ...initArgs], {
      stdio: 'inherit',
      timeout: 30000,
      windowsHide: true
    });
    if (result.error) {
      // Fallback to 'python' if 'python3' is not found
      const fallback = spawnSync('python', [initScript, ...initArgs], {
        stdio: 'inherit',
        timeout: 30000,
        windowsHide: true
      });
      process.exit(exitCodeFromSpawnResult(fallback));
    } else {
      process.exit(exitCodeFromSpawnResult(result));
    }
    return;
  }

  const commandMap = {
    'doctor': '../tools/doctor.js',
    'watch': '../tools/watch.js',
    'dash': '../tools/dash.js',
    'status': '../tools/status.js',
    'fleet': '../tools/fleet.js',
    'health': '../tools/health.js',
    'health-score': '../tools/health-score.js',
    'reproduce': '../tools/reproduce.js'
  };
  // Load and run the appropriate runtime module
  // These modules run async code that sets process.exitCode and will cause Node to exit
  require(commandMap[args[0]]);
  // Return immediately to prevent further CLI scaffolding logic from running
  return;
}

// Discover git repositories under a base directory (non-recursive first level)
function discoverRepos(baseDir) {
  const repos = [];
  try {
    if (!fs.existsSync(baseDir)) return repos;
    const entries = fs.readdirSync(baseDir, { withFileTypes: true });
    for (const entry of entries) {
      if (entry.isDirectory() && !entry.name.startsWith('.')) {
        const fullPath = path.join(baseDir, entry.name);
        const gitDir = path.join(fullPath, '.git');
        if (fs.existsSync(gitDir)) {
          repos.push({ name: entry.name, path: fullPath });
        }
      }
    }
  } catch (e) {
    // Silently ignore discovery errors
  }
  return repos;
}

// Interactive prompt via readline (exported for testing)
async function promptUser(rl, prompt, defaultValue) {
  return new Promise((resolve) => {
    const displayPrompt = defaultValue ? `${prompt} (${defaultValue}): ` : `${prompt}: `;
    rl.question(displayPrompt, (answer) => {
      resolve(answer.trim() || defaultValue || '');
    });
  });
}

// Validate port is a number
function validatePort(port) {
  const p = parseInt(port, 10);
  return !isNaN(p) && p > 0 && p < 65536 ? p : null;
}

// Test if a port is available (returns Promise<boolean>)
function isPortAvailable(port) {
  return new Promise((resolve) => {
    const net = require('net');
    const sock = net.createConnection({ port, host: '127.0.0.1', timeout: 500 });
    let resolved = false;

    const cleanup = () => {
      try {
        sock.destroy();
      } catch (e) {
        // Ignore cleanup errors
      }
    };

    sock.on('connect', () => {
      if (!resolved) {
        resolved = true;
        cleanup();
        resolve(false);  // Port is in use
      }
    });

    sock.on('error', () => {
      if (!resolved) {
        resolved = true;
        cleanup();
        resolve(true);  // Port is free
      }
    });

    sock.on('timeout', () => {
      if (!resolved) {
        resolved = true;
        cleanup();
        resolve(true);  // Assume free on timeout
      }
    });

    // Fallback timeout
    setTimeout(() => {
      if (!resolved) {
        resolved = true;
        cleanup();
        resolve(true);
      }
    }, 2000);
  });
}

// Find next available port starting from basePort
async function findAvailablePort(basePort = 8770) {
  for (let port = basePort; port < basePort + 100; port++) {
    if (await isPortAvailable(port)) {
      return port;
    }
  }
  return basePort;  // Fallback to basePort
}

// Parse named flags
function getFlag(flagName) {
  const idx = args.findIndex(arg => arg === flagName);
  if (idx !== -1 && idx + 1 < args.length) {
    return args[idx + 1];
  }
  return null;
}

// Resolve real git directory, handling worktree case
// In a worktree, .git is a FILE containing 'gitdir: <path>'; return the common git dir.
// Returns the actual git directory path, or null if resolution fails.
// For a linked worktree this returns the COMMON git dir (used for the symlink guard only);
// hook locations come from resolveGitHooksDir. Throws if git cannot answer for a linked worktree:
// the per-worktree git dir (.git/worktrees/<name>) is never guessed, because git never reads hooks there.
function resolveRealGitDir(targetDir) {
  const gitDirPath = path.join(targetDir, '.git');

  // Check if .git exists at all
  if (!fs.existsSync(gitDirPath)) {
    return null;
  }

  let stat;
  try {
    stat = fs.statSync(gitDirPath);
  } catch (e) {
    return null;
  }

  if (stat.isDirectory()) {
    // Regular git directory case
    return gitDirPath;
  }
  if (!stat.isFile()) {
    // .git exists but is neither a file nor a directory (symlink/other)
    return null;
  }

  // Worktree case: .git is a file pointing to the per-worktree git dir
  return resolveLinkedWorktreeCommonDir(targetDir);
}

// Ask git for the common git dir of a linked worktree. Throws a clear error when git cannot answer.
function resolveLinkedWorktreeCommonDir(targetDir) {
  let commonDir = '';
  try {
    commonDir = execSync('git rev-parse --git-common-dir', {
      cwd: targetDir,
      stdio: 'pipe',
      timeout: 5000,
      encoding: 'utf8',
      windowsHide: true
    }).trim();
  } catch (e) {
    commonDir = '';
  }
  if (!commonDir) {
    throw new Error(
      `git could not resolve the git directory for linked worktree "${targetDir}". ` +
      'Refusing to guess a hooks directory; fix git and re-run scaffold.'
    );
  }
  return path.resolve(targetDir, commonDir);
}

// True when gitDir is the plain <targetDir>/.git directory (a normal, non-worktree install).
function isPlainGitDir(targetDir, gitDir) {
  return path.resolve(gitDir) === path.resolve(path.join(targetDir, '.git'));
}

// Return the hooks directory git actually reads. Every checkout asks git itself
// (`git rev-parse --git-path hooks`, which honours core.hooksPath), so a plain repo with
// core.hooksPath set installs where git will run the hook. When git is silent, a plain repo
// falls back to <gitDir>/hooks (the origin/main behaviour); a linked worktree throws, because
// its per-worktree git dir is never guessed.
function resolveGitHooksDir(targetDir, gitDir) {
  let reported = '';
  try {
    reported = execSync('git rev-parse --git-path hooks', {
      cwd: targetDir,
      stdio: 'pipe',
      timeout: 5000,
      encoding: 'utf8',
      windowsHide: true
    }).trim();
  } catch (e) {
    reported = '';
  }
  if (!reported) {
    if (isPlainGitDir(targetDir, gitDir)) {
      return path.join(gitDir, 'hooks');
    }
    throw new Error(
      `git could not report where hooks live for linked worktree "${targetDir}". ` +
      'Refusing to guess a hooks directory; fix git and re-run scaffold.'
    );
  }
  return path.resolve(targetDir, reported);
}

// Human-readable location of an installed hook, for success messages. A plain repo whose hooks
// dir is the default <gitDir>/hooks is shown as .git/hooks/<file>; any other dir (a linked
// worktree, or a core.hooksPath override) is shown in full.
function hookDisplayPath(targetDir, gitDir, hooksDir, hookFile) {
  const atDefaultPlainHooks = isPlainGitDir(targetDir, gitDir) &&
    path.resolve(hooksDir) === path.resolve(gitDir, 'hooks');
  return atDefaultPlainHooks
    ? `.git/hooks/${hookFile}`
    : path.join(hooksDir, hookFile);
}

// Help text. Takes a writer so the unknown-option path can send it to stderr.
function printHelp(write) {
  write(`
aesop — Multi-agent orchestration template scaffolder

Usage:
  npx @matt82198/aesop [target-dir] [options]
  npx @matt82198/aesop wizard [options]
  npx @matt82198/aesop doctor [--json]
  npx @matt82198/aesop watch
  npx @matt82198/aesop dash
  npx @matt82198/aesop status
  npx @matt82198/aesop fleet
  npx @matt82198/aesop reproduce
  npx @matt82198/aesop init [--name NAME] [--force] [--ci-mode hosted|self-hosted-runner|local-receipt-gate] [--self-hosted-labels L1,L2]
  npx @matt82198/aesop runner install [--repo OWNER/NAME] [--instances N] [--labels L1,L2] [--install-root DIR] [--dry-run] [--set-fork-policy] [--json]
  npx @matt82198/aesop runner remove [--repo OWNER/NAME] [--instances N] [--install-root DIR] [--dry-run] [--json]
  npx @matt82198/aesop <namespace> <verb> [args...]

Commands (Node.js):
  init                    Initialize aesop orchestration in current repo (CLAUDE.md, config, state, CI, hooks)
                          --ci-mode picks the CI workflow template: hosted (default), self-hosted-runner
                          (fork PRs -> GitHub-hosted, same-repo PRs -> your runner labels), or
                          local-receipt-gate (hosted + verify-receipt.yml; refused until the receipt gate ships)
  doctor                  Preflight readiness check (Node.js, Python, git, config, dirs, hook, port) plus a
                          report-only "CI capability" table: mode -> runnable here (OS, cores/RAM, Smart App
                          Control / UMCI, WSL/Docker, gh auth, cloudflared); --json for machines
  runner                  install|remove GitHub Actions self-hosted runner instances on this machine
                          (preflight = the doctor's capability probe: refuses when Smart App Control / UMCI
                          blocks unsigned runner binaries, or on a public repo without all_external_contributors
                          fork approval -- --set-fork-policy sets it via gh api); --dry-run prints the plan
  watch                   Launch the watchdog daemon (spawns daemons/run-watchdog.sh)
  dash                    Launch the web dashboard (spawns python3 ui/serve.py or python fallback; add --demo for a seeded zero-key snapshot)
  status                  One-shot fleet status snapshot (heartbeats, dashboard port, git branch)
  fleet                   One-shot fleet snapshot (agents, heartbeats, tracker lanes, orchestrator status)
  excerpt                 Extract numbered CI failures: aesop excerpt --log <file|-> [--job ID] [--step NAME] [--jobs jobs.json]
  reproduce               Offline verification suite (repo: full test suite; installed: self-checks)
  pipe                    Stdio filter (stdio/CLAUDE.md): raw bytes or framed streams, --input-format/--output-format.
                          Bare aesop without a TTY on stdin/stdout is this filter; with a TTY, bare aesop scaffolds
                          (or opens chat with --chat-default or AESOP_DEFAULT=chat).
  peers                   Worker roster and peer-bus routing: aesop peers [--json] | aesop peers use <kind> "<task>"
  post                    Peer-bus message: aesop post --from <name> "<text>" | aesop post --to orchestrator [--from <name>] "<text>"
                          (--from is an unverified label, not proof of sender; for the orchestrator it is matt or a roster kind id) (chat/CLAUDE.md)
  report                  Source-backed change-summary or proof-receipt, with optional --haiku-fallback
  ask                     One-shot prompt to a local open-weight model, no TTY needed (chat/CLAUDE.md):
                          aesop ask [--model p/m] [--system t] [--json] [--timeout s] "<prompt>"; piped stdin is appended
  chat                    Interactive chat TUI on a terminal (chat/CLAUDE.md); --chat-default or AESOP_DEFAULT=chat makes bare aesop open it
  wizard                  Interactive onboarding (prompts for project name, repos, port)

Commands (Python Tools):
  aesop <namespace> <verb> [args...]
    Dispatch to Python tools. Available namespaces:
    - lint              Code quality linters (encoding, claudemd, commit, deadcode, docstring, filesize, imports, todos, bash)
    - gate              Policy gates (secret-scan, dispatch, spec-contract, portability, stateapi, subprocess, watcher, metrics)
    - verify            Verification & dashboard (dashboard, activity-filter, cost-panel, dispatch-panel, failure-drilldown, prboard, scorecards, submit-encoding, wave-telemetry, test-coverage, counts)
    - wave              Wave orchestration (flat, check, preflight, manifest-lint, template, scorecard, resume)
    - state             State layer (query, rebuild, verify, ensure)
    - tracker           Tracker automation (autoclose, guard, reconcile)
    - cost              Cost analysis (ceiling, projection, forecast, econ)
    - bench             Model benchmarking (run, results)
    - health            Fleet health (check, score, incidents, stall)
    - transcript        Conversation logs (timeline, replay, digest)

    For a namespace's available verbs and script paths, run:  aesop <namespace> --help

Arguments:
  target-dir    Directory to scaffold the template into (default: "aesop-fleet")

Options:
  --help, -h              Show this help message
  --version, -v           Print the aesop version and exit
  --force                 Replace any existing .git/hooks/pre-push and overwrite installed skills
  --yes                   Skip interactive prompts, use defaults (CI-safe)
  --no-skills             Do not install skills into ~/.claude/skills/ (scaffold only)
  --install-deps          Run npm install and pip install -r requirements.txt in the target
  --name <name>           Project name (for headless scaffolding; generates CLAUDE.md + aesop.config.json)
  --domains <list>        Comma-separated domain list (e.g., "api,worker,monitoring")
  --repos <paths>         Comma-separated repo paths (e.g., "/path/to/repo1,/path/to/repo2")
  --repo-urls <urls>      Comma-separated repo URLs (e.g., "https://github.com/user/repo1.git,https://github.com/user/repo2.git")

Examples:
  npx @matt82198/aesop doctor                               # Run preflight checks before starting
  npx @matt82198/aesop doctor --json                        # Same, as JSON (checks + ci_capability)
  npx @matt82198/aesop init --ci-mode self-hosted-runner    # Scaffold CI routing same-repo PRs to your runner labels
  npx @matt82198/aesop runner install --instances 2 --dry-run  # Plan 2 runner instances (nothing installed)
  npx @matt82198/aesop watch                                # Launch watchdog daemon
  npx @matt82198/aesop dash                                 # Launch web dashboard (default localhost:8770)
  npx @matt82198/aesop dash --demo                          # Launch dashboard with a seeded zero-key demo snapshot (no API key)
  npx @matt82198/aesop status                               # Show fleet status (heartbeats, port, git)
  npx @matt82198/aesop fleet                                # Show fleet snapshot (JSON agents, heartbeats, tracker, orchestrator)
  npx @matt82198/aesop reproduce                            # Run offline verification suite (full repo tests or installed checks)
  npx @matt82198/aesop                                      # With a TTY: scaffolds ./aesop-fleet/ (no TTY: the stdio pipe)
  npx @matt82198/aesop my-fleet                             # Creates ./my-fleet/ with template
  npx @matt82198/aesop wizard                               # Interactive onboarding (60-second setup)
  npx @matt82198/aesop my-fleet --force                     # Re-scaffold and replace hooks
  npx @matt82198/aesop orchestrator --name "my-service"     # Headless: generates CLAUDE.md + config

  Full headless with domains and repos (POSIX):
    npx @matt82198/aesop orchestrator --name "api" --domains "server,worker" --repos "/path/to/api"

  Full headless with domains and repos (PowerShell):
    npx @matt82198/aesop orchestrator --name "api" --domains "server,worker" --repos "C:\path\to\api"

Interactive wizard flow:
  1. Run: npx @matt82198/aesop wizard
  2. Answer prompts (press Enter for defaults): project name, repos to watch, port, brain root
  3. Scaffolds template, writes aesop.config.json, prints next steps
  4. Optionally runs watchdog smoke test

After scaffolding, cd into the directory and:
  1. Review CLAUDE.md (pre-filled with your project info)
  2. Review aesop.config.json (pre-configured for your repos)
  3. Run: aesop watch (or bash daemons/run-watchdog.sh)
  4. Launch dashboard: aesop dash (or python3 ui/serve.py)
`);
}

if (helpFlag) {
  printHelp(console.log);
  process.exit(0);
}

// Check if wizard mode is requested (either as first arg or after targetDir)
// e.g., "aesop wizard" or "aesop my-dir wizard"
let wizardModeRequested = false;
let wizardArgIndex = -1;

// Check if 'wizard' is in the args
for (let i = 0; i < args.length; i++) {
  if (args[i] === 'wizard') {
    wizardModeRequested = true;
    wizardArgIndex = i;
    break;
  }
}

const wizardMode = wizardModeRequested || (args.length === 0 && interactiveSession);

// Handle wizard mode by removing 'wizard' from args
if (wizardModeRequested && wizardArgIndex >= 0) {
  args.splice(wizardArgIndex, 1);
}

// Extract targetDir (first non-flag argument, excluding flag values)
// Build set of indices consumed as flag values (tokens after --name/--domains/--repos/--repo-urls)
const consumedIndices = new Set();
const flagsWithValues = ['--name', '--domains', '--repos', '--repo-urls'];
for (let i = 0; i < args.length; i++) {
  if (flagsWithValues.includes(args[i]) && i + 1 < args.length) {
    consumedIndices.add(i + 1);
  }
}
// targetDir = first non-flag, non-consumed argument, else default to 'aesop-fleet'
const targetDir = args.find((arg, idx) =>
  !arg.startsWith('--') &&
  !arg.startsWith('-') &&
  !consumedIndices.has(idx)
) || 'aesop-fleet';

// Parse onboarding flags
const projectName = getFlag('--name');
const domainsStr = getFlag('--domains');
const reposStr = getFlag('--repos');
const repoUrlsStr = getFlag('--repo-urls');

// The scaffold path (wrapped so a bare TTY invocation can defer it until shouldEnterChat has answered).
// It runs once: synchronously when bareTtyEntry is false (see the call at the end of this file), or
// from the bareTtyEntry continuation above. Declarations used before this point stay at top level.
function startScaffold() {
// Fail closed before any filesystem work: every --repos entry must name an existing directory.
if (reposStr !== null) {
  const invalidRepos = findInvalidRepoPaths(reposStr);
  if (invalidRepos.length > 0) {
    console.error('Error: every --repos entry must be an existing directory (URLs belong in --repo-urls):');
    for (const bad of invalidRepos) {
      console.error(`  - ${bad}`);
    }
    process.exit(2);
  }
}

// Validate target directory doesn't exist or is empty (except for .git and aesop files)
if (fs.existsSync(targetDir)) {
  const contents = fs.readdirSync(targetDir);
  // Allow .git and aesop scaffolded files to already exist (for idempotency)
  const aesopDirs = ['daemons', 'dash', 'monitor', 'tools', 'ui', 'docs', 'state_store', 'skills', 'mcp', 'scan', 'hooks', 'driver', '.git', 'state'];
  const aesopFiles = [
    'aesop.config.example.json',
    'aesop.config.json',
    'README.md',
    'LICENSE',
    'CHANGELOG.md',
    'CLAUDE-TEMPLATE.md',
    'CLAUDE.md',
    'MEMORY-SEED.md',
    // Scaffolded dependency manifests; without these, re-scaffolding a target
    // aborts because its own output looks like an unexpected file.
    'requirements.txt',
    'requirements-dev.txt',
    // Push-gate artifacts generated by a previous scaffold (see PUSH_GATE_ARTIFACTS).
    '.pyflakes-baseline.json',
    '.subprocess-guard-baseline.json',
    '.portability-baseline.json',
    '.stateapi-baseline.json'
  ];
  const allowedItems = new Set([...aesopDirs, ...aesopFiles]);

  const unexpectedContents = contents.filter(item => !allowedItems.has(item));
  if (unexpectedContents.length > 0) {
    console.error(`Error: Directory "${targetDir}" exists and contains unexpected files.`);
    console.error('Please choose a different target directory or remove the existing one.');
    process.exit(1);
  }

  // SECURITY: A pre-existing allowlisted entry (e.g. ".git", "state") must be a real
  // directory/file, never a symlink or junction. Following a symlinked entry here would
  // let scaffolding escape targetDir entirely (e.g. a symlinked .git whose "hooks"
  // subdirectory resolves outside targetDir). lstat (not stat) so the link itself is
  // inspected rather than whatever it points to.
  for (const item of contents) {
    const itemPath = path.join(targetDir, item);
    let itemLstat;
    try {
      itemLstat = fs.lstatSync(itemPath);
    } catch (e) {
      // lstat failed (race/permissions); nothing to check, move on
      continue;
    }
    if (itemLstat.isSymbolicLink()) {
      console.error(`Error: "${item}" in "${targetDir}" is a symlink (security risk).`);
      console.error('Refusing to scaffold through a symlinked entry. Remove it and re-run.');
      process.exit(1);
    }
  }
} else {
  fs.mkdirSync(targetDir, { recursive: true });
}

// Copy template files
const templateRoot = path.join(__dirname, '..');
const filesToCopy = [
  'daemons',
  'dash',
  'monitor',
  'tools',
  'ui',
  'docs',
  'state_store',
  'skills',
  'mcp',
  'scan',
  'hooks',
  'driver',
  'aesop.config.example.json',
  'README.md',
  'LICENSE',
  'CHANGELOG.md',
  'CLAUDE-TEMPLATE.md',
  // Shipped so a scaffolded fleet can install its own Python dependencies
  // (--install-deps); without these the target has no dependency manifest.
  'requirements.txt',
  'requirements-dev.txt'
];

let copiedCount = 0;

// Python bytecode is never shipped. Skipping by name BEFORE stat matters: a
// concurrent test or interpreter may create or delete .pyc files under ui/
// while the copy walks it, and statting a vanished entry throws ENOENT.
function isBytecodeEntry(name) {
  return name === '__pycache__' || name.endsWith('.pyc');
}

// Directory names that are never template content: installed dependencies, fleet
// runtime state, VCS metadata, and build/test caches. A tree walk that descends into
// ui/web/node_modules copies thousands of files and blows the scaffold time budget
// (f-694132f3). Matched at any depth inside copyRecursive. 'dist' is deliberately
// absent: ui/web/dist is tracked built dashboard output that the scaffolded UI serves
// (ui/render.py requires dist/index.html), so a name-based dist skip would break it.
const IGNORED_ARTIFACT_NAMES = new Set([
  'node_modules',
  'aesop-fleet',
  '.git',
  'build',
  'coverage',
  '.pytest_cache',
  '.mypy_cache'
]);

function isIgnoredArtifactEntry(name) {
  return IGNORED_ARTIFACT_NAMES.has(name);
}

// Scaffolds do not ship tests (R-AUDIT-TCI-4, same as tests/). A scaffold has no
// package.json and no test:node runner, so a shipped hooks/**/*.test.mjs is an
// orphan that blocks the adopter's pre-push coverage gate. Applied to the hooks/
// copy only; the predicate is name-based and therefore matches at any depth.
function isShippedHookTestEntry(name) {
  return name.endsWith('.test.mjs');
}

// docs/MACHINERY-MAP.md is aesop-only: it cites this repository's own tree (ci.yml,
// verify-receipt.yml, bin/cli.js, STATE.md), none of which a scaffold ships, so
// check_machinery_map_symbols would fail in every adopter tree. Skipped by exact
// filename, applied to the docs/ copy only.
function isAesopOnlyDocEntry(name) {
  return name === 'MACHINERY-MAP.md';
}

function copyRecursive(src, dest, skipEntry = () => false) {
  const stat = fs.statSync(src);
  if (stat.isDirectory()) {
    if (!fs.existsSync(dest)) {
      fs.mkdirSync(dest, { recursive: true });
    }
    const entries = fs.readdirSync(src).filter(entry => !isBytecodeEntry(entry) && !isIgnoredArtifactEntry(entry) && !skipEntry(entry));
    entries.forEach(entry => {
      const srcFile = path.join(src, entry);
      const destFile = path.join(dest, entry);
      copyRecursive(srcFile, destFile, skipEntry);
    });
  } else {
    fs.copyFileSync(src, dest);
    copiedCount++;
  }
}

// Install the scaffolded skills into the only directory Claude Code scans.
// A skill left in ./skills/ is never discovered, so scaffolding without this
// step produces a fleet whose orchestrator cannot be invoked. Idempotent:
// identical skills are left alone, divergent ones are preserved unless --force.
function installSkills(targetDir, { force = false, skip = false } = {}) {
  if (skip) {
    console.log('- Skipped skill installation (--no-skills)');
    return { installed: [], skipped: [], diverged: [] };
  }

  const sourceDir = path.join(targetDir, 'skills');
  if (!fs.existsSync(sourceDir)) {
    return { installed: [], skipped: [], diverged: [] };
  }

  // AESOP_SKILLS_HOME redirects the install target so tests never write to the
  // real ~/.claude (test-hygiene rule: no global state outside temp dirs).
  const skillsHome = process.env.AESOP_SKILLS_HOME
    || path.join(os.homedir(), '.claude', 'skills');

  // Refuse to follow a symlinked skills dir (same guard as the pre-push hook install)
  try {
    if (fs.existsSync(skillsHome) && fs.lstatSync(skillsHome).isSymbolicLink()) {
      console.warn('⚠ Warning: ~/.claude/skills is a symlink (security risk); skipping skill installation');
      return { installed: [], skipped: [], diverged: [] };
    }
  } catch (e) {
    // lstat failed; proceed
  }

  const names = fs.readdirSync(sourceDir).filter(name => {
    try {
      return fs.statSync(path.join(sourceDir, name)).isDirectory();
    } catch (e) {
      return false;
    }
  });
  if (names.length === 0) {
    return { installed: [], skipped: [], diverged: [] };
  }

  fs.mkdirSync(skillsHome, { recursive: true });

  const installed = [];
  const skipped = [];
  const diverged = [];

  names.forEach(name => {
    const from = path.join(sourceDir, name);
    const to = path.join(skillsHome, name);
    const fromSkill = path.join(from, 'SKILL.md');
    const toSkill = path.join(to, 'SKILL.md');

    if (fs.existsSync(toSkill) && !force) {
      const same = fs.existsSync(fromSkill)
        && fs.readFileSync(fromSkill, 'utf8') === fs.readFileSync(toSkill, 'utf8');
      if (same) {
        skipped.push(name);
      } else {
        diverged.push(name);
      }
      return;
    }

    copyRecursive(from, to);
    installed.push(name);
  });

  if (installed.length > 0) {
    console.log(`✓ Installed ${installed.length} skill(s) to ${skillsHome}: ${installed.join(', ')}`);
  }
  if (skipped.length > 0) {
    console.log(`✓ ${skipped.length} skill(s) already installed and identical: ${skipped.join(', ')}`);
  }
  if (diverged.length > 0) {
    console.warn(`⚠ Kept your existing version of: ${diverged.join(', ')} (use --force to overwrite)`);
  }
  if (installed.length > 0) {
    console.log('  Restart Claude Code to pick them up — skills are enumerated at startup.');
  }

  return { installed, skipped, diverged };
}

// Install Node and Python dependencies into the scaffolded fleet. Opt-in:
// scaffolding must stay offline-safe, so this only runs behind --install-deps.
function installDependencies(targetDir, { enabled = false } = {}) {
  if (!enabled) {
    return { ran: [] };
  }

  const { spawnSync } = require('child_process');
  const ran = [];

  const pkgJson = path.join(targetDir, 'package.json');
  if (fs.existsSync(pkgJson)) {
    console.log('→ Installing Node dependencies (npm install)...');
    const npmCmd = process.platform === 'win32' ? 'npm.cmd' : 'npm';
    const res = spawnSync(npmCmd, ['install'], { cwd: targetDir, stdio: 'inherit', windowsHide: true });
    if (res.status === 0) {
      console.log('✓ Node dependencies installed');
      ran.push('npm');
    } else {
      console.warn('⚠ npm install failed; install Node dependencies manually');
    }
  }

  const requirements = path.join(targetDir, 'requirements.txt');
  if (fs.existsSync(requirements)) {
    const python = resolvePythonInterpreter();
    if (!python) {
      console.warn('⚠ No Python interpreter found; skipping Python dependencies');
    } else {
      console.log('→ Installing Python dependencies (pip install -r requirements.txt)...');
      const res = spawnSync(python, ['-m', 'pip', 'install', '-r', requirements], {
        cwd: targetDir,
        stdio: 'inherit',
        windowsHide: true
      });
      if (res.status === 0) {
        console.log('✓ Python dependencies installed');
        ran.push('pip');
      } else {
        console.warn('⚠ pip install failed; install Python dependencies manually');
      }
    }
  }

  return { ran };
}

function generateDomainText(domainsStr) {
  if (!domainsStr) {
    return '- **[Your domains here]** — [Customize per team]';
  }
  const domains = domainsStr.split(',').map(d => d.trim()).filter(d => d);
  if (domains.length === 0) {
    return '- **[Your domains here]** — [Customize per team]';
  }
  return domains
    .map(domain => `- **${domain}/** — [Add description for ${domain}]`)
    .join('\n');
}

/**
 * Return the --repos entries that do not name an existing directory.
 * Missing paths, files, and URLs all count as invalid; URLs are not accepted here.
 * @param {string} reposStr comma-separated repo paths as given on the command line
 * @returns {string[]} the invalid entries, in the order given (empty when all are valid)
 */
function findInvalidRepoPaths(reposStr) {
  return reposStr
    .split(',')
    .map(r => r.trim())
    .filter(r => r)
    .filter(r => {
      try {
        return !fs.statSync(path.resolve(r)).isDirectory();
      } catch (e) {
        return true;
      }
    });
}

function generateRepoText(reposStr) {
  if (!reposStr) {
    return '- **[Your repos here]** — [Customize per team]';
  }
  const repos = reposStr.split(',').map(r => r.trim()).filter(r => r);
  if (repos.length === 0) {
    return '- **[Your repos here]** — [Customize per team]';
  }
  return repos
    .map(repo => {
      const repoName = path.basename(repo);
      return `- **${repo}** — [${repoName} domains and setup]`;
    })
    .join('\n');
}

function substituteTemplate(templateContent, projectName, domainsStr, reposStr) {
  let result = templateContent;
  result = result.replace(/{{PROJECT_NAME}}/g, projectName || 'my-fleet');
  const domainList = domainsStr ? domainsStr.split(',').map(d => d.trim()).join(', ') : 'multi-domain';
  result = result.replace(/{{DOMAIN_LIST}}/g, domainList);
  result = result.replace(/{{DOMAINS}}/g, generateDomainText(domainsStr));
  result = result.replace(/{{REPO_LIST}}/g, generateRepoText(reposStr));
  return result;
}

function generateConfigJson(targetDir, templateRoot, projectName, reposStr, repoUrlsStr, port = 8770) {
  // Read example config
  const exampleConfigPath = path.join(templateRoot, 'aesop.config.example.json');
  let exampleConfig;
  try {
    const content = fs.readFileSync(exampleConfigPath, 'utf8');
    exampleConfig = JSON.parse(content);
  } catch (e) {
    // Fallback config if example doesn't parse
    exampleConfig = {
      description: 'Aesop configuration',
      aesop_root: path.dirname(targetDir),
      brain_root: path.join(os.homedir(), '.claude'),
      scripts_root: path.join(os.homedir(), 'scripts'),
      temp_root: path.join(os.tmpdir()),
      fleet_root: os.homedir(),
      repos: [],
      watchdog: {
        cycle_seconds: 150,
        heartbeat_threshold_seconds: 200,
        enable_secret_scan: true,
        secret_scan_script: 'tools/secret_scan.py'
      },
      monitor: {
        enable: true,
        cycle_seconds: 3600,
        heartbeat_threshold_seconds: 3600,
        memory_staleness_days: 30,
        log_max_lines: 500,
        log_max_kb: 40
      },
      dashboard: {
        refresh_seconds: 1,
        enable_jq_parsing: true,
        theme: 'dark',
        port: 8770
      },
      cardinal_rules: {
        // NOTE: orchestrator_model was RETIRED in 0.4.0 (HS-1): it was written
        // here but read by nothing. The orchestrator seat's model now lives in
        // seats.orchestrator.model (see aesop.config.example.json).
        subagent_model: 'haiku',
        tdd_first: true,
        never_push_main: true,
        secret_scan_gates_push: true
      }
    };
  }

  // Update with provided values
  exampleConfig.aesop_root = path.resolve(targetDir);
  exampleConfig.brain_root = '~/.claude';
  exampleConfig.scripts_root = '~/scripts';
  exampleConfig.temp_root = '~/.aesop-temp';
  exampleConfig.fleet_root = os.homedir();
  exampleConfig.dashboard = exampleConfig.dashboard || {};
  exampleConfig.dashboard.port = port;
  exampleConfig._generated_note = 'This config uses portable ~ paths which expand at runtime on all platforms. Config loaders in ui/config.py (Python) and monitor/collect-signals.mjs (Node.js) automatically expand ~ paths to your home directory.';

  // Parse repos if provided
  if (reposStr) {
    const repos = reposStr.split(',').map(r => r.trim()).filter(r => r);
    const repoUrls = repoUrlsStr ? repoUrlsStr.split(',').map(u => u.trim()).filter(u => u) : [];

    exampleConfig.repos = repos.map((repoPath, idx) => ({
      path: repoPath,
      name: path.basename(repoPath),
      url: repoUrls[idx] || `https://github.com/user/${path.basename(repoPath)}.git`,
      primary_branch: 'main',
      backup_branch: 'backup/wip'
    }));

    // Add _repos_note if URLs weren't provided (user must edit them)
    if (!repoUrlsStr) {
      exampleConfig._repos_note = 'Repository URLs are currently placeholders (https://github.com/user/<name>.git). Update each repo.url in the repos array with the actual repository URL. This is a required manual step before the daemon can clone repositories.';
    }
  }

  return exampleConfig;
}

// Print next steps and optionally run watchdog (returns a Promise)
async function printNextStepsAndWatchdog(rl, targetDir, configPath, port) {
  const resolvedTargetDir = path.resolve(targetDir);
  console.log('\n🎯 NEXT STEPS — Customize, validate, and launch:\n');
  console.log('1. Customize CLAUDE.md domains and team info:');
  console.log(`     cd ${resolvedTargetDir}`);
  console.log('     Edit CLAUDE.md — update domains, team, and project details');
  console.log('');
  console.log('2. Set real repository URLs in aesop.config.json:');
  console.log('     Edit aesop.config.json — replace placeholder URLs (https://github.com/user/...) with actual repo URLs');
  console.log('');
  console.log('3. Orchestration skills were installed to ~/.claude/skills/ automatically:');
  console.log('     Restart Claude Code to pick them up; skills are enumerated at startup.');
  console.log('');
  console.log('4. Run preflight checks:');
  console.log('     aesop doctor  (or: npx @matt82198/aesop doctor)');
  console.log('');
  console.log('5. Launch watchdog (one-time smoke test):');
  console.log('     bash daemons/run-watchdog.sh --once');
  console.log('');
  console.log(`6. Launch dashboard (on localhost:${port}):`);
  console.log('     python3 ui/serve.py  (or python as fallback)\n');
  console.log('📖 Optional: Set up your brain (Claude Code orchestration memory):\n');
  console.log('  mkdir -p ~/.claude/memory');
  console.log('  # if ~/.claude/CLAUDE.md already exists, back it up or merge it first:');
  console.log('  cp ~/.claude/CLAUDE.md ~/.claude/CLAUDE.md.bak  (skip if there is no existing file)');
  console.log(`  cp ${resolvedTargetDir}/CLAUDE.md ~/.claude/CLAUDE.md  (review and customize)`);
  console.log(`  cp ${resolvedTargetDir}/MEMORY-SEED.md ~/.claude/MEMORY.md  (then add your facts)\n`);

  return new Promise((resolve) => {
    rl.question('Run watchdog --once now? (y/N): ', (answer) => {
      if (answer.toLowerCase() === 'y') {
        console.log('\nRunning watchdog smoke test...');
        try {
          const watchdogScript = path.join(targetDir, 'daemons', 'run-watchdog.sh');
          if (fs.existsSync(watchdogScript)) {
            // Use bash to run the script
            execSync(`bash "${watchdogScript}" --once`, { stdio: 'inherit', cwd: targetDir, windowsHide: true });
            console.log('\n✓ Watchdog smoke test completed');
          }
        } catch (e) {
          console.error('\n⚠ Watchdog test failed (this is OK, continue manually)');
        }
      }
      rl.close();
      resolve();
    });
  });
}

// Initialize git repo if it doesn't exist
function initializeGitRepo(targetDir, noGitFlag = false) {
  if (noGitFlag) {
    return false;  // User explicitly requested no git
  }

  const gitDir = path.join(targetDir, '.git');
  if (fs.existsSync(gitDir)) {
    return false;  // Git already initialized
  }

  // Every git invocation below gets a bounded timeout: unlike every other
  // subprocess call in this file (resolvePythonInterpreter, resolveRealGitDir,
  // installDependencies, the Python dispatch spawns), these five execSync calls
  // historically had NO timeout -- a lock contention, credential prompt, or GPG
  // signing hang on any one of them blocked indefinitely with no way out,
  // observed as a full node --test file-level 180s timeout with zero subtest
  // output on CI's windows-shard(0) (git init is optional/best-effort for a
  // scaffold; fail fast and move on rather than hang forever).
  //
  // The timeout alone was not sufficient on CI (PR #784): `timeout` kills the
  // immediate child, but on Windows that does not reliably reach a grandchild
  // (e.g. a credential-manager UI, pinentry, or a hooksPath script a global/
  // system gitconfig on the runner image points `init.templateDir`/hooks at)
  // that is still holding the inherited stdio pipes open -- execSync then
  // keeps waiting on those pipes well past its own timeout, which is exactly
  // the zero-subtest-output 180s file-level hang this guards against. So every
  // invocation also: (a) disables hooks for this throwaway repo (-c
  // core.hooksPath=), (b) never signs (-c commit.gpgsign=false — applied to
  // every command, not only commit, since init/config can themselves trigger a
  // signing-related hook or template), and (c) sets GIT_TERMINAL_PROMPT=0 so
  // git fails fast instead of blocking on a credential/terminal prompt with no
  // TTY attached.
  //
  // `add -A` gets a MUCH larger timeout than the other four calls: CI's
  // windows-shard(0) log (PR #784) proved this is not a hang at all -- the
  // instrumentation below caught it mid-flight, stderr showed only the
  // ordinary "LF will be replaced by CRLF" warning, then execSync's own
  // 15000ms budget fired and SIGKILLed it (message: "spawnSync cmd.exe
  // ETIMEDOUT"). `add -A` here stages the entire copied template tree
  // (daemons/dash/monitor/tools/ui/docs/state_store/skills/mcp/scan/hooks/
  // driver -- hundreds of files), and GitHub's hosted Windows runners are
  // known to be slow at exactly this (per-file CRLF normalization plus
  // Windows Defender real-time scanning on every file `git add` touches);
  // this box's local run finishes the same `add -A` in well under a second
  // with no such scanning overhead. 15s was simply too tight for a legitimate
  // slow operation, not a deadlock -- raising it is the fix, not a workaround:
  // a true hang still gets caught and named well inside the 180s file-level
  // test timeout (every other step here finishes in milliseconds).
  const GIT_OP_TIMEOUT_MS = 15000;
  const GIT_OP_TIMEOUT_MS_HEAVY = 60000;
  const GIT_SAFE_FLAGS = '-c core.hooksPath= -c commit.gpgsign=false';
  const gitOpts = {
    cwd: targetDir,
    stdio: 'pipe',
    timeout: GIT_OP_TIMEOUT_MS,
    killSignal: 'SIGKILL',
    windowsHide: true,
    env: { ...process.env, GIT_TERMINAL_PROMPT: '0' }
  };
  const gitOptsHeavy = { ...gitOpts, timeout: GIT_OP_TIMEOUT_MS_HEAVY };

  // Diagnostic instrumentation (kept permanently, not a one-off debug aid):
  // each step logs to stderr before it runs so a CI failure names the exact
  // git subcommand involved instead of surfacing only the generic catch-all
  // warning below. Cheap, and this path has twice silently swallowed the
  // real git stderr on CI (PR #784) while the catch-all warning above gave
  // no way to tell which of the five calls failed or why.
  const steps = [
    ['init', `git ${GIT_SAFE_FLAGS} init -q`, gitOpts],
    ['config-email', `git ${GIT_SAFE_FLAGS} config user.email "aesop-scaffold@local"`, gitOpts],
    ['config-name', `git ${GIT_SAFE_FLAGS} config user.name "Aesop Scaffold"`, gitOpts],
    ['add', `git ${GIT_SAFE_FLAGS} add -A`, gitOptsHeavy],
    ['commit', `git ${GIT_SAFE_FLAGS} commit -q -m "Initial aesop scaffold"`, gitOptsHeavy]
  ];

  let lastStep = null;
  try {
    for (const [name, cmd, opts] of steps) {
      lastStep = name;
      process.stderr.write(`[git-init] step=${name} cmd=git cwd=${targetDir}\n`);
      execSync(cmd, opts);
      process.stderr.write(`[git-init] step=${name} ok\n`);
    }
    console.log('✓ Initialized git repository');
    console.log('✓ Created initial git commit');
    return true;
  } catch (e) {
    // Git operations failed (or timed out), continue anyway
    if (e.signal || e.code === 'ETIMEDOUT') {
      console.warn(`⚠ git initialization timed out or was killed (${e.signal || e.code}); continuing without a git repo`);
    }
    console.warn('⚠ Warning: Failed to initialize git repo automatically');
    console.warn('  Run manually: cd ' + targetDir + ' && git init && git add -A && git commit -m "Initial commit"');
    // Named-cause diagnostics: print the real failure instead of swallowing
    // it. These go to stderr so they show up in CI logs without disturbing
    // anything that parses stdout.
    process.stderr.write(`[git-init] FAILED at step=${lastStep}\n`);
    process.stderr.write(`[git-init] message=${e.message}\n`);
    if (e.status !== undefined) process.stderr.write(`[git-init] status=${e.status}\n`);
    if (e.signal) process.stderr.write(`[git-init] signal=${e.signal}\n`);
    if (e.code) process.stderr.write(`[git-init] code=${e.code}\n`);
    if (e.stdout) process.stderr.write(`[git-init] stdout=${e.stdout.toString()}\n`);
    if (e.stderr) process.stderr.write(`[git-init] stderr=${e.stderr.toString()}\n`);
    return false;
  }
}

// Push-gate artifacts the pre-push hook reads and a fresh remote cannot supply.
// Generated from the scaffolded tree with the repo's own regenerate commands, so the
// adopter's first commit carries them. The same strings appear in tools/doctor.js
// (checkPushGateArtifacts) and in the hook's bootstrap FATAL; tests/scaffold-fresh-push
// and tests/doctor-baseline-checks assert them.
const PUSH_GATE_ARTIFACTS = [
  { file: 'tools/INDEX.md', script: 'tools/gen_tool_index.py', args: ['--regenerate'] },
  { file: '.pyflakes-baseline.json', script: 'tools/pyflakes_gate.py', args: ['--root', '.', '--baseline', '.pyflakes-baseline.json', '--update-baseline'] },
  { file: '.subprocess-guard-baseline.json', script: 'tools/subprocess_guard.py', args: ['--baseline', '.subprocess-guard-baseline.json', '--update-baseline'] },
  { file: '.portability-baseline.json', script: 'tools/portability_check.py', args: ['--root', '.', '--baseline', '.portability-baseline.json', '--update-baseline'] },
  { file: '.stateapi-baseline.json', script: 'tools/stateapi_lint.py', args: ['--root', '.', '--baseline', '.stateapi-baseline.json', '--update-baseline'] }
];

function pushGateRegenCommand(artifact) {
  return ['python', artifact.script, ...artifact.args].join(' ');
}

// Runs after git init so `git ls-files tools/` (gen_tool_index) sees the scaffolded tree.
// Failures never abort the scaffold: each one prints a WARN naming the file and its regenerate
// command, and the pre-push hook plus `aesop doctor` fail closed until it is generated.
// The generators are independent (each reads the tree and writes its own file), so they run
// concurrently; wall time is the slowest one, not the sum. AESOP_SKIP_PUSH_GATE_ARTIFACTS=1
// skips generation for callers that never push (the hook-install contract tests set it).
// Each generator prints one `[push-gate] <script> ok|FAILED in <ms> ms` line when it finishes,
// so a CI deadline red carries the per-generator durations (CI-A1 / G1.3).
function runPushGateGenerator(py, artifact, targetDir) {
  const name = path.basename(artifact.script);
  const t0 = Date.now();
  return new Promise((resolve) => {
    execFile(py, [artifact.script, ...artifact.args], {
      cwd: targetDir,
      encoding: 'utf8',
      timeout: 120000,
      windowsHide: true
    }, (err, _stdout, stderr) => {
      const ms = Date.now() - t0;
      if (err) {
        const detail = String(stderr || err.message || '').split('\n').find(l => l.trim()) || 'unknown error';
        console.log(`[push-gate] ${name} FAILED in ${ms} ms: ${detail.trim()}`);
      } else {
        console.log(`[push-gate] ${name} ok in ${ms} ms`);
      }
      resolve(err || null);
    });
  });
}

async function generatePushGateArtifacts(targetDir) {
  const hint = (artifact) => `  regenerate with: cd ${targetDir} && ${pushGateRegenCommand(artifact)}`;
  if (process.env.AESOP_SKIP_PUSH_GATE_ARTIFACTS === '1') {
    console.log('  Push-gate artifacts skipped (AESOP_SKIP_PUSH_GATE_ARTIFACTS=1).');
    return;
  }
  if (!fs.existsSync(path.join(targetDir, '.git'))) {
    console.warn('⚠ No git repository: push-gate artifacts were not generated (the pre-push hook will block until they are).');
    PUSH_GATE_ARTIFACTS.forEach(a => console.warn(`  ${a.file}\n${hint(a)}`));
    return;
  }
  const py = resolvePythonInterpreter();
  if (!py) {
    PUSH_GATE_ARTIFACTS.forEach(a => {
      console.warn(`⚠ No python interpreter: could not generate ${a.file}.`);
      console.warn(hint(a));
    });
    return;
  }
  console.log(`[push-gate] starting ${PUSH_GATE_ARTIFACTS.length} generators`);
  const allStart = Date.now();
  const results = await Promise.all(
    PUSH_GATE_ARTIFACTS.map(a => runPushGateGenerator(py, a, targetDir).then(err => ({ a, err })))
  );
  console.log(`[push-gate] all ${PUSH_GATE_ARTIFACTS.length} generators done in ${Date.now() - allStart} ms`);
  for (const { a, err } of results) {
    if (err) {
      console.warn(`⚠ Could not generate ${a.file}; the pre-push hook will block until it exists.`);
      console.warn(hint(a));
    } else {
      console.log(`✓ Generated ${a.file} (regenerate: ${pushGateRegenCommand(a)})`);
    }
  }
  console.log('  Commit the generated push-gate files with your first commit: git add -A && git commit -m "Add aesop push-gate artifacts"');
}

function installPreCommitWaveguard(targetDir, templateRoot) {
  // Install the pre-commit waveguard hook to prevent commits during a wave
  // Resolve real git directory (handles worktree case where .git is a file)
  const gitDir = resolveRealGitDir(targetDir);
  if (!gitDir) {
    // No git repo or resolution failed, skip hook installation silently
    return;
  }

  // SECURITY: Check if resolved gitDir is a symlink/junction (refuse to follow it outside targetDir)
  try {
    const gitDirLstat = fs.lstatSync(gitDir);
    if (gitDirLstat.isSymbolicLink()) {
      console.warn('⚠ Warning: git directory is a symlink (security risk)');
      console.warn('  Skipping pre-commit hook installation. Please remove the symlink and re-run scaffold.');
      return;
    }
  } catch (e) {
    // lstat failed; proceed (may be a permission issue)
  }

  // Ensure hooks directory exists
  const gitHooksDir = resolveGitHooksDir(targetDir, gitDir);
  if (!fs.existsSync(gitHooksDir)) {
    try {
      fs.mkdirSync(gitHooksDir, { recursive: true });
    } catch (e) {
      console.warn(`⚠ Warning: Failed to create hooks directory at ${gitHooksDir}`);
      console.warn(`  ${e.message}`);
      return;
    }
  }

  // SECURITY: Check if gitHooksDir is a symlink (refuse to install through symlinked dir)
  try {
    const hooksLstat = fs.lstatSync(gitHooksDir);
    if (hooksLstat.isSymbolicLink()) {
      console.warn('⚠ Warning: hooks directory is a symlink (security risk)');
      console.warn('  Skipping pre-commit hook installation. Please remove the symlink and re-run scaffold.');
      return;
    }
  } catch (e) {
    // lstat failed; proceed (may be a permission issue)
  }

  const waveguardSource = path.join(templateRoot, 'hooks', 'pre-commit-waveguard.sh');
  const preCommitDest = path.join(gitHooksDir, 'pre-commit');

  if (!fs.existsSync(waveguardSource)) {
    // Waveguard source doesn't exist, skip
    return;
  }

  // Check if pre-commit hook already exists
  if (fs.existsSync(preCommitDest)) {
    // SECURITY: Check if existing pre-commit is a symlink (refuse to follow it)
    try {
      const destLstat = fs.lstatSync(preCommitDest);
      if (destLstat.isSymbolicLink()) {
        console.warn('⚠ Warning: Existing .git/hooks/pre-commit is a symlink (security risk)');
        console.warn('  Skipping pre-commit hook installation. Please remove the symlink and re-run scaffold.');
        return;
      }
    } catch (e) {
      // lstat failed; proceed
    }

    // Backup existing pre-commit hook
    const backupPath = path.join(gitHooksDir, 'pre-commit.waveguard-backup');
    if (!fs.existsSync(backupPath)) {
      // Only backup if we haven't already
      try {
        const existingContent = fs.readFileSync(preCommitDest, 'utf8');
        // Check if waveguard is already in the hook
        if (existingContent.includes('pre-commit-waveguard')) {
          console.log('✓ Pre-commit waveguard already installed (no changes)');
          return;
        }
        // Backup the existing hook
        fs.copyFileSync(preCommitDest, backupPath);
        console.log('✓ Backed up existing pre-commit hook to .git/hooks/pre-commit.waveguard-backup');
      } catch (e) {
        // Failed to backup, still try to install
      }
    }
  }

  // Create wrapper script that calls the waveguard hook
  const wrapperScript = `#!/usr/bin/env bash
set -uo pipefail

repo_root=$(git rev-parse --show-toplevel 2>/dev/null || echo "")
if [ -z "$repo_root" ]; then
  exit 1
fi

waveguard_hook="$repo_root/hooks/pre-commit-waveguard.sh"
if [ -f "$waveguard_hook" ]; then
  bash "$waveguard_hook"
  waveguard_exit=$?
  if [ $waveguard_exit -ne 0 ]; then
    exit $waveguard_exit
  fi
fi

dispatch_hook="$repo_root/hooks/pre-commit-dispatch-lint.sh"
if [ -f "$dispatch_hook" ]; then
  bash "$dispatch_hook"
  dispatch_exit=$?
  if [ $dispatch_exit -ne 0 ]; then
    exit $dispatch_exit
  fi
fi

backup_hook="$repo_root/.git/hooks/pre-commit.waveguard-backup"
if [ -f "$backup_hook" ] && [ -x "$backup_hook" ]; then
  bash "$backup_hook"
  exit $?
fi

exit 0
`;

  // Install the hook using copyFileSync (not symlink) to avoid dangling links
  if (fs.existsSync(preCommitDest)) {
    fs.unlinkSync(preCommitDest);
  }
  fs.writeFileSync(preCommitDest, wrapperScript);

  // Ensure hook is executable
  try {
    fs.chmodSync(preCommitDest, 0o755);
  } catch (e) {
    // On Windows, chmod fails harmlessly; on POSIX, warn the user to chmod manually
    if (process.platform !== 'win32') {
      console.warn('⚠ Warning: Failed to chmod +x the pre-commit hook. Please run manually:');
      console.warn(`  chmod +x "${preCommitDest}"`);
    }
  }

  // Verify the hook exists where git reads it before claiming success
  if (!fs.existsSync(preCommitDest)) {
    throw new Error(`pre-commit waveguard hook is not at ${preCommitDest} after writing; refusing to report success.`);
  }
  console.log(`✓ Installed pre-commit waveguard hook to ${hookDisplayPath(targetDir, gitDir, gitHooksDir, 'pre-commit')}`);
}

function installPrePushHook(targetDir, templateRoot) {
  // Resolve real git directory (handles worktree case where .git is a file)
  const gitDir = resolveRealGitDir(targetDir);
  if (!gitDir) {
    // No git repo or resolution failed, skip hook installation silently
    return;
  }

  // SECURITY: Check if resolved gitDir is a symlink/junction (refuse to follow it outside
  // targetDir). This mirrors the gitHooksDir/hookDest checks below — git dir must be
  // validated before anything derived from it is trusted.
  try {
    const gitDirLstat = fs.lstatSync(gitDir);
    if (gitDirLstat.isSymbolicLink()) {
      console.warn('⚠ Warning: git directory is a symlink (security risk)');
      console.warn('  Skipping hook installation. Please remove the symlink and re-run scaffold.');
      return;
    }
  } catch (e) {
    // lstat failed; proceed (may be a permission issue)
  }

  // Ensure hooks directory exists
  const gitHooksDir = resolveGitHooksDir(targetDir, gitDir);
  if (!fs.existsSync(gitHooksDir)) {
    try {
      fs.mkdirSync(gitHooksDir, { recursive: true });
    } catch (e) {
      console.warn(`⚠ Warning: Failed to create hooks directory at ${gitHooksDir}`);
      console.warn(`  ${e.message}`);
      return;
    }
  }

  // SECURITY: Check if gitHooksDir is a symlink (refuse to install through symlinked dir)
  try {
    const hooksLstat = fs.lstatSync(gitHooksDir);
    if (hooksLstat.isSymbolicLink()) {
      console.warn('⚠ Warning: hooks directory is a symlink (security risk)');
      console.warn('  Skipping hook installation. Please remove the symlink and re-run scaffold.');
      return;
    }
  } catch (e) {
    // lstat failed; proceed (may be a permission issue)
  }

  const hookSource = path.join(templateRoot, 'hooks', 'pre-push-policy.sh');
  const hookDest = path.join(gitHooksDir, 'pre-push');

  if (!fs.existsSync(hookSource)) {
    // Hook source doesn't exist, skip
    return;
  }

  const hookSourceContent = fs.readFileSync(hookSource, 'utf8');

  // Check if hook already exists
  if (fs.existsSync(hookDest)) {
    // SECURITY: Check if existing hookDest is a symlink (refuse to follow it)
    try {
      const destLstat = fs.lstatSync(hookDest);
      if (destLstat.isSymbolicLink()) {
        console.warn('⚠ Warning: Existing .git/hooks/pre-push is a symlink (security risk)');
        console.warn('  Skipping hook installation. Please remove the symlink and re-run scaffold.');
        return;
      }
    } catch (e) {
      // lstat failed; proceed
    }

    const existingContent = fs.readFileSync(hookDest, 'utf8');

    // If content matches, it's idempotent, do nothing
    if (existingContent === hookSourceContent) {
      console.log('✓ Pre-push hook already installed (no changes)');
      return;
    }

    // Different hook exists
    if (!forceFlag) {
      console.warn('⚠ Warning: A different pre-push hook already exists at ' + hookDest);
      console.warn('  Use --force to replace it, or customize manually.');
      return;
    }

    // --force: replace the existing hook
    console.log('✓ Replacing existing pre-push hook with --force');
  }

  // Install the hook
  // Use copyFileSync on all platforms to avoid dangling symlinks after npx cache clean
  // which would disable branch protection and the secret gate
  if (fs.existsSync(hookDest)) {
    fs.unlinkSync(hookDest);
  }
  fs.copyFileSync(hookSource, hookDest);

  // Ensure hook is executable
  try {
    fs.chmodSync(hookDest, 0o755);
  } catch (e) {
    // On Windows, chmod fails harmlessly; on POSIX, warn the user to chmod manually
    if (process.platform !== 'win32') {
      console.warn('⚠ Warning: Failed to chmod +x the pre-push hook. Please run manually:');
      console.warn(`  chmod +x "${hookDest}"`);
    }
  }

  // Verify the hook exists where git reads it before claiming success
  if (!fs.existsSync(hookDest)) {
    throw new Error(`pre-push hook is not at ${hookDest} after writing; refusing to report success.`);
  }
  console.log(`✓ Copied pre-push policy hook to ${hookDisplayPath(targetDir, gitDir, gitHooksDir, 'pre-push')}`);
}

// Main execution function (skip if runtime command detected)
if (!isRuntimeCommand) {
  (async () => {
    try {
      let finalProjectName = projectName;
    let finalReposStr = reposStr;
    let finalDomainsStr = domainsStr;
    let finalRepoUrlsStr = repoUrlsStr;
    let finalTargetDir = targetDir;
    let configPath = path.join(targetDir, 'aesop.config.json');
    let dashboardPort = 8770;
    const noGitFlag = args.includes('--no-git');

    let wizardRl = null;

    // Handle wizard mode
    if (wizardMode && interactiveSession && !yesFlag) {
      wizardRl = readline.createInterface({
        input: process.stdin,
        output: process.stdout
      });

      console.log('\n🪄 Aesop interactive onboarding wizard');
      console.log('═'.repeat(50));
      console.log('Answer these 4 questions to set up your fleet in 60 seconds.');
      console.log('Press Enter to accept defaults (shown in parentheses).\n');

      // Q1: Project name
      finalProjectName = await promptUser(wizardRl, 'Project name', 'my-fleet');

      // Q2: Repos to watch
      console.log('\nDiscovering git repos in your home directory...');
      const discoveredRepos = discoverRepos(os.homedir());
      let selectedRepos = '';

      if (discoveredRepos.length > 0) {
        console.log(`Found ${discoveredRepos.length} git repo(s):\n`);
        discoveredRepos.forEach((repo, i) => {
          console.log(`  ${i + 1}. ${repo.name} (${repo.path})`);
        });
        console.log('\nEnter repo paths to watch (comma-separated), or press Enter to skip:');
        selectedRepos = await promptUser(wizardRl, 'Repos', '');
        if (!selectedRepos && discoveredRepos.length > 0) {
          // Auto-select the first discovered repo if user presses Enter
          selectedRepos = discoveredRepos[0].path;
          console.log(`  → Using: ${selectedRepos}`);
        }
      } else {
        selectedRepos = await promptUser(wizardRl, 'Repos to watch (paths, comma-separated)', '');
      }
      finalReposStr = selectedRepos;

      // Q3: Dashboard port (with availability check)
      let port = '';
      while (!port) {
        port = await promptUser(wizardRl, 'Dashboard port', '8770');
        const validPort = validatePort(port);
        if (!validPort) {
          console.log('  ✗ Invalid port. Must be a number between 1 and 65535.');
          port = '';
        } else {
          // Check if port is available
          const available = await isPortAvailable(validPort);
          if (!available) {
            console.log(`  ⚠ Port ${validPort} is in use. Trying next available port...`);
            const nextPort = await findAvailablePort(validPort);
            if (nextPort !== validPort) {
              console.log(`  → Using port ${nextPort} instead`);
              dashboardPort = nextPort;
            } else {
              dashboardPort = validPort;
            }
            port = validPort.toString();  // Exit loop
          } else {
            dashboardPort = validPort;
          }
        }
      }

      // Q4: Brain root
      const brainRoot = await promptUser(wizardRl, 'Brain root directory', '~/.claude');

      console.log('\n✨ Scaffolding your fleet...\n');

      // Update config path for wizard-generated config
      configPath = path.join(finalTargetDir, 'aesop.config.json');
    } else if (yesFlag && wizardMode) {
      // Non-interactive defaults for wizard mode with --yes
      finalProjectName = 'my-fleet';
      finalReposStr = '';
      // Find available port
      dashboardPort = await findAvailablePort(8770);
      console.log('🪄 Running onboarding wizard with defaults (--yes)');
    } else if (!wizardMode && finalProjectName) {
      // Headless mode: check and find available port
      dashboardPort = await findAvailablePort(8770);
      if (dashboardPort !== 8770) {
        console.log(`ℹ Port 8770 is in use, using port ${dashboardPort} instead`);
      }
    }

    // Copy template files
    filesToCopy.forEach(item => {
      const src = path.join(templateRoot, item);
      const dest = path.join(finalTargetDir, item);
      if (fs.existsSync(src)) {
        let skipEntry;
        if (item === 'hooks') skipEntry = isShippedHookTestEntry;
        else if (item === 'docs') skipEntry = isAesopOnlyDocEntry;
        copyRecursive(src, dest, skipEntry);
        console.log(`✓ Copied ${item}`);
      }
    });

    // Create state/ directory
    const stateDir = path.join(finalTargetDir, 'state');
    if (!fs.existsSync(stateDir)) {
      fs.mkdirSync(stateDir, { recursive: true });
      console.log('✓ Created state/ directory');
    }

    // If --name or wizard provided, generate CLAUDE.md and aesop.config.json
    if (finalProjectName) {
      // Generate CLAUDE.md from template
      const templatePath = path.join(finalTargetDir, 'CLAUDE-TEMPLATE.md');
      const claudeMdPath = path.join(finalTargetDir, 'CLAUDE.md');
      // Non-destructive: an existing CLAUDE.md / aesop.config.json is kept unless --force.
      // Every skipped file is printed so a re-run never silently rewrites user edits.
      if (fs.existsSync(templatePath)) {
        if (fs.existsSync(claudeMdPath) && !forceFlag) {
          console.log('- Kept existing CLAUDE.md (use --force to overwrite)');
        } else {
          const templateContent = fs.readFileSync(templatePath, 'utf8');
          const claudeContent = substituteTemplate(templateContent, finalProjectName, finalDomainsStr, finalReposStr);
          fs.writeFileSync(claudeMdPath, claudeContent);
          console.log('✓ Generated CLAUDE.md (from template with substitutions)');
        }
      }

      if (fs.existsSync(configPath) && !forceFlag) {
        console.log('- Kept existing aesop.config.json (use --force to overwrite)');
      } else {
        // Generate aesop.config.json with the determined port
        const config = generateConfigJson(finalTargetDir, templateRoot, finalProjectName, finalReposStr, finalRepoUrlsStr, dashboardPort);
        fs.writeFileSync(configPath, JSON.stringify(config, null, 2));
        console.log('✓ Generated aesop.config.json (configured for your repos)');
      }
    }

    // Copy MEMORY-TEMPLATE.md as MEMORY-SEED.md
    const memoryTemplatePath = path.join(templateRoot, 'docs', 'MEMORY-TEMPLATE.md');
    const memorySeedPath = path.join(finalTargetDir, 'MEMORY-SEED.md');
    if (fs.existsSync(memoryTemplatePath) && !fs.existsSync(memorySeedPath)) {
      fs.copyFileSync(memoryTemplatePath, memorySeedPath);
      console.log('✓ Copied MEMORY-SEED.md (template for your facts)');
    }

    // Initialize git repo if needed (BEFORE installing hooks)
    initializeGitRepo(finalTargetDir, noGitFlag);

    // Generate the push-gate artifacts the hook reads (needs the git tree from the step above)
    await generatePushGateArtifacts(finalTargetDir);

    // Install the pre-push hook (only works if .git exists)
    installPrePushHook(finalTargetDir, templateRoot);

    // Install the pre-commit waveguard hook (only works if .git exists)
    installPreCommitWaveguard(finalTargetDir, templateRoot);

    // Install skills where Claude Code can actually find them, and (opt-in) deps
    installSkills(finalTargetDir, { force: forceFlag, skip: noSkillsFlag });
    installDependencies(finalTargetDir, { enabled: installDepsFlag });

    console.log(`\n✅ Scaffolded aesop template into "${finalTargetDir}" (${copiedCount} files)`);

    if (wizardMode && wizardRl) {
      // Wizard mode: print next steps and offer to run watchdog
      await printNextStepsAndWatchdog(wizardRl, finalTargetDir, configPath, dashboardPort);
      process.exit(0);
    } else if (wizardMode) {
      // Wizard mode with --yes flag (non-interactive)
      const resolvedFinalTargetDir = path.resolve(finalTargetDir);
      console.log('\n🎯 NEXT STEPS — Customize, validate, and launch:\n');
      console.log('1. Customize CLAUDE.md domains and team info:');
      console.log(`     cd ${resolvedFinalTargetDir}`);
      console.log('     Edit CLAUDE.md — update domains, team, and project details');
      console.log('');
      console.log('2. Set real repository URLs in aesop.config.json:');
      console.log('     Edit aesop.config.json — replace placeholder URLs (https://github.com/user/...) with actual repo URLs');
      console.log('');
      console.log('3. Skills were installed to ~/.claude/skills/ automatically (see above):');
      console.log('     Restart Claude Code to pick them up — skills are enumerated at startup.');
      console.log('     Re-run with --no-skills to skip, or --force to overwrite your own versions.');
      console.log('');
      console.log('4. Run preflight checks:');
      console.log('     aesop doctor  (or: npx @matt82198/aesop doctor)');
      console.log('');
      console.log('5. Launch watchdog (one-time smoke test):');
      console.log('     bash daemons/run-watchdog.sh --once');
      console.log('');
      console.log(`6. Launch dashboard (on localhost:${dashboardPort}):`);
      console.log('     python3 ui/serve.py  (or python as fallback)');
      console.log('');
      console.log('📖 Optional: Set up your brain (Claude Code orchestration memory):\n');
      console.log('  mkdir -p ~/.claude/memory');
      console.log('  # if ~/.claude/CLAUDE.md already exists, back it up or merge it first:');
      console.log('  cp ~/.claude/CLAUDE.md ~/.claude/CLAUDE.md.bak  (skip if there is no existing file)');
      console.log(`  cp ${resolvedFinalTargetDir}/CLAUDE.md ~/.claude/CLAUDE.md  (review and customize)`);
      console.log(`  cp ${resolvedFinalTargetDir}/MEMORY-SEED.md ~/.claude/MEMORY.md  (then add your facts)`);
      process.exit(0);
    } else if (finalProjectName) {
      const resolvedFinalTargetDir = path.resolve(finalTargetDir);
      console.log('\n✅ Headless scaffolding complete!\n');
      console.log('🎯 NEXT STEPS — Customize, validate, and launch:\n');
      console.log('1. Customize CLAUDE.md domains and team info:');
      console.log(`     cd ${resolvedFinalTargetDir}`);
      console.log('     Edit CLAUDE.md — update domains, team, and project details');
      console.log('');
      console.log('2. Set real repository URLs in aesop.config.json:');
      console.log('     Edit aesop.config.json — replace placeholder URLs (https://github.com/user/...) with actual repo URLs');
      console.log('');
      console.log('3. Skills were installed to ~/.claude/skills/ automatically (see above):');
      console.log('     Restart Claude Code to pick them up — skills are enumerated at startup.');
      console.log('     Re-run with --no-skills to skip, or --force to overwrite your own versions.');
      console.log('');
      console.log('4. Run preflight checks:');
      console.log('     aesop doctor  (or: npx @matt82198/aesop doctor)');
      console.log('');
      console.log('5. Launch watchdog (one-time smoke test):');
      console.log('     bash daemons/run-watchdog.sh --once');
      console.log('');
      console.log(`6. Launch dashboard (on localhost:${dashboardPort}):`);
      console.log('     python3 ui/serve.py  (or python as fallback)');
      console.log('');
      console.log('📖 Optional: Set up your brain (Claude Code orchestration memory):\n');
      console.log('  mkdir -p ~/.claude/memory');
      console.log('  # if ~/.claude/CLAUDE.md already exists, back it up or merge it first:');
      console.log('  cp ~/.claude/CLAUDE.md ~/.claude/CLAUDE.md.bak  (skip if there is no existing file)');
      console.log(`  cp ${resolvedFinalTargetDir}/CLAUDE.md ~/.claude/CLAUDE.md  (review and customize)`);
      console.log(`  cp ${resolvedFinalTargetDir}/MEMORY-SEED.md ~/.claude/MEMORY.md  (then add your facts)`);
    } else {
      const resolvedFinalTargetDir = path.resolve(finalTargetDir);
      console.log('\n✅ Scaffold complete!\n');
      console.log('🎯 NEXT STEPS — Customize, validate, and launch:\n');
      console.log('1. Create aesop.config.json from example:');
      console.log('     cp aesop.config.example.json aesop.config.json');
      console.log(`     cd ${resolvedFinalTargetDir}`);
      console.log('     Edit aesop.config.json with your configuration and actual repository URLs');
      console.log('');
      console.log('2. Customize CLAUDE.md domains and team info:');
      console.log('     Edit CLAUDE-TEMPLATE.md and save as CLAUDE.md');
      console.log('     Update domains, team, and project details');
      console.log('');
      console.log('3. Skills were installed to ~/.claude/skills/ automatically (see above):');
      console.log('     Restart Claude Code to pick them up — skills are enumerated at startup.');
      console.log('     Re-run with --no-skills to skip, or --force to overwrite your own versions.');
      console.log('');
      console.log('4. Run preflight checks:');
      console.log('     aesop doctor  (or: npx @matt82198/aesop doctor)');
      console.log('');
      console.log('5. Launch watchdog (one-time smoke test):');
      console.log('     bash daemons/run-watchdog.sh --once');
      console.log('');
      console.log(`6. Launch dashboard (on localhost:${dashboardPort}):`);
      console.log('     python3 ui/serve.py  (or python as fallback)');
      console.log('');
      console.log('📖 Optional: Set up your brain (Claude Code orchestration memory):\n');
      console.log('  mkdir -p ~/.claude/memory');
      console.log('  # if ~/.claude/CLAUDE.md already exists, back it up or merge it first:');
      console.log('  cp ~/.claude/CLAUDE.md ~/.claude/CLAUDE.md.bak  (skip if there is no existing file)');
      console.log(`  cp ${resolvedFinalTargetDir}/CLAUDE-TEMPLATE.md ~/.claude/CLAUDE.md  (then edit domains/team info)`);
      console.log(`  cp ${resolvedFinalTargetDir}/MEMORY-SEED.md ~/.claude/MEMORY.md  (then add your facts)`);
    }
    console.log('\nFor full documentation, see the README.md in the scaffolded directory.');
    process.exit(0);
    } catch (err) {
      console.error(`Error scaffolding template: ${err.message}`);
      process.exit(1);
    }
  })();
}
}

if (!bareTtyEntry) {
  startScaffold();
}
