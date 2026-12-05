# REVIEW.md — Aesop Repository Code Review Rules

<!-- Managed by aesop-review. Grounded in Aesop ledger findings and open-findings postmortems. -->

## [R-AESOP-UTF8-SUBPROCESS-AND-IO] Explicit UTF-8 on Subprocess & Text File I/O
- **Scope:** `**/*.py`
- **Severity:** P0
- **Trigger:** `subprocess\.(?:run|Popen|check_output)\([^)]*text\s*=\s*True`
- **Invariant:** Every Python `subprocess` text call and `Path.read_text` / `write_text` / `open` text call specifies `encoding="utf-8"` (with `errors="replace"` on external/git streams) and never bare `text=True`.
- **Risk:** Windows cp1252 default encoding raises `UnicodeDecodeError` on UTF-8 box-drawing, emoji, or commit text in background reader threads and pre-push shards.
- **Safe Path:** Pass `encoding="utf-8", errors="replace"` on all `subprocess` text invocations and `encoding="utf-8"` on all file text I/O.
- **Provenance:** `ledger:R-UTF8-TEXT-IO`

## [R-AESOP-FAIL-CLOSED-AUTHORITATIVE-SOURCES] Fail Closed on Authoritative Stats, API, & Receipt Failures
- **Scope:** `{src,driver,tools,daemons,bench}/**/*.{py,js,mjs}`
- **Severity:** P0
- **Invariant:** Gates, recency/stats collectors, and receipt verifiers never silently substitute stale cached files (such as checked-in `stats.json`), empty defaults, or unverified local state when an authoritative query (`gh api`, git rev-parse, or cryptographic signature check) fails or mismatches.
- **Risk:** Silent fallback to stale or unverified baselines masks broken gates, publishes drifted counts as ground truth, and turns verification failures into false-green passes.
- **Safe Path:** Raise a typed error or exit non-zero with diagnostic stderr when an authoritative source fails; if an offline/cached mode is explicitly requested by flag, stamp `degraded: true` and refuse release/publish promotion.
- **Provenance:** `ledger:f-4efb612f,R-FAIL-CLOSED-VALIDATION`

## [R-AESOP-PORTABILITY-DARWIN-WIN32-LINUX] Cross-Platform Path & Shell Portability
- **Scope:** `{src,driver,tools,daemons,chat,bin}/**/*.{py,js,mjs,sh}`
- **Severity:** P1
- **Trigger:** `(?:[A-Za-z]:[/\\]Users[/\\]|/(?:Users|home)/)[A-Za-z0-9._-]+`
- **Invariant:** Runtime modules, CLI tools, and shell scripts contain zero hardcoded user home paths, guard OS-specific APIs (`ctypes.windll`, `fcntl`, `schtasks`, WSL probes), and avoid GNU-only `sed -i` / `readlink -f` / `stat -c` flags in POSIX `.sh` scripts.
- **Risk:** Unportable paths or shell flags break macOS (`darwin`), Linux CI containers, or Windows hosts where `wsl.exe` points to a minimal BusyBox `docker-desktop` distro without `bash`.
- **Safe Path:** Resolve paths via `Path.home()` / `os.homedir()`, normalize separators with `.as_posix()`, and verify `bash` availability inside specific WSL distros before delegating Linux-shape checks.
- **Provenance:** `ledger:R-PORTABILITY-HOME-PATH,PR-1486`

## [R-AESOP-STATE-ROOT-AND-TEMP-CLEANUP] Isolated Test State & Cleaned Temporary Artifacts
- **Scope:** `{tests,bench,eval}/**/*.{py,js,mjs}`
- **Severity:** P0
- **Invariant:** Tests, benchmarks, and eval harnesses redirect all state, SQLite DBs, receipts, and worktrees into `tmp_path` / `TemporaryDirectory` (`cleanup` guaranteed in `finally`/`addCleanup`) and never write to live repo `state/`, `~/.claude/`, or `~/.aesop/`.
- **Risk:** Leaked test writes corrupt live orchestrator state, pollute `git status`, and leave orphaned temp directories across shards.
- **Safe Path:** Override state-root env vars or constructor paths to `TemporaryDirectory` in every test fixture and clean up child processes before teardown.
- **Provenance:** `ledger:R-UNCLEANED-TEMP-WRITE`

## [R-AESOP-SYMBOL-SURVIVAL-ON-MERGE] Preserve Public Symbols Across Merges & Refactors
- **Scope:** `**/*.{py,js,mjs,ts,sh}`
- **Severity:** P0
- **Invariant:** Three-way merges, rebases, and module splits preserve every public function, class, and CLI entrypoint introduced on either parent unless an explicit `Symbol-Not-Carried: <path>::<symbol> -- <reason>` commit trailer documents its removal.
- **Risk:** Conflict resolutions silently drop sibling-lane features while unit tests on the surviving half still pass.
- **Safe Path:** Verify `git diff` against both merge parents and declare intentional removals with `Symbol-Not-Carried:`.
- **Provenance:** `ledger:R-G13-SYMBOL-SURVIVAL`

