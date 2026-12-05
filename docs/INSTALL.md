# Installation & Setup

**New repo?** Follow the scaffolding guide below.
**Existing repo?** See [PORTING.md](PORTING.md) for adopting Aesop on a foreign codebase (with 10 common pitfalls covered).

---

## Tier 1: Quick Try (2 min, no API keys)

To try the CLI, tests and dashboard, install Git, Node.js (use the version in [`.nvmrc`](../.nvmrc) for the tests) and Python 3.11+ on PATH. The test command invokes `python`. No model API key is required.

```bash
# Clone and install
git clone https://github.com/matt82198/aesop.git
cd aesop
npm install

# See the CLI and all available commands
npx . --help

# Run the preflight readiness check (pure Node.js, no keys needed)
npx . doctor

# Run the Node tests in tests/*.test.mjs
npm test

# Launch the web dashboard (requires Python 3 on PATH)
npx . dash
# Opens http://localhost:8770 — five views: Overview, Work, Activity, Cost
```

The clone downloads the repository, and npm may download dependencies. Once installed, `doctor` checks your environment, `npm test` runs the Node tests and `dash` serves the dashboard locally.

When you are ready to run the actual multi-agent orchestration, continue to Tier 2.

---

## Tier 2: Full Setup (orchestration with LLM agents)

### Prerequisites

To run the orchestration loop (dispatching agents, running waves, shipping code), you need:

- **Claude Code CLI** (v0.1+) — the orchestration harness integration
- **Git** (v2.40+) — version control and worktree support
- **Bash** (v4+) or Git Bash on Windows — shell scripting support
- **Node.js** (v18+) — for dashboard and monitor signals
- **Python** 3.11+ — the [project requirement](../pyproject.toml) for the Python tools. `doctor` checks a lower floor of 3.10.
- **jq** (optional) — for TUI dashboard parsing

### Install Claude Code CLI

Claude Code is required to run `/power` and `/buildsystem` skills.

**Download and install**:
- Visit https://claude.com/claude-code to download and install Claude Code for your operating system

**Verify installation**:
```bash
claude --version
```

Expected output: `Claude Code vX.Y.Z` (v0.1 or higher)

**If not on PATH**: On macOS/Linux, add the install directory to your `$PATH`. On Windows, the installer registers Claude Code in your PATH automatically. If `claude` is not found:
- Reinstall Claude Code and ensure the installer adds it to PATH
- Or add the installation directory to PATH manually (usually `~/.claude/bin` or `C:\Program Files\Claude Code\bin`)

### Check your versions

```bash
claude --version
git --version
bash --version
node --version
python3 --version
```

---

## Quick Start: npx Scaffold (Recommended)

The fastest way to get started is to use the Aesop template scaffolder. It creates a preconfigured aesop harness in a new directory.

### Step 1: Scaffold the harness

```bash
npx @matt82198/aesop my-fleet \
  --name "my-api" \
  --repos "/path/to/repo1,/path/to/repo2"
```

This creates a `my-fleet/` directory with:
- `daemons/` — watchdog, backup, secret-scan
- `skills/` — /power and /buildsystem skill templates
- `monitor/` — signal collectors
- `ui/` — web dashboard
- `aesop.config.json` — your configuration
- `state/` — directory for runtime state
- Pre-installed pre-push hook in `.git/hooks/`

### Step 2: Verify the orchestrator skills

The positional scaffolder installs `/power` and `/buildsystem` under `~/.claude/skills` by default. `--no-skills` skips this step, and `AESOP_SKILLS_HOME` selects a different destination. Check the installed files before opening Claude Code.

```bash
cd my-fleet
skills_dir="${AESOP_SKILLS_HOME:-$HOME/.claude/skills}"
ls "$skills_dir/power/SKILL.md" "$skills_dir/buildsystem/SKILL.md"
```

### Step 3: Verify the installation

Run the watchdog once to test everything:

```bash
bash daemons/run-watchdog.sh --once
```

Expected output:
```
[watchdog] backing up fleet state...
[watchdog] scanning for secrets...
[watchdog] drift check: (files checked) ✓
[watchdog] all clear
```

