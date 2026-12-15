# bin/ — CLI scaffolder, runtime commands, and Python dispatch table
**Domain**: Node.js CLI entry point (`bin/cli.js`): scaffolds aesop orchestration template, interactive onboarding wizard, runtime subcommand dispatch (doctor/watch/dash/status/fleet/health-score/reproduce/init), and Python tools dispatch table (lint/gate/verify/wave/state/tracker/cost/bench/health/transcript).
## Universal rules (every domain)
- Feature branch only, never main; every push gated by `python tools/secret_scan.py --staged` exit 0.
- Tests never pollute cwd or global git config; temp dirs only; dummy secrets are runtime-concatenated, never literal.
- In worktrees use ABSOLUTE paths under the worktree for every write.
- Domain docs stay minimal-but-complete; update this file in the same PR as code it describes.
## Invocation modes
`aesop report change-summary|proof-receipt [--haiku-fallback]` reads a packet from stdin and returns the result and its verified source pointer. The command contract is in `chat/CLAUDE.md`.
**CI failure excerpts** stream a UTF-8 log and print a JSON array in log order. Save `gh run view RUN --json jobs > jobs.json`, then run `gh run view RUN --log | aesop excerpt --log - --jobs jobs.json` for GitHub permalinks. Use the same run attempt for both commands. For a raw single-step log, supply `--job <id-or-name> --step <name>`. GitHub anchors use `<job.url>#step:<step.number>:<line>`. This assumes each supplied step starts at its first original line and includes every row in order, including blank lines. `--log-failed` may omit whole steps. The metadata supplies their actual numbers. Parent and assertion records keep the 1-based step-local line and verbatim input text including any timestamp and gh prefix.
Each excerpt includes suite, subcase, test ID, parent, assertion and `source`. The pointer targets the assertion when unique, otherwise its failure heading or runner failure line. Without unique job and step metadata, it uses `<file>:<physical-line>` or `-:<physical-line>` for stdin. Save the input and pass its path to share a local pointer. Missing or ambiguous evidence is `"unknown"`. No failures yields `[]`. Exit 0 indicates success and exit 2 an argument or input error.

**Stdio pipe** (`aesop pipe [stdio flags]`, and bare `aesop` with stdin or stdout not a TTY): runs `node stdio/cli.mjs <flags>` with `stdio: 'inherit'`, before any scaffolding. Flags such as `--input-format`/`--output-format` pass through untouched. Exit code propagates; a signal or spawn failure exits 2. Semantics are in stdio/CLAUDE.md. Without a TTY on stdin or stdout, bare `aesop` is the pipe and writes exactly one stderr line at entry: `aesop: no TTY detected, reading stdin as a pipe; run wizard to scaffold`. The decision is `detectMode` in `stdio/tty-decision.js`, re-exported by `stdio/tty.mjs`; `bin/cli.js` has no other TTY check. **Chat** (`aesop chat`, chat/CLAUDE.md): with a TTY on both, bare `aesop` runs the wizard unless `--chat-default` or `AESOP_DEFAULT=chat` opens chat. `shouldEnterChat` in chat/cli.mjs is the single chat-entry decider; `bin/cli.js` calls it once, from `bareTtyEntry`, before the scaffold steps (target dir, template copy) run.
- **Ask, Post & Peers**: `aesop ask [--model p/m] [--system t] [--json] [--timeout s] "<prompt>"` dispatches to `chat/ask.mjs` (`runAsk`; exit 0/2/3/4/5/6; `tests/chat-ask.test.mjs`). `aesop post` (`--from <name>` or `--to orchestrator`) and `aesop peers` (`[--json]` or `use <kind> "<task>"`) dispatch to `chat/peer_bus.mjs` (`postCli`, `peersCli`; reads `~/.claude/docs/worker-roster.md` live; `tests/chat-peer-bus.test.mjs`). Auth/model verbs (`auth login|status|logout`, `model list|use|current`) dispatch to `auth/cli.mjs` before scaffolding (exit 0/2/3).

