# driver/ — AgentDriver backend-portability seam

**What**: the domain contract letting aesop's wave loop run on non-Claude backends; the loop dispatches only through the `AgentDriver` interface. **Phases 1-3 shipped**.

## Files

- **agent_driver.py** — the `AgentDriver` ABC + capability/request/result dataclasses. The contract. stdlib-only, no provider SDKs.
- **claude_code_driver.py** — reference adapter (Claude Code parity): two ops concrete Python, three serviced by the harness.
- **codex_driver.py** — Phase 2: OpenAI Chat Completions HTTP backend: dispatch_worker (file injection, JSON retry), run_command (own `command_timeout_s` knob, defaults to timeout_s), worker_status, get_tokens_spent. Transport injectable.
- **copilot_driver.py** — GitHub Copilot CLI patch worker (`copilot-cli`). Uses the CodexDriver owned-file pipeline with one `gh copilot` call on stdin in a scratch directory, no shell tools, pre-write output validation and local test verification. See README.md for the single-attempt post-merge command. Tests in `tests/test_copilot_driver.py`.
- **headless_cli_driver.py** — `HeadlessCliDriver` (AgentDriver) for local headless agent CLIs. One isolated process per `dispatch_worker()` in the request workdir. Profiles (`PROFILES`): `codex-exec` (`codex exec`, prompt on stdin, `--approve-for-me` for automatic review in `workspace-write`, `--output-last-message` as the text channel; configured `openai` or `local_eval` via `-c model_provider=...`, open-weight via `--oss --local-provider {ollama,lmstudio}`) and `agy-headless` (`agy -p ... --output-format json --mode accept-edits`; no provider flag, so a `provider` override is rejected). `model` passes as `-m` (codex-exec) or `--model` (agy-headless). `validate_headless_options()` runs at config load. Env is an allow-list (`DEFAULT_ENV_ALLOWLIST` plus `seats.worker.env_passthrough`). Never sets `WorkerResult.verified`. Backend names `codex-exec` and `agy-headless` are wired in `backend_config.py` (`_HEADLESS_WORKER_BACKENDS`) and selectable via `--driver` in `wave_loop.py`.
- **worker_pool.py** — Uniform mem-pointer pool router (`qwen`, `codex-exec`, `codex-app`, `agy-headless`, `agy-interactive`, `claude`/`orchestrator`), `AgyPoolGovernor` (`max_slots=3`, `stagger_ms=60000`, `(pid, birth_token, ttl)` slot/lock leases with fail-closed unreadable handling, serialized acquire/release, and retry queue dedupe), leased inbox appends under the shared state directory lock, and `chat/peer_bus.mjs::dispatchPoolTarget`. Tests: `tests/test_worker_pool.py`, `tests/test_worker_pool_leases.py`, `tests/chat-worker-pool.test.mjs`.
- **proc_util.py** — `run_shell_bounded()`: shared run_command backing (RS-A F1/F7). Timeout truly bounds wall-clock: child in own group/session; on expiry the WHOLE tree is killed (taskkill /T /F Windows, killpg POSIX), exit 124 promptly, partial output preserved. Never subprocess.run(shell=True, timeout=) — Windows kills only cmd.exe then re-blocks on the orphaned grandchild.
- **openai_transport.py** — stdlib urllib transport for the OpenAI endpoint; injectable seam (FakeTransport in tests: no API key or network).
- **openai_compatible_driver.py** — OpenAI-compatible backend (Ollama, OpenRouter, etc.); construct-time validate_base_url; key waiver only via loopback-validated is_local. Ollama `/v1` window checks: `openai_compatible_driver.py::guard_ollama_v1`.
- **turn_backend.py / turn.py** — TUI driver P1: `python -m driver.turn [--json] [--model p/m] [--system s] [--timeout s] "prompt"`, one turn over openai_compatible_driver (proxy env ignored), exit codes = aesop ask (0/2/3/4/5/6). Claude ids/hosts refused (6) before any socket. run_turn mirrors start/chunk/end to the activity feed (activity_feed.py). P2 (turn_stream.py, turn_frames.py): `--stream`, `--frames` (AESOP-PIPE/1), `--serve` (one child, many turns, cancel), `--base-url`; `http.client` streaming, harness failure classes, `CancelToken`.
  P3 (turn_context.py): Ollama `/api/chat`, bucketed sticky `num_ctx`; input that fits no bucket at 2 chars/token is REFUSED before any request (`error: ollama: window: input ~N tokens ...`, exit 4, f-c850a8af; never a cut view). P3 backstop (f-c850a8af, turn_stream.py `_refuse_full_window`, turn_context.py `reported_window_refusal`): when the native Ollama done frame reports `prompt_eval_count` >= the sent num_ctx, the streamed reply is refused after printing (`error: ollama: window: server reported a full window ...`, exit 4, never sent to a fallback); a reply below the window or with no reported count is unchanged. P4 (turn_gate.py): the boundary gate (port of assertProviderAllowed), run before stdin and per request; zero sockets counted. P5 (turn_engine.py): the routed engine behind `--serve`. P6: `aesop ask` runs through it. Full contract: driver/TURN.md. Tests: test_turn_{backend,cli,stream,serve,context,gate,engine}, test_activity_feed.