If you see errors, check the logs in `state/FLEET-BACKUP.log`.

The default doctor run checks only the repo it runs in, so its verdict does not depend on the home directory; `aesop doctor --global` also checks the `~/.claude/skills` install (`power` and `buildsystem`).

The doctor's final section, **CI capability**, is report-only: it tells you which CI mode this machine can run (hosted, self-hosted runner, local receipt gate) and why. See [CI-MODES.md](CI-MODES.md) for choosing a mode with `aesop init --ci-mode` and registering runners with `aesop runner install`.

---

## Zero-Friction Reproduce Path

**For external users or fresh installations**: a single command verifies your Aesop setup end-to-end.

### Single-command verification

```bash
npx @matt82198/aesop reproduce
```

`reproduce` selects its suite by inspecting the package that supplies the CLI.

**Repo mode** runs when that package is the Aesop checkout with Git metadata, tests and test scripts.

- Node syntax check (*.mjs files)
- Shell syntax check (*.sh files)
- Node.js test suites (`npm run test:node`)
- Shell test suites (`npm run test:sh`)
- React component tests (vitest)
- Python tool import/compile smoke tests
- Python unit tests
- Benchmark scorer tests
- Offline benchmark reproduction

**Installed mode** (for scaffolded fleets or npm-installed packages):
- Preflight checks (`aesop doctor`) — verifies Node/Python/git/config/hooks
- Health score check (`aesop health-score`) — verifies daemon and state-store health
- Secret-scan selftest — validates credential detection rules
- Packaging assertions — ensures required directories and files are present

**Output**:
- ASCII table with per-check timing and status (PASS/SKIP/FAIL)
- Summary with pass count and total time
- Exit code 0 when no check reports failure, including runs with skipped steps, and 1 on failure

**Examples**:

```bash
# Repo: run the checkout's CLI from its root
cd ~/my-aesop && node bin/cli.js reproduce

# Installed: quick health verification
npx @matt82198/aesop reproduce
```

### Three-command offline sequence (if reproduce fails)

From a scaffold with `tools/scanner_selftest.py`, run these installed-mode diagnostics individually.

```bash
# Step 1: Preflight check (Node, Python, git, config, directories, hooks)
npx @matt82198/aesop doctor

# Step 2: Health check (daemon heartbeats, state-store readiness)
npx @matt82198/aesop health-score

# Step 3: Secret-scan selftest (verify credential detection)
python tools/scanner_selftest.py
```

The installed-mode `reproduce` command also checks packaging. Repo mode runs the language suites and offline benchmark listed above.

---

## Manual Setup: Git Clone (For Development)

If you're hacking on Aesop itself, clone the repo and set up manually:

### Step 1: Clone and configure

```bash
git clone https://github.com/matt82198/aesop ~/my-aesop
cd ~/my-aesop

# Create your configuration
cp aesop.config.example.json aesop.config.json
```

### Step 2: Edit aesop.config.json

Open `aesop.config.json` and customize for your repos (see [CONFIGURE.md](CONFIGURE.md) for full details):

```json
{
  "aesop_root": "/home/user/my-aesop",
  "brain_root": "/home/user/.claude",
  "repos": [
    {
      "path": "/home/user/my-repo1",
      "name": "my-api"
    },
    {
      "path": "/home/user/my-repo2",
      "name": "my-frontend"
    }
  ],
  "dashboard": {
    "port": 8770
  },
  "dashboardOrigin": "http://localhost:8770"
}
```

### Step 3: Install skills and test

```bash
# Copy skills to Claude Code
cp -r skills/power/ ~/.claude/skills/power/
cp -r skills/buildsystem/ ~/.claude/skills/buildsystem/

# Set environment variable (add to ~/.bashrc or ~/.zprofile)
export AESOP_ROOT=/home/user/my-aesop

# Verify
bash $AESOP_ROOT/daemons/run-watchdog.sh --once
```

---

## What Gets Created

After setup, you'll have:

### Main directories