**Scaffolder** (creates new fleet):
- Top-level gate (runs before any filesystem work; the `--control` check runs first on every path, namespace and auth/model passthrough included, and the other gates are skipped for `aesop <namespace> ...` passthrough): a `--control` or `--control=<x>` argument exits 2 with the bare stderr line `CONTROL_CHANNEL_MESSAGE` from stdio/pipe.mjs (`bin/cli.js` does not test the flag itself: it sends the whole argv to the auth child via `runAuthChild`, and `auth/cli.mjs` applies `hasControlFlag` and prints the line; control records exist only on the stream-json pipe; no scaffold help is printed); `--version`/`-v` print the package.json version and exit 0; any `-` argument not in `DOCUMENTED_FLAGS` prints `unknown option` with no value echoed, plus help to stderr and exits 2; `--global` is a documented flag (`doctor --global` runs the `~/.claude/skills` check). Tests: `tests/cli-version-unknown-flags.test.mjs`, `tests/doctor-layout-mode.test.mjs`.
- `npx @matt82198/aesop` → with a TTY on stdin and stdout, scaffolds to `./aesop-fleet` (default); without a TTY, bare `aesop` is the stdio pipe (see Invocation modes)
- `npx @matt82198/aesop my-fleet` → scaffolds to `./my-fleet`
- `npx @matt82198/aesop my-fleet --force` → re-scaffold and replace `.git/hooks/pre-push`
- `npx @matt82198/aesop --name "api" --domains "server,worker" --repos "/path/repo"` → headless scaffold (no interactive prompts); `--repos` entries must each be existing directories (missing/file/URL → bad entries printed, exit 2, before any filesystem work; URLs belong in `--repo-urls`); summary `cp ~/.claude/CLAUDE.md` lines are printed text only, each after a backup step. 
  Scaffolds skip `hooks/**/*.test.mjs` (`isShippedHookTestEntry` in `cli.js`) so an adopter's coverage gate sees no orphaned hook tests. Scaffolds also skip `docs/archive/MACHINERY-MAP.md` (`isAesopOnlyDocEntry` in `cli.js`, exact filename, docs/ copy only): the map cites aesop-only targets (ci.yml, verify-receipt.yml, bin/cli.js, STATE.md) a scaffold never ships, so `check_machinery_map_symbols` would fail in every adopter tree. Test: `tests/scaffold-no-machinery-map.test.mjs`. Scaffolds also skip ignored artifact directories at any depth (`IGNORED_ARTIFACT_NAMES` and `isIgnoredArtifactEntry` in `cli.js`: node_modules, aesop-fleet, .git, .venv, venv, build, coverage, Python test/type/lint caches; `dist` excluded because tracked `ui/web/dist` is served). Tests: `tests/cli-config.test.mjs`, `tests/scaffold-ignores-artifacts.test.mjs`.

**Wizard** (guided setup, ~60 sec):
- `npx @matt82198/aesop wizard` → prompts: project name (default: "my-fleet"), repos (auto-discover from `~`), port (default: 8770, validates 1–65535), brain root (default: `~/.claude`) - `npx @matt82198/aesop wizard --yes` → uses all defaults, no prompts (CI-safe); non-TTY input auto-skips prompts

**Bare-TTY chat error path** (`bin/cli.js` onOk boundary, ~lines 245-249): a synchronous throw from `shouldEnterChat` or `startScaffold` is caught, printed as one `Error:` stderr line with no stack trace, and exits 2.