- **Turn engine (spec H-R26)** — the driver is the one turn engine: lanes, the chat TUI, `aesop ask` and codex/gemini/agy turns all run through `python -m driver.turn`; `chat/` is a thin spawn adapter reading AESOP-PIPE/1 frames (`stdio/frames.mjs`) from one driver child per session, and where the Node harness and the driver disagree the driver wins. Non-Anthropic only: Claude ids and hosts are refused (exit 6) before any socket, `backend: claude` and the Codex CLI are barred from TUI turns ("codex" = the OpenAI HTTP backend), `/model orchestrator/seat` is the only Claude path. The Node harness stays the default until a golden-transcript parity test passes; `AESOP_CHAT_BACKEND=driver` selects the driver before that.
- **verification_policy.py** — Maps verification tier -> orchestrator tuning (validate_all_json, spot_check_frac, repair_cap, require_adversarial_review).
- **wave_loop.py** — the wave ENGINE: preflight ownership guard, parallel build,
  bounded repair (identical-failure repeats: 1st -> fresh-context redispatch via repeat_failure.py, 2nd -> item error identical-failure-repeat; repair_cap unchanged), per-repo batched git ship, recovery journal. Halt kill-switch checks
  at all phase boundaries (PHASE 3/5/5.75/6/7) mirror cost-ceiling pattern, abort cleanly
  when _check_halt() detects sentinel. Supports optional orchestrator_backend for
  live-seat swap (see driver/orchestrator-swap/). RS3-W + RS5 claim lifecycle: fail-CLOSED
  gate, fingerprint-bound journal, deterministic claim state. Delivery states (`DELIVERY_STATES`)
  persist per item through adversarial review. Configured push patterns match fully qualified refs. Short targets require a branch-safe resolution across every push URL.
  `_resolve_push_destination` / `_verify_push_urls` fail closed on config, pushurl/endpoint identity, refspec/`push.default`, and remote-SHA/ancestry verification before PUSHED (ref-clean reconciliation of already-remote COMMITTED items via ls-remote/merge-base/bounded object fetch; auto-push recovery of unpushed COMMITTED items is deferred to Slice 2). Pre-test and owned-files diff run through proc_util.run_shell_bounded (never shell=True timeout=); item file claims use the multi_dispatch keyspace (LeaseStore when multibox.enabled, instances stream when off); the advisory check is fail-closed (unreadable claims store raises ClaimStateUnknown, item skipped). Journal write failures (`_write_journal_entry`) are never silent: they print a `journal write failed` stderr line and return False (tracker e107455fa22b); tested in TestJournalWriteFailureSurfaced. Tests: test_wave_loop_rs3, test_wave_loop_halt_enforcement, test_wave_loop_pretest_bounded, test_claim_keyspace_contract.
- **wave_bridge.py** — Phase 3: bridges AgentDriver backends to wave manifest items
  (build_manifest_item / dispatch_item; green ONLY from test exit code, see below). Pre-test schema/parse gates live in model_output_gate.py (MAX_REGENS=2, then `malformed-output`).