## [R-AESOP-NO-FIT-GREEN-OR-VACUOUS-TESTS] No Assertion Weakening, Threshold Padding, or Zero-Assertion Tests
- **Scope:** `{tests,tools}/**/*.{py,js,mjs}`
- **Severity:** P0
- **Invariant:** Every test function executes a behavioral assertion that fails when the production invariant is broken, and PRs never relax gate thresholds, widen skip lists, or delete failing assertions solely to turn CI green.
- **Risk:** Fit-green edits and vacuous tests create permanent blind spots where regressions ship with green receipts.
- **Safe Path:** Fix the underlying code defect rather than weakening the gate, and prove each new test fails before or under a targeted production mutation.
- **Provenance:** `ledger:R-FAKE-GREEN-ZERO-ASSERTION-TEST`

## [R-AESOP-EVENT-STORE-APPEND-LOCK] Locked Atomic Event-Store & Ledger Appends
- **Scope:** `{src,driver,daemons,tools}/**/*.py`
- **Severity:** P0
- **Invariant:** Concurrent writers to JSONL ledgers, WAL files, or receipt spools acquire the designated sidecar lock (`.append.lock`) or atomic write-and-rename protocol, and readers fail closed or surface corrupt/torn records explicitly.
- **Risk:** Unsynchronized concurrent appends interleave bytes across lines, breaking hash chains and losing audit events under multi-lane load.
- **Safe Path:** Use the shared locked-append helper with UTF-8 encoding, newline termination, and explicit `fsync` where durability is required.

## [R-AESOP-DAEMONS-BOUNDED-CALLS-AND-LOOPS] Bounded Timeouts & Scrubbed Git Environments
- **Scope:** `{daemons,driver,tools}/**/*.{py,js,mjs}`
- **Severity:** P1
- **Invariant:** Every external HTTP request, `gh` call, and `git` subprocess sets an explicit timeout, scrubs `GIT_DIR` / `GIT_WORK_TREE` / `GIT_INDEX_FILE` when operating on another worktree, and bounds retry/poll loops with a max-attempt or deadline cap.
- **Risk:** Unbounded subprocesses hang daemon watchdogs, while inherited `GIT_*` env vars from pre-push hooks corrupt index state in sibling worktrees.
- **Safe Path:** Pass `timeout=` on every `subprocess` / `urllib` / `fetch` call and strip `GIT_*` environment variables when passing `cwd` to `git`.
- **Provenance:** `ledger:R-BOUNDED-EXTERNAL-CALLS`

## [R-AESOP-SIBLING-SEAM-AND-WIRING-PARITY] End-to-End Artifact Wiring & Sibling Adapter Parity
- **Scope:** `{src,driver,chat,tools,bin}/**/*.{py,js,mjs}`
- **Severity:** P1
- **Invariant:** Every newly added module, CLI flag, provider route, or schema field has at least one live production caller in the same slice (or an explicit slice-1 TDD contract test) and updates sibling provider/platform seams symmetrically.
- **Risk:** Unwired modules accumulate dead code, while updating only one provider branch (e.g. cloud API but not local Ollama) breaks non-default routes at runtime.
- **Safe Path:** Wire new helpers into their CLI/dispatcher entrypoint and cover all provider/OS branches in focused unit tests.
- **Provenance:** `ledger:R-UNWIRED-ARTIFACT`

## [R-AESOP-WORKFLOW-AND-GATE-POST-MERGE-PROOF] Verify CI Workflows & Repo Gates Against Post-Merge Tree
- **Scope:** `{.github/workflows/**,tools/*gate*.py,tools/claudemd_*.py,tools/emit_receipt.py}`
- **Severity:** P1
- **Invariant:** Changes to repository-wide lint/sync/footprint gates or GitHub Actions workflows are executed against the full post-change repository tree so pre-existing domain directories, leaf docs, and cross-OS runners satisfy the new check immediately after merge.
- **Risk:** A gate tested only on synthetic unit fixtures turns `main` red immediately after merge when run against the real repository tree.
- **Safe Path:** Run the modified gate CLI over the full worktree (`--check` / `--root .`) and pin action refs and cross-platform shell invocations explicitly.
- **Provenance:** `escape:PR-1515`

## [R-AESOP-LOCAL-ENDPOINT-CREDENTIAL-ISOLATION] Never Send Cloud API Keys to Loopback / Local Model Endpoints
- **Scope:** `{driver,bench,chat,tools}/**/*.{py,js,mjs}`
- **Severity:** P0
- **Invariant:** Requests targeting local or custom HTTP model endpoints (such as Ollama on `127.0.0.1` / `localhost`) never attach `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, or reusable vendor credentials, and never route non-Anthropic model IDs to Anthropic endpoints by default.
- **Risk:** Forwarding cloud keys to local/custom servers leaks credentials into local proxy logs and causes local open-weight benchmarks to fail when cloud keys are unset.
- **Safe Path:** Classify endpoint host/provider explicitly before building auth headers and supply an inert placeholder token (`ollama`) for loopback model servers.