**Runtime commands** (after scaffolding; dispatch pattern in cli.js). `doctor`, `watch`, `dash`, `status`, `fleet`, `health`, `health-score`, `reproduce`, `init` and `runner` (`install|remove`) are dispatched from cli.js. Every one of them except `health` prints a per-subcommand usage block on `--help|-h` (`SUBCOMMAND_HELP` in `cli.js`) and exits 0 before any side effect (no scaffolding, no readiness run, no dashboard launch). `health` is a Python namespace (`pythonNamespaces`), so `health --help|-h` prints the namespace usage and verb list instead (exit 0, before dispatch). Tests: `tests/cli-subcommand-help.test.mjs` (init, doctor), `tests/cli-runtime-help.test.mjs` (the rest).
```javascript
const runtimeCommands = ['doctor', 'watch', 'dash', 'status', 'fleet', 'health', 'health-score', 'reproduce', 'init', 'runner'];
// 'init' dispatches to Python: spawnSync('python3', ['tools/init_project.py', '--dir', '.', ...])
// All others load+run a Node module:
const commandMap = {
  'doctor': '../tools/doctor.js',   // Preflight check (Node, Python, git, config, dirs, hooks, port)
  'watch': '../tools/watch.js',     // Launch daemon; spawns daemons/run-watchdog.sh
  'dash': '../tools/dash.js',       // Launch web dashboard; spawns python3 ui/serve.py (default localhost:8770)
  'status': '../tools/status.js',   // One-shot snapshot (heartbeats, port, git branch)
  'fleet': '../tools/fleet.js',     // One-shot JSON snapshot (agents, heartbeats, tracker, orchestrator; Node STDLIB only, graceful degrade)
  'health': '../tools/health.js'    // Fleet health aggregator (heartbeats, alerts, orchestrator, tracker; Python wrapper)
};
require(commandMap[args[0]]); // Load + run; returns immediately after
```

**Init command** (`npx @matt82198/aesop init`):
- Scaffolds aesop orchestration into the CURRENT directory (not a new fleet dir)
- Creates: CLAUDE.md, domain CLAUDE.md for first code dir, aesop.config.json, state/.gitkeep, .github/workflows/ci.yml, pre-push hook
- Flags: `--name <name>` (project name, auto-detected from git remote), `--force` (overwrite existing files), `--ci-mode hosted|self-hosted-runner|local-receipt-gate` + `--self-hosted-labels L1,L2` (CI workflow template from templates/ci/ and the `ci` block of aesop.config.json; see docs/CI-MODES.md)
- Delegates to `tools/init_project.py` via spawnSync (python3 with python fallback)
- Non-destructive by default: an existing `CLAUDE.md` or `aesop.config.json` is kept and a `- Kept existing ...` line is printed; `--force` overwrites them. Tests: `tests/test_init_project.py`.

**CI-modes surface** (docs/CI-MODES.md): `doctor [--json]` appends a REPORT-ONLY "CI capability" table (mode -> runnable here, from `tools/ci_capability.py`; never fails the doctor) and validates the config `ci` block via `tools/ci_config.js` (Node mirror of `tools/common.py validate_ci_config`); `runner install|remove [...]` dispatches to `tools/runner_install.py` through the fail-closed propagator (preflight refuses on Smart App Control / UMCI boxes and on public repos without all_external_contributors fork approval; `--dry-run` plans only). Tests: `tests/ci-modes.test.mjs`.

**Python dispatch table** (`aesop <namespace> <verb> [args...]`):
- Routes to 113 `tools/*.py` scripts via namespace+verb lookup table (Phase 2: additive, no script moves or renames)
- Interpreter resolution: tries `python3` then `python`; verifies interpreter is executable; exits 2 if not found
- Exit codes propagated unchanged: 0 (success), 1 (findings/failure), 2 (usage/could-not-evaluate)
- **Fail-closed propagator**: all spawnSync dispatches (namespaces + `init` and its python fallback) route through `exitCodeFromSpawnResult(result)` — numeric `status` verbatim, but `result.error` or a non-numeric `status` (null = signal-killed, undefined = unknown) exits **2**. Never `result.status || 0`: null collapses to 0, so a SIGTERM/SIGKILL/CI-cancelled `aesop gate secret-scan` reported a passing gate. Requiring `bin/cli.js` as a module (`require.main !== module`) exports the helper instead of running the CLI.
- All args after verb pass through untouched (flags like `--check`, `--json`, `--fix` preserved)
- `aesop <namespace> --help` lists that namespace's verbs and their underlying script paths