- **brief_lint.py** — Brief lint, called in `_dispatch_and_journal` after build_manifest_item and before the first model call. ast-reads the item's acceptance test (explicit `acceptanceTestFile` key, else a `.py` token in testCmd), collects asserted string literals and names imported from the module under test, and checks the prompt contains them. Default appends a "Required names and strings" section and logs `brief-lint-added` to state_dir/brief_lint.log. Strict (item `briefLintStrict: true` or env `AESOP_BRIEF_LINT_STRICT=1`) raises BriefLintRefusal, so the item is marked failed and never dispatched. Tests: test_brief_lint_asserted_names.
- **anthropic_driver.py** — Anthropic Messages API driver for bench seam (direct HTTP, no SDK).
  Tracks split `input_tokens`/`output_tokens` and appends per-response records (`input_tokens`, `output_tokens`, `stop_reason`, `returned_model_id`) for every dict transport response (including refusals), exposed via `get_input_tokens_spent()`, `get_output_tokens_spent()`, and `get_response_records()`. `AnthropicDriver.__init__` defaults `api_key_env` to `ANTHROPIC_API_KEY` only for `None`, rejects an empty name, and forwards the selected name and `timeout_s` to `make_anthropic_transport()`.
- **anthropic_transport.py** — stdlib urllib transport for the Anthropic endpoint. `make_anthropic_transport()` reads only the configured `api_key_env` environment variable (no fallback to other env vars) and raises `RuntimeError` when unset.
- **backend_config.py** — Seat config builder: reads `aesop.config.json` seats block, constructs driver instances. Also the chat provider seam (H-R26, H-R27): `validate_provider_entry(entry)` returns `(ok, reason)` for a chat `providers.<id>` entry using the same URL, loopback and key-env guards, and `load_provider_seat(entry)` accepts a valid entry unchanged as a seat; checked against `tests/fixtures/provider-config-cases.json` by `tests/test_provider_config_conformance.py`.
- **context_evidence.py** — Seals raw evidence bytes into `AESOP_CAS_ROOT` via `seal()`/`recover()` and selects bounded diagnostic excerpts via `excerpt()` and `select_index()` (counts-only `chat/context_excerpt.mjs` bridge for context excerpts and transcript error selection; offline `source` fallback).
- **context_pack.py** — Context-pack assembly for orchestrator decisions (allowlist-only reads).
  Attach log bytes through `add_evidence_to_pack()` or the builder's `evidence` argument. The pack stores the original in `AESOP_CAS_ROOT` (default `~/.aesop/state/cas`) and records its SHA-256. Pass raw bytes for exact file recovery. A string preserves its UTF-8 representation.
  Context packs rank byte ranges by diagnostic counts locally. Older selector settings and the legacy fallback flag are accepted and use the same deterministic ranking.
  Run `python -m driver.context_evidence pack --cap 1536` with a log on binary stdin. Run `python -m driver.context_evidence recover DIGEST --output restored.log` against the same store. Recovery verifies the digest before creating the output. Keep the referenced blob for as long as the pack is needed.
  A BUILDLOG tail retains the full authorized log. A filtered tracker entry retains only its open-item projection. `_build_decision_prompt` sanitizes manifest `name`/`source` labels via `_sanitize_label_name` alongside redacting CAS `original.path`.
  `wave_evidence.py` archives a manifest before preparing its Build and Repair fields. Inputs over 3,072 bytes receive a 1,536-byte view including the recovery command. Wave diagnostics and diff hunks are ranked deterministically. Repeated inputs within the manifest share a selection. The local content store must remain accessible to workers that request full evidence.
  Transcript digests reuse `select_index()` with error categories, counts and physical line numbers. Recover the JSONL from the digest's `source.sha256` with the same recovery command.
- **wave_scheduler.py** — Wave-manifest scheduler: builds worker driver from config, dispatches wave items. Reconciles every selected item into `Report.item_outcomes` (manifest build, verify, block gate, git ship, tracker write) and classifies `Report.outcome` as `SUCCESS|PARTIAL|FAILED|BLOCKED|NO_WORK` (`success=True` only on `SUCCESS` or empty-backlog `NO_WORK`; git-failed items stay `todo`). Repository shipping errors fail the report while confirmed items still update the tracker, and deferred commits never supply the reported SHA.
  Exact-gate exceptions and failing exits override worker success. Ambiguous slugs cannot verify individual items. Tracker status marks are journaled via `WriteAPI.tracker_update_item` (F-01); never write tracker.json directly, and `tools/stateapi_lint.py` fails closed on raw writes. Tests: `tests/test_wave_scheduler.py`, `tests/test_google_worker_seat.py::WaveLoopCliSeatTests`.