- **daemons/** — Background watchdog (runs every 150s)
  - `run-watchdog.sh` — main daemon loop
  - `backup-fleet.sh` — backs up work to a safe branch
  - `secret-scan.py` — blocks pushes with detected credentials

- **state/** — Runtime state directory. The positional scaffolder creates it without adding a project ignore rule.
  - `STATE.md` — current phase and NEXT STEPS
  - `BUILDLOG.md` — append-only progress log
  - `.watchdog-heartbeat` — daemon liveness marker

- **skills/** — Claude Code orchestration skills
  - `power/` — /power skill template (prime orchestrator brain)
  - `buildsystem/` — /buildsystem skill template (wave cycle automation)

- **monitor/** — Signal collectors
  - `collect-signals.mjs` — health checks (extensible)

- **ui/** — Web dashboard
  - `serve.py` — Python backend (JSON/SSE APIs)
  - `web/` — React frontend (hash-routed SPA)

- **hooks/** — Git pre-push policies
  - `pre-push-policy.sh` — branch discipline + secret-scan enforcement

- **.git/hooks/pre-push** — Auto-installed pre-push hook (configured during setup)

### Configuration files

- **aesop.config.json** — The positional scaffold writes this file for `--name` and includes it in the initial commit under default Git settings. Keep credentials in environment variables. The scaffold does not copy the source checkout’s `.gitignore`.
  - `aesop_root` — path to this harness directory
  - `brain_root` — path to Claude Code home (`~/.claude`)
  - `repos` — list of monitored repositories
  - `dashboard.port` — web dashboard port (default: 8770)
  - `dashboardOrigin` — CORS origin validation

- **aesop.config.example.json** — Template with defaults (commit this, use as reference)

---

## Environment Variables

Optional environment variables you can set in your shell:

```bash
# Point to the Aesop harness root (used by daemons and tools)
export AESOP_ROOT=/home/user/my-aesop

# Optional: custom location for Aesop state directory (default: ./state)
export AESOP_STATE_ROOT=/home/user/my-aesop/state

# Optional: custom location for Claude Code home (used by /power skill)
export BRAIN_ROOT=/home/user/.claude

# Optional: custom location for reusable scripts directory
export SCRIPTS_ROOT=/home/user/scripts
```

---

## Already Have Aesop? Quick Setup

If you've already scaffolded Aesop and just need to get running:

1. **Verify your config**:
   ```bash
   node -e "console.log(JSON.parse(require('fs').readFileSync('aesop.config.json')))"
   ```

2. **Verify the setup**:
   ```bash
   bash daemons/run-watchdog.sh --once
   ```

3. **Verify the installed skills** using the checks in [Step 2](#step-2-verify-the-orchestrator-skills).

4. **Run your first wave**:
   - Open Claude Code
   - Type `/power` to prime your brain
   - Type `/buildsystem` to start a wave (see [FIRST-WAVE.md](FIRST-WAVE.md))

---

## Using Non-Claude Backends

By default, Aesop uses Claude Code (the orchestration harness) as its backend. You can configure it to use other models via the **AgentDriver abstraction**—enabling Ollama, OpenAI-compatible endpoints, OpenRouter, and more.

For the conceptual picture (the two swappable seats, what's proven vs. bounded about swapping them, and a 60-second copy-paste quickstart), see **[MICROKERNEL.md](archive/MICROKERNEL.md)**. The rest of this section is the config-mechanics reference.

### The unified two-seat config (0.4.0)

One namespaced `seats` block in `aesop.config.json` selects BOTH seats:

- **`seats.worker`** — the coding agents (AgentDriver). Same fields as the
  legacy flat block below; takes precedence over it when both are present.
- **`seats.orchestrator`** — the decision seat (`OrchestratorDriver.decide()`).
  `"harness"` (default) means the live Claude Code session itself makes
  decisions; `"openai-compatible"` routes decisions to an API model.

**Swap a seat's model** — change just its block:

```json
{
  "seats": {
    "worker": {
      "backend": "openai-compatible",
      "base_url": "http://localhost:11434/v1",
      "model": "mistral",
      "is_local": true
    },
    "orchestrator": {
      "backend": "openai-compatible",
      "model": "gpt-4o-mini",
      "api_key_env": "OPENAI_API_KEY"
    }
  }
}
```

That is a local-Ollama worker fleet with a hosted `gpt-4o-mini` decision seat.
To swap the worker to OpenRouter, replace `seats.worker` with
`{"backend": "openai-compatible", "base_url": "https://openrouter.ai/api/v1",
"model": "openai/gpt-4-turbo", "api_key_env": "OPENROUTER_API_KEY"}` — nothing
else changes. API keys are read from the env var named by `api_key_env` at
call time and are never stored in the config; `"is_local": true` endpoints
need no key at all — and for exactly that reason `is_local` is only accepted
with a loopback `base_url` (`localhost`, `127.0.0.1`, `::1`).

`api_key_env` is checked with a **best-effort heuristic**, allowlist-primary:
known LLM-provider key names (`OPENAI_API_KEY`, `ANTHROPIC_API_KEY`,
`OPENROUTER_API_KEY`, `TOGETHER_API_KEY`, `GROQ_API_KEY`, `MISTRAL_API_KEY`,
`DEEPSEEK_API_KEY`, `FIREWORKS_API_KEY`, `OLLAMA_API_KEY`,
`AZURE_OPENAI_API_KEY`, `GOOGLE_API_KEY`) are accepted silently; names that
don't look like key env vars or contain obvious non-LLM secret fragments
(`SECRET`/`TOKEN`/`PASSWORD`/`ACCESS`/...) are rejected; any other
key-shaped name (custom LLM gateways) is **allowed but prints a loud
NOTICE** — the env var's value will be sent as a Bearer token to your
`base_url`, so that NOTICE is the real signal: review it whenever a
non-provider name shows up at load time.

Asymmetry worth knowing: a **worker** `openai-compatible` seat REQUIRES
`base_url`; the **orchestrator** seat may omit it (defaults to the hosted
OpenAI endpoint).

**No `seats` block? Nothing changes.** Existing installs keep today's exact
behavior: Claude Code workers + harness orchestrator, no OpenAI backend
constructed, no key required. A pre-0.4.0 **legacy flat** backend block
(`{"backend": "codex", ...}` at the top level) also changes nothing by
itself: it still parses and validates, but it stays **inert** in the wave
scheduler's default path until you migrate it to `seats.worker` — on older
installs that block was documented but consumed by nothing, so activating it
silently would change behavior under you. (`cardinal_rules.orchestrator_model`
from older scaffolds was write-only and is retired; the orchestrator seat's
model now lives in `seats.orchestrator.model`.)

Consumers: `driver/wave_scheduler.py` builds its worker driver from this
config (an explicit `--driver` overrides the worker seat), and
`tools/shadow_adjudication.py` / `tools/seated_shadow_adjudication.py` build
their live orchestrator backend from `seats.orchestrator` (CLI `--model`
remains an override).

### The legacy flat block (parse-compatible, but migrate it)

Pre-0.4.0 docs described a flat top-level block:

```json
{
  "backend": "openai-compatible",
  "model": "ollama-mistral",
  "base_url": "http://localhost:11434/v1",
  "api_key_env": "OLLAMA_API_KEY",
  "is_local": true
}
```

It still parses and validates (and direct `build_driver()` callers honor
it), but the wave scheduler's default path treats it as **inert** and keeps
the Claude Code worker: to actually activate a configured worker there, put
the same fields under `seats.worker` (`{"seats": {"worker": { ...this
block... }}}`).

Set `"is_local": true` for local/small models (Ollama etc.) — it raises the
verification tier honestly (tier 3 instead of hosted tier 2).

The worker configuration accepts these `backend` values:

- `claude` (default) — Claude Code CLI harness
- `openai-compatible` — OpenAI Chat Completions API, including Ollama and OpenRouter
- `codex` — legacy OpenAI driver
- `anthropic` — Anthropic API driver
- `codex-exec` and `agy-headless` — headless CLI workers

### Example: Local Ollama

To run Aesop against Mistral locally via Ollama:

```bash
# 1. Install Ollama (https://ollama.ai) and start the daemon
ollama serve

# 2. In another terminal, pull a model
ollama pull mistral
```

In your existing fleet's `aesop.config.json`, add or update `seats.worker`. Preserve any other seats and project settings.

```json
{
  "seats": {
    "worker": {
      "backend": "openai-compatible",
      "model": "mistral",
      "base_url": "http://localhost:11434/v1",
      "api_key_env": "OLLAMA_API_KEY",
      "is_local": true
    }
  }
}
```

To dispatch eligible work, run the scheduler from the fleet root with the configuration you edited and your tracker path.

```bash
python driver/wave_scheduler.py --config aesop.config.json --tracker /path/to/tracker.json --execute
```

### Verification tiers: weaker backends get more checking

The AgentDriver framework applies **honest verification tiers** — weaker backends (lower accuracy, no structured output) trigger stronger verification in the orchestrator:

| Backend | Reported tool-use accuracy | Verification Tier | What it means |
|---------|----------|-------------------|---------------|
| Claude Code | ~0.99 | 1 (minimal) | Orchestrator trusts output; spot-check tests |
| Hosted OpenAI-compatible (e.g. OpenRouter) | 0.92 | 2 | Validate all JSON, spot-check and run adversarial review |
| Legacy `codex` | 1.0 on the [32-task fixture](../bench/results/openai-tooluse-gpt4omini-32tasks.json) | 2 | Validate all JSON and spot-check |
| Local small model (`"is_local": true`, e.g. Ollama) | ~0.80 | 3 | Validate all JSON, heavy spot-check, adversarial review |

Higher tiers mean MORE orchestrator verification work: weaker backends raise, never lower, the orchestrator's burden. See [driver/README.md](../driver/README.md) for full verification-policy details.

### Troubleshooting

**Backend won't connect**: Check `OLLAMA_API_KEY` (or your backend's API key env var) is set and the `base_url` is reachable.

**Verification tier too strict**: The tier comes from the driver's `probe_capabilities()` honesty contract — never inflate accuracy to lower it. For hosted-quality models, leave `"is_local"` unset (tier 2); reserve `"is_local": true` (tier 3) for genuinely small local models.

For more details, see [driver/README.md](../driver/README.md).

---

## Pre-push Hook Installation

The `npx` scaffold installs the pre-push hook automatically. If you cloned the repo manually, install it:

```bash
mkdir -p .git/hooks
cp hooks/pre-push-policy.sh .git/hooks/pre-push
chmod +x .git/hooks/pre-push
```

The hook enforces:
- Feature branches only (never direct pushes to `main`/`master`)
- Secret scanning rejects a push if the outgoing commit range contains detected credentials
- Machine-generated paths stay machine-written (`python tools/generated_paths.py --list` shows the registry; regeneration pushes set `AESOP_ALLOW_GENERATED=1`)

To bypass during testing: `git push --no-verify` (not recommended for production).

---

## Register the custom merge drivers (one-time, per clone)

`.gitattributes` routes two kinds of file through custom merge drivers: `*-baseline.json`
ratchets through union-and-sort (`tools/json_list_merge.py`), and registered generated
artifacts — `tools/INDEX.md` — through a regenerating structured merge
(`tools/generated_merge.py`), so two lanes each adding a tool no longer leave a stale,
duplicated index behind every merge-from-main. Git deliberately never reads driver
definitions out of the repository (they execute code), so each clone registers them once;
linked worktrees share the registration:

```bash
python tools/install_merge_drivers.py          # idempotent; --check reports without writing
```

The pre-push hook runs the same registration (fail-open) on every push, so a clone that
pushes is registered whether or not you remembered. Skipping it is safe: an unregistered
clone simply gets an ordinary conflict on those paths, and the committed bytes of every
generated artifact are verified at push by `check_generated_regen()` either way. The JSON
driver is fail-closed — any parse failure, or a shape it cannot merge soundly (the
count-map baselines), exits 1 and git falls back to a normal conflict.

---

## Windows: Register Daemons as Hidden Scheduled Tasks

On Windows, the watchdog and refinement monitor daemons can run silently in the background without flashing a console window. Use the provided PowerShell installer:

```powershell
# Register watchdog daemon (every 5m)
powershell -NoProfile -ExecutionPolicy Bypass -File daemons/install-tasks.ps1

# Register both watchdog and monitor daemons (monitor script is external, customize path as needed)
powershell -NoProfile -ExecutionPolicy Bypass -File daemons/install-tasks.ps1 `
  -MonitorCommand "bash '/c/path/to/your/monitor/run-monitor.sh' --once"

# Customize intervals and task names
powershell -NoProfile -ExecutionPolicy Bypass -File daemons/install-tasks.ps1 `
  -TaskPrefix MyFleet `
  -WatchdogIntervalMinutes 10 `
  -MonitorIntervalMinutes 30 `
  -MonitorCommand "bash '/c/path/to/your/monitor/run-monitor.sh' --once"

# Uninstall tasks
powershell -NoProfile -ExecutionPolicy Bypass -File daemons/install-tasks.ps1 -Uninstall

# Preview without registering (dry-run mode)
powershell -NoProfile -ExecutionPolicy Bypass -File daemons/install-tasks.ps1 -DryRun
```

**How it works**: The installer compiles a small C# launcher (`daemons/bin/run-hidden.exe`, from `daemons/run-hidden.cs`, needs the .NET Framework `csc.exe` that ships with Windows) and creates Scheduled Tasks that run it. The launcher starts bash.exe with no console window. Existing tasks whose action or interval differs from this spec are re-registered.

**Preview without touching Task Scheduler**: `-Plan -ExistingTasksJson <file>` prints the planned actions and decisions as JSON from a JSON array of existing task records, and calls no scheduler cmdlet.

**Parameters**:
- `-TaskPrefix AesopMyFleet` — Task names: `AesopMyFleetWatchdogDaemon`, `AesopMyFleetRefinementMonitor` (default: `Aesop`)
- `-WatchdogIntervalMinutes N` — Watchdog cycle interval in minutes (default: 5)
- `-MonitorIntervalMinutes N` — Monitor cycle interval in minutes (default: 20)
- `-WatchdogCommand "bash '...' ..."` — Custom watchdog command (default: `run-watchdog.sh --once >> state/cron-watchdog.log`)
- `-MonitorCommand "bash '...' ..."` — Custom monitor command; omit to skip registering the monitor task (default: empty)
- `-Uninstall` — Remove all registered tasks
- `-DryRun` — Preview task configuration without registering

**Constraints**:
- Commands (`-WatchdogCommand`, `-MonitorCommand`) must NOT contain double quotes (launcher argument contract)
- UNC paths (e.g., `\\server\share`) are not supported; use local Windows or POSIX paths only
- `-DryRun` mode works even if `bash.exe` is missing (validation downgraded to warnings for preview)
- `AESOP_INSTALL_TASKS_DRY_RUN=1` makes the installer refuse registration and `-Uninstall`; `-Plan` and `-DryRun` still run

---

## Next Steps

1. **Read [PORTING.md](PORTING.md)** — Step-by-step guide for adopting Aesop on a foreign repo (10 common failure modes)
2. **Read [CONFIGURE.md](CONFIGURE.md)** — Customize repos, ports, and brain root
3. **Run [FIRST-WAVE.md](FIRST-WAVE.md)** — Test a full `/power` → `/buildsystem` cycle
4. **Understand [CONCEPTS.md](CONCEPTS.md)** — Learn the dispatch model and state model
5. **Read [MICROKERNEL.md](archive/MICROKERNEL.md)** — Swap the worker or orchestrator seat to a non-Claude model
6. **Explore the dashboard** — `python3 ui/serve.py` then open http://localhost:8770
7. **Pick a CI mode with [CI-MODES.md](CI-MODES.md)** — hosted, self-hosted runner, or the local receipt gate; `aesop doctor` says which this machine can run

For troubleshooting, see the [Aesop README](../README.md#troubleshooting) or [GOVERNANCE.md](GOVERNANCE.md) for operational policies.