**Namespaces and verbs** (via `pythonNamespaces` table in cli.js):
```
aesop lint      encoding|claudemd|commit|deadcode|docstring|filesize|imports|todos|bash
aesop gate      secret-scan|dispatch|spec-contract|portability|stateapi|subprocess|watcher|metrics
aesop verify    dashboard|activity-filter|cost-panel|dispatch-panel|failure-drilldown|prboard|scorecards|submit-encoding|wave-telemetry|test-coverage|counts
aesop wave      check|preflight|manifest-lint|template|scorecard|resume `aesop wave evidence prepare MANIFEST` produces arguments for flat dispatch. `log FILE` and `diff FILE --failure-log LOG` work independently. Pass `-` for binary stdin. `recover SHA --output FILE` writes the verified original bytes to a new file.
aesop state     query|rebuild|verify|ensure
aesop tracker   autoclose|guard|reconcile
aesop cost      ceiling|projection|forecast|econ
aesop bench     run|results
aesop health    check|score|incidents|stall
aesop transcript timeline|replay|digest
```

**Hook/CI integration** (unchanged):
- `hooks/pre-push-policy.sh` and `.github/workflows/*.yml` invoke scripts by absolute path; CLI is parallel, optional front door only
- All 113 scripts remain in `tools/` with exact same names; no moves, renames, or relocations
- Direct script invocation works exactly as before; CLI dispatch is additive

## Scaffold files (filesToCopy array in cli.js lines 243–260)

**Directories copied** (recursive):
`daemons/`, `dash/`, `monitor/`, `tools/`, `ui/`, `docs/`, `state_store/`, `skills/`, `mcp/`, `scan/`, `hooks/`, `driver/`

**Files copied**:
`aesop.config.example.json`, `README.md`, `LICENSE`, `CHANGELOG.md`, `CLAUDE-TEMPLATE.md`, `requirements.txt`, `requirements-dev.txt`

**NOT copied**:
`aesop.config.json` (user must `cp aesop.config.example.json` and edit), `state/` (runtime durable state, git-ignored), `.git/`, `node_modules/`, build artifacts, Python bytecode (`__pycache__/` dirs and `*.pyc` files). `copyRecursive` filters these by name before `statSync`, so a .pyc written or deleted by a concurrent process mid-copy cannot raise ENOENT. Test: `tests/cli-doctor-defects.test.mjs` "DEFECT 6b".

**npm package.json `files` array** (lines 9–36): If adding new dirs/files to `filesToCopy`, add to `files` array so npm publish includes them.

## Skill + dependency installation

Scaffolding installs skills itself; it does not print instructions and hope.
Claude Code only discovers skills under `~/.claude/skills/` (or a project's
`.claude/skills/`), so a skill left in the scaffolded `./skills/` is
undiscoverable and the orchestrator cannot be invoked.

- `installSkills(targetDir, {force, skip})` — copies each `skills/*/` into the
  skills home. **Idempotent**: a skill whose `SKILL.md` matches byte-for-byte is
  reported as already-installed; one that DIFFERS is preserved and warned about
  (stderr), never silently overwritten. `--force` overwrites; `--no-skills` skips.
  Refuses to follow a symlinked skills home (same guard as the pre-push install).
- `AESOP_SKILLS_HOME` — redirects the install target. Tests MUST set it; writing
  to the real `~/.claude` violates the no-global-state test rule.
- `installDependencies(targetDir, {enabled})` — `--install-deps` only, so
  scaffolding stays offline-safe. Runs `npm install` when the target has a
  `package.json` and `pip install -r requirements.txt` when it has one; both
  degrade to a warning on failure rather than aborting the scaffold.
## Worktree support (git worktree .git files)

- **Worktree .git handling**: In git worktrees, `.git` is a FILE (not directory) containing `gitdir: <path>`. 
- **Real git dir resolution**: `resolveRealGitDir()` returns `<targetDir>/.git` for a normal checkout; for a linked worktree (`.git` is a file) it asks `git rev-parse --git-common-dir` and throws when git cannot answer, with no guessed fallback. Hooks dir: `resolveGitHooksDir()` uses the path git reports from `git rev-parse --git-path hooks` for every checkout (honours core.hooksPath); if git cannot answer, a normal install falls back to `<gitDir>/hooks` and a linked worktree exits non-zero and writes no hook. Success lines print only after the hook file exists at that reported path. Test: `tests/scaffold-hook-install.test.mjs`.
- **Hook installation paths**: `installPrePushHook()` and `installPreCommitWaveguard()` install hooks in the directory git reports via resolveGitHooksDir() (the common git dir unless core.hooksPath is set), preventing ENOTDIR crashes. `installPreCommitWaveguard()`'s wrapper also chains `hooks/pre-commit-dispatch-lint.sh` after the waveguard step (fail-closed dispatch gate; skipped only if the hook file is absent).
- **Security**: symlink checks on `.git` and hooks directories preserved throughout resolution.