- **fleet_probe.py / cross_llm_bus.py** — Read-only 6-surface fleet presence probe (`--once` JSON, `--serve` `AESOP-PIPE/1`, Node client `chat/fleet_client.mjs`) and incremental `CrossLlmBus` sidecar (`tui-cursors.json` only, legacy and TEXT-JSON inbox rows, dual-post dedupe, 3-tier correlation, token redaction). Fail-closed invariants: loopback is decided on the resolved addresses (never the hostname spelling), the name is resolved once and the `/api/ps` connection goes to that validated literal address with the original Host header (a re-resolution cannot reach another host; plain http only), proxy env vars are ignored, redirects from ollama are refused, and the bus cursor advances only past complete lines. When a bus file grows past the 64 KiB between-polls window, the skipped middle is counted in `CrossLlmBus.skipped_bytes` and logged, never dropped silently. Tests: `tests/test_fleet_probe.py`, `tests/test_cross_llm_bus.py`, `tests/chat-fleet-client.test.mjs`.
- **decisions/** — Decision type schema registry (sibling lane owns schemas; absent = optional).
  Test corpora (corpus-*.jsonl) use profile-agnostic paths in evidence/examples (~/aesop, testuser, not hardcoded machine-specific paths) to support multi-profile shared checkouts.
- **../tests/** — test_agent_driver (contract), test_codex_driver_e2e (offline + gated
  live), test_wave_bridge, test_orchestrator_driver, test_adjudication_gate,
  test_hs2_swap_proof, test_hs2_block_gate, test_wave_loop_rs3 (round-2 robustness:
  N1/N3/N4/N5/N6/N7/N10 — all offline). Details: tests/CLAUDE.md.

## The five operations (what the wave loop needs from ANY backend)

1. `probe_capabilities() -> DriverCapabilities` — honest self-report (parallel? fs? shell? structured? worktree? cost? accuracy? → verification tier). Read once; everything keys off it.
2. `dispatch_worker(request) -> WorkerResult` — spawn ONE isolated worker (prompt + owned_files + workdir); may read/write/run + return a **structured** result (extent per probe).
3. `worker_status(worker_id) -> WorkerStatus` — liveness / stall detection for the watchdog.
4. `run_command(command, cwd, shell) -> CommandResult` — ORCHESTRATOR-side exec (tests, git, verify). Distinct from a worker shell.
5. `resolve_model(role) -> str` — map `worker`/`setup`/`verify` to a concrete backend model id. Optional (non-abstract): `get_tokens_spent()`.

## Invariants

- The wave loop calls **only** `AgentDriver` methods — never `agent()`, `parallel()`,
  Read/Write/Bash tools, or `budget.spent()` directly. That is the seam.
- The orchestrator calls **only** `OrchestratorDriver.decide()`. Context packs are allowlist-only
  (STATE.md, BUILDLOG.md, tracker.json, MEMORY.md, explicit brief); arbitrary reads raise
  `ContextPackViolation` — **cardinal rule 4 in code**.
- `probe_capabilities()` must be **honest**. Defaults conservative (no native abilities, accuracy 0.0, tier 4) — optimism is opt-in, never default.
- **Weaker workers → higher verification tier.** Lower `tool_use_accuracy` raises `recommended_verification_tier`: cheaper backends RAISE the orchestrator's burden.
- Unknown roles in `resolve_model()` fall back to the worker model — a mis-typed role can never silently escalate cost.
- **Fail-safe verdicts**: `OrchestratorDriver.decide()` returns DECISION_FAILED after retries exhausted; never fabricates a passing verdict (never-green principle).
- **AdjudicationGate safety invariant** (increment 3): the final verdict is EITHER a confident
  challenger verdict OR the incumbent's; undetermined/DECISION_FAILED/low-confidence is NEVER final.
- stdlib-only, ASCII-only, Windows + Linux safe. Concrete adapters own any provider SDK, not this layer.

## Phase 2 (Codex) + Phase 3 (Bridge) Implementation Details

Capability matrix (as encoded): claude-code = parallel, worker fs/shell, worktree isolation,
native cost, accuracy ~0.99, tier 1; codex = none natively (orchestrator injects/runs; temp-dir;
usage-metadata cost), accuracy ~0.92, tier 2. NOTE: ClaudeCodeDriver.get_tokens_spent() is None BY CONTRACT (cost_ceiling ledger fallback).

Codex driver (Tier 2): injects file contents into prompt, calls OpenAI Chat Completions via injectable transport, validates JSON with bounded retry, enforces ownership. CRITICAL: Green = exit 0 only. Verification policy: tier 2 -> {validate_all_json:True, spot_check_frac:0.50, repair_cap:2, require_adversarial_review:True}. **P1 Security**: The default worker model is gpt-4o-mini. Codex and hosted OpenAI-compatible workers check role mappings and the configured dispatch model for verified json_schema support. They also check the selected model before dispatch. Worker configs can opt in with `"allow_unverified_models": true`. Omit the field to enforce the guard. Any other explicit value is a configuration error. The `is_local` loopback exemption still applies.

**build_manifest_item(driver, item)**: enriches a backlog item with model, verificationTier,
and the four verification_policy knobs — resolved ONCE as literal manifest fields (no
recompute drift); Claude tier-1 path stays byte-identical (also derives a baseline `acceptanceCriteria` from `testCmd` when none authored; authored wins; none = no-op). **dispatch_item(driver, item)**:
routes by worker_filesystem_access. HONESTY: ok=True ONLY on test exit 0, never from the
model's done:true; no testCmd -> ok/verified=False (reason='no_test_command'); exception ->
fail-safe False. Ownership enforced at driver level. Offline tests prove Codex+FakeTransport
takes a RED stub to green via real test exit 0.

## Status

Phases 1-3 shipped. All file I/O uses explicit `encoding="utf-8"`. For orchestrator-backend selection and seat-swap features (HS-1/HS-2), read driver/orchestrator-swap/CLAUDE.md.

## wave_loop.py Refactoring (Complexity Reduction)
**Date**: 2026-07-31

**What**: Decomposed `_run_wave_inner` function (1206 lines, cyclomatic complexity 141, grade F) into 19 specialized phase functions, each with cyclomatic complexity <= 20 (grade C or better). Main function now CC 13, a 91% reduction in complexity. <!-- metrics-verified: radon -m cc driver/wave_loop.py -s -->
**Why**: Reduced complexity improves maintainability, testability, and code comprehension. Large monolithic functions are difficult to reason about and modify safely. Extraction follows the documented 5-phase architecture: preflight validation, parallel build, bounded repair, orchestrator final-catch, and per-repo git ship.
**How**: Extracted functions organized by phase:
- **Preflight**: `_preflight_check_duplicate_slugs`, `_preflight_resolve_repos`, `_preflight_check_ownership`, `_resolve_verification_policy`, `_check_cost_ceiling`
- **Build**: `_build_items_parallel`, `_dispatch_single_item` (former nested closure now explicit parameters)
- **Repair**: `_repair_one_round`, `_verify_exact_gate`, `_dispatch_adversarial_review_phase`, `_repair_refuted_item`
- **Orchestrator**: `_run_orchestrator_final_catch_phase`
- **Ship**: `_ship_check_repo_toplevel`, `_collect_verified_items_for_ship`, `_ship_one_repo`, `_ship_add_files`, `_ship_commit_and_push`, `_ship_verified_items_per_repo`

**Safeguards**: All 19 control-flow abort escapes preserved exactly (same signal semantics to caller). Thread-safety preserved: `resume_stats_lock` guard timing unchanged. Journal writes: same format, same ordering, same claim-fence timing. Cost-ceiling checks: same abort points (preflight, repair, decisions). Git operations: same per-repo boundaries and error handling. Tests: all 32 wave_loop tests (test_wave_loop_rs3.py) pass with zero regressions.

**Encoding**: Fixed 2 encoding violations (subprocess.run without encoding parameter) at lines 504 and 564; now 0 violations.

**Metrics**: `_run_wave_inner` CC 141 → 13 (grade F → C). Total extracted functions: 19. Max extracted CC: 17 (still grade C). Test pass rate: 32/32 (100%). <!-- metrics-verified: npm run test:py -- tests/test_wave_loop_rs3.py -v -->

## wave_scheduler.py Refactoring (Complexity Reduction)
**Date**: 2026-07-31

**What**: Decomposed `run_wave_scheduler` function (377 lines, cyclomatic complexity 82, grade F) into 10 specialized phase functions, each with cyclomatic complexity <= 20 (grade C or better). Main function now CC 15, an 82% reduction in complexity. <!-- metrics-verified: radon cc driver/wave_scheduler.py -s -->
**Why**: Reduced complexity improves maintainability, testability, and code comprehension. The monolithic orchestrator mixed manifest loading, driver construction, dispatch, and outcome collection in a single 377-line function. Extraction follows the wave_loop pattern: identify phases, extract with explicit parameters (not closures), preserve all early-return paths exactly.
**How**: Extracted functions organized by phase:
- **Intake**: `_phase_intake_and_validate(tracker_path, max_items)` — tracker load + validation + disjoint selection (B/8)
- **Manifest**: `_phase_build_manifest(selected_items, selected_ids, driver)` — manifest construction (A/4)
- **Wave Execution**: `_phase_run_wave_and_process(...)` — wave execution + result processing + tracker update + report (C/16)
- **Result Processing**: `_phase_process_wave_result(wave_result, driver)`, `_build_items_shipped`, `_build_blocked_lane`, `_build_blocked_lane_entry`, `_build_orchestrator_gate`, `_derive_gate_status` — result extraction helpers (all A-B grades)
- **Tracker Update**: `_phase_update_tracker_and_derive_success(...)` — tracker update + conflict detection + success metrics (C/17)

**Safeguards**: All 12 control-flow abort escapes preserved exactly:
1. gates unavailable → return gate_unavailable report
2. halt check error → return halt report with error
3. is_halted (first check) → return halt report with reason
4. no valid items → return intake report with success=True
5. no selected items → return intake report with success=True
6. manifest build error → return manifest report with error
7. dry_run flag → return manifest report with success=True
8. ceiling check error → return ceiling report with error
9. ceiling_exceeded → return ceiling report with reason
10. final halt check error → return halt report with error
11. is_halted (final check) → return halt report with reason
12. wave dispatch exception → return error report with tracker state in envelope

Thread-safety: no locks in wave_scheduler, preserved as-is. Exception envelope carries `tracker_update_attempted` and `tracker_update_error` from nested phases, enabling recovery detection across report assembly crashes. Cost-ceiling check timing preserved (Phase 6, before final dispatch gates). Git operations: none in wave_scheduler, only via wave_loop. Tests: all 35 wave_scheduler tests pass with zero regressions.

**Encoding**: All file I/O uses explicit `encoding="utf-8"`. No encoding violations. <!-- metrics-verified: python tools/encoding_lint.py --check --paths driver/wave_scheduler.py -->

**Subprocess decoding (G10)**: every `subprocess.*` call in this domain that decodes output — `wave_loop.py`'s git/gh shell-outs — passes BOTH `encoding="utf-8"` AND `errors="replace"`. The encoding alone is only half the rule: strict UTF-8 decoding of one undecodable byte (0x97, the cp1252 em-dash, is the common one in branch names and PR titles) raises inside subprocess's reader THREAD, never reaches the caller, and silently leaves `stdout` as `None` so the next `.strip()` dies with a meaningless `AttributeError`. That crashed the merge queue on 24+ consecutive scheduled passes. `errors="ignore"` is forbidden — a corrupted byte must stay visible as U+FFFD, not vanish from a ref name the loop is about to act on. Enforced by `tools/encoding_lint.py`, which fail-closes repo-wide in the pre-push hook.

**Pyflakes cleanup (2026-10-06, Guardrail G15)**: removed unused `agent_driver.ROLE_SETUP`/`ROLE_VERIFY`/`ROLE_WORKER` imports from `openai_compatible_driver.py` and a dead `high_signal_lines` list comprehension from `context_pack.py`'s B3 truncation path (never referenced after computation); zero behavior change, see `tools/pyflakes_gate.py`.
**Owned-files diff has no shell (2026-10-16, bb56e30584d0)**: `wave_loop._get_owned_files_diff` runs `git diff` as an argv list with `shell=False` through a bounded Popen helper, and ownsFiles entries are validated first (quotes, `& | ; < > ^ % ! ` $`, control characters, NUL, and absolute paths raise `ValueError`). Preflight rejects a malformed entry with `abort_reason=invalid_owns_file` before any dispatch. The cost-ceiling gate test (1fc39dd04325) stubs `wave_loop.cost_ceiling` and asserts the gate consults `check()` and dispatches 0 lanes. Tests: `tests/test_wave_loop_cli.py` (13 tests).

**Metrics**: `run_wave_scheduler` CC 82 → 15 (grade F → C). Total extracted functions: 10. Max extracted CC: 17 (still grade C). Test pass rate: 35/35 (100%). <!-- metrics-verified: python -m radon cc driver/wave_scheduler.py -s -->
- **wave_checks.py (2026-12-13, #1585 S1)**: deterministic wave shard, owner-attribution, Git commit-fact (`git_output` scrubs inherited `GIT_*` repo-discovery env vars), and batch self-check grader (`aesop wave check {shard,git,owners,self}`); singular `integrationCmd` falls back to `manifest.get("items", [])` when `owners` is omitted. Tests: `tests/test_wave_checks.py`.