## Invariants

- **Idempotent on empty targets**: Fails if `targetDir` exists and is non-empty (except `.git`, aesop scaffolded dirs). Safe to retry.
- **Skill install never clobbers**: a divergent installed skill survives scaffold unless `--force`.
- **Push-gate artifacts are generated, not shipped**: after git init, the scaffold runs the repo's own regenerate commands (`PUSH_GATE_ARTIFACTS` in cli.js) for `tools/INDEX.md` and `.pyflakes-baseline.json`, `.subprocess-guard-baseline.json`, `.portability-baseline.json`, `.stateapi-baseline.json`, one line each. They are left for the adopter's first commit; a failure prints a WARN with the regenerate command, and the hook and `doctor` fail closed until it is fixed. The generators run concurrently; `AESOP_SKIP_PUSH_GATE_ARTIFACTS=1` skips them (used only by tests that never push). Timing is printed to stdout so a CI deadline red carries durations: `[push-gate] starting <n> generators`, then one `[push-gate] <script> ok|FAILED in <ms> ms` per generator as it finishes, then `[push-gate] all <n> generators done in <ms> ms` (CI-A1; test: `tests/push-gate-generator-timing.test.mjs`).
- **Symlink guard**: Rejects symlinks in target dir (lstat check, not stat); prevents escaping targetDir during copy.
- **Portable paths**: No machine-specific paths; `path.join()` + `__dirname` handle cross-platform resolution. Config uses `~` form (`~/.claude`, `~/scripts`) expanded at load time.
- **Async wizard**: Main execution is async IIFE to support readline prompts.
- **Non-destructive**: Never overwrites existing `aesop.config.json` without user confirmation.
- **Worktree-safe**: Scaffolding works correctly when cwd is a git worktree (absolute paths + resolved git dirs).

## Test commands

**Node.js tests** (npm run test:node):
- `npm run test:node` → `node --test --test-timeout=60000 tests/*.test.mjs`
- Fleet CLI tests: `tests/fleet-cli.test.mjs` — spawns CLI in temp fixture, verifies JSON shape (heartbeats, agents, tracker, orchestrator), graceful degrade, exit 0, no cwd pollution
- CLI config tests: `tests/cli-config.test.mjs` — scaffold flags (--name, --domains, --repos, --repo-urls), fleet_root auto-set to os.homedir(), config validation, repo URL generation
- CLI dispatch tests: `tests/cli-dispatch.test.mjs` — Python namespace dispatch routing, verb help, exit code fidelity (0/1/2), fail-closed propagator (signal-kill / null status / spawn error → 2, cross-checked against a real self-SIGTERM child on POSIX), interpreter resolution, unknown namespace/verb errors, arg passthrough
- Skill install tests: `tests/cli-skills-install.test.mjs` — skills land in the skills home, `--no-skills` opts out, re-scaffold is idempotent, a modified skill survives without `--force` and is replaced with it, dependency manifests ship, real `~/.claude` untouched (all via `AESOP_SKILLS_HOME`)

**First-hour test suite** (inline in test files above):
- Empty state directory graceful degrade (no state files)
- Present heartbeat files parsed correctly
- Invalid/malformed JSON degrades gracefully
- Process timeouts handled (10s max per invocation)
- Python dispatch: verifies script paths exist, interpreter found, exit codes propagate, --help works per namespace

**Shell integration** (npm run test:sh): Pre-push hook tests + watchdog tests (separate domains, see hooks/ and daemons/)

Post-scaffold guidance lives in README/CLAUDE-TEMPLATE.md. The inline documentation for `discoverRepos` and `validatePort` covers repo discovery and the accepted port range (1-65535).

Map of all domains: /CLAUDE.md
