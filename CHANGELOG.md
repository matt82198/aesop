# Changelog

All notable changes to Aesop are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

**Version scheme**: Stable releases are `0.x.y`; `0.x.0-beta.N` / `-rc.N` are pre-releases; `0.1.0-wave.N` were internal wave-milestone previews.

## [Unreleased]

(None yet.)

## [0.13.0] - 2026-12-24

Covers 151 merged pull requests across 161 commits since v0.12.1 (`v0.12.1..0220c12d`).

### Where this goes from here

Aesop has been a great research project, but so many decisions made are biased towards MY design principles. I am pulling the individual valuable pieces out and converting them to Claude Code plug-and-play plugins to create your own opinionated harness at [bndry.dev](https://bndry.dev).

### Added

- `aesop chat` adds an orchestrator backend (`AESOP_CHAT_BACKEND=orchestrator`, `tools/chat_bridge.py`), Claude x Agy TUI chrome with `@worker` picker and `^O` pointer chips, roster-backed `/peers`, `/use`, and `aesop peers` routing, `/status` board view, and `/status prs` per-PR ACR verdict and merge-state view (#1430, #1496, #1529, #1577, #1590).
- `chat/cas_store.mjs` adds a Node pointer-envelope CAS store with UTF-8 BOM handling and Windows path hardening, alongside `chat/job_control.mjs` and `chat/launch_kinds.mjs` for TUI-launched roster workers (#1516, #1517, #1633).
- `aesop report change-summary` and `aesop report proof-receipt` preserve recoverable source packets and support local Qwen selection with an optional `--haiku-fallback` (#1564).
- `driver/headless_cli_driver.py` runs `codex exec` and `agy -p` worker seats in worktrees, `aesop doctor` checks the CLI configured by `seats.worker.backend`, `driver/worker_pool.py` routes tasks across Qwen, Codex, Agy, and Claude with `AgyPoolGovernor` staggering, and `driver/fleet_probe.py` plus `driver/cross_llm_bus.py` discover workers and follow peer events (#1479, #1480, #1531, #1532).
- `driver/copilot_driver.py` adds a GitHub Copilot CLI worker for post-merge fixes (#1679). The Copilot driver is new and may be a bit flaky.
- `driver/context_evidence.py` seals and recovers lossless CAS excerpts across `context_pack`, `OrchestratorDriver` prompts, `aesop wave evidence` build and repair prompts, and `tools/transcript_digest.py --select-error` (#1571, #1631, #1634, #1637, #1645).
- `aesop wave check` (`driver/wave_checks.py`) runs deterministic post-build, integration, and file-ownership checks (#1632).
- `tools/verify_handback.py` checks worker signed receipts, clean worktrees, changed paths, and test results; `tools/retry_ledger.py` tracks retries in SQLite WAL and blocks tasks at the retry cap; and `tools/auto_merge.py --arm` arms head-pinned GitHub squash auto-merge (#1485, #1487, #1514).
- `tools/pr_sweep.py --repos-manifest` adds a fail-closed multi-repo preflight barrier, archive guard, and live arm recheck, and `/api/wave/prs` consumes `pr-board.json` with repo-scoped wave failure state (#1611, #1616, #1622).
- `templates/transfer-v1/inbox_wire.py` adds lossless single-line `TEXT-JSON` inbox framing, and `tools/ingest_task_events.py` adds consumer locking, file-id cursor reset, and timerless liveness (#1629, #1635).
- `tools/chain/` provides bounded JSON read digests of PR boards, feeds, worktrees, and failed checks (#1483).
- `daemons/install-tasks.sh` installs Linux systemd user timers or prints crontab entries for scheduled tasks, and `.devcontainer/` provides an Ubuntu 24.04 dev container with recorded Linux baseline results (#1538, #1550).
- Held-out seam benchmark fixtures `ht01`–`ht12` with oracle controls, seam-runner arms, rule cache, split token pricing, attempt deadlines, consecutive infrastructure-error and missing-usage stops, strict environment-key selection, and orchestrator context-paging replay (#1493, #1594, #1595, #1596, #1613, #1615, #1617, #1618, #1619, #1620, #1621).
- `docs/DETERMINISTIC-HARNESS.md` documents the three-layer deterministic harness architecture, and `REVIEW.md` codifies review rules grounded in ledger postmortems (#1505, #1559).

### Security

- `auth/approval.mjs` and `chat/approval/` verify one passkey-signed operator approval across peer terminals bound to scope, executor, and exact revision, and `aesop chat` adds a cross-session `agy` PreToolUse approval queue, hook, and audit log (#1520, #1575).
- Receipt schema v3 records the producing actor and rejects lane-less hand-backs (#1599); `tools/actor_proof.py` verifies detached Ed25519 actor proofs offline (#1598); `tools/ci_receipt_statement.py`, `.github/workflows/attest-receipt.yml`, and `tools/verify_ci_attestation.py` issue and verify CI receipt attestations offline against a pinned policy (#1597, #1600, #1610); and `tools/record_acr_verdict.py` records and verifies head-bound whole-PR review verdicts (#1569, #1639).
- `tools/pr_sweep.py` arms auto-merge only on reviewed heads and disarms unreviewed armed PRs (#1542); `driver/fleet_probe.py` pins validated loopback addresses and rejects redirects (#1541, #1543); `daemons/backup-fleet.sh` removes force-push paths and redacts push diagnostics (#1625); `.github/workflows/stats-refresh.yml` reads `AESOP_HUMAN_EMAILS` from secrets first (#1558); and `cryptography` is bumped from `50.0.2` to `51.0.1` (#1608).

### Changed

- `LANE-CONTRACT.md` is generated from `contract/floor.md` plus per-step files via `tools/build_lane_contract.py`, with updated lane-contract and foreign-agent rules for isolated scratchpad probes, staged vs. range secret scans, `--no-track` worktrees, literal gate-passing shapes, and pointer handoffs (#1423, #1488, #1489, #1498, #1513, #1539).
- `chat/render.mjs` memoizes wrapped lines per completed message and renders only the visible viewport (#1458).
- PowerShell helper flows (`check-ps1-syntax`, shard `TMPDIR`, EOD sweep) move to bash while keeping the Windows `pwsh` AST syntax gate in CI (#1463).
- CI runs static gates ahead of the Node and shell suites, splits dedicated Windows Node jobs, balances Python shard timing maps, dumps stacks on hung shards (`--hang-dump-seconds`), and updates CI catalog baselines and receipt incident docs (#1411, #1468, #1469, #1490, #1501, #1524, #1589).
- The in-process timeout lint baseline was re-measured at 20 hits, unchanged (#1678).
- Overlapping essays move to `docs/archive/`, `examples/first-wave-baseline/README.md` splits into a pointer root and `readme.d/` leaves, `docs/DETERMINISTIC-HARNESS.md` and top-level docs are aligned with shipped paths, the unused `daemons/*.vbs` entry is removed from `package.json`, and `stats.json` snapshots are refreshed (#1475, #1507, #1515, #1527, #1537, #1561, #1576, #1586).
- Dependabot groups use unique names without doubled `(deps)` scopes, alongside routine Python, Node, `ui/web`, and GitHub Actions dependency updates (#1378, #1401, #1502, #1503, #1504, #1581, #1582, #1602, #1604, #1605, #1606, #1607).

### Fixed

- Packaging ships all runtime `tools/event_store/` modules and guard script in `package.json` with a tarball smoke test (#1626); hook installation resolves `git rev-parse --git-path hooks` across linked worktrees and custom `core.hooksPath` (#1494); and scaffolding skips `.venv`/`.ruff_cache` while isolating artifact-walk and Windows symlink tests (#1499, #1640).
- `driver/wave_loop.py` separates `COMMITTED` and `PUSHED` states and verifies remote SHAs via `git ls-remote` (#1623); `driver/wave_scheduler.py` reconciles terminal item outcomes and per-repo ship proof (#1628); and `driver/worker_pool.py` uses crash-only `(pid, birth_token, ttl)` leases (#1612).
- Headless Codex restores automatic review (#1484); hosted OpenAI-compatible seats check configured models for `json_schema` support (#1419); Ollama routes warn on dense inputs, refuse over-window prompts and window-filling replies, and account for the fixed `/v1` window (#1506, #1510, #1511, #1512); and Windows TUI job registration aligns timestamps with `GetProcessTimes` while deflaking launch-kind and render timing tests (#1546, #1551, #1587).
- `tools/event_store/store.py` takes `.append.lock` in `Store.__init__`, retries transient Windows `PermissionError`s, and enforces single-line JSON framing with head-verified tail recovery (#1508, #1519, #1627); `state_store` validates tracker ingest upfront and appends transactionally (#1641); Python inbox writers serialize under `.append.lock` and match fleet `heartbeat.py` and `inbox_drain.py` decisions (#1614, #1647); and `tools/boot_state.py` honors `AESOP_LIVE_STATE` (#1553).
- `tools/event_store/store.py` retries the recovery marker read under `.append.lock` when a transient Windows sharing violation raises `PermissionError` (contributed by Beehtrix, #1673).
- Receipt emission serializes local matrices with a box-wide lock, derives per-part budgets from shard timings (760 s default floor), gives the WSL `linux-shape` leg its own detached tree, isolates shard stdin and fails closed on silent shard exits, drops spooling for refused red pushes, raises the `instance_manager` CLI test timeout, and reuses the Windows multi-range test fixture (#1473, #1476, #1500, #1525, #1526, #1535, #1540, #1544, #1588).
- Pre-push `linux_shape_check` evaluates every pushed ref range, defaults to merge-base diffs, and ignores Docker Desktop WSL utility VMs (#1486, #1522, #1549); `ci_gate_runability` resolves remote `origin/<base>` refs with full CI history (#1497, #1509, #1521, #1523); `claudemd_sync_gate` accepts a clean checkout at the remote tip while failing closed on local self-diffs (#1495); `claudemd_lint --headroom` reports conflicted `CLAUDE.md` previews (#1491); and `agent_prompt_hygiene` scopes `.env` matches to file tokens (#1481).
- `daemons/backup-fleet.sh` runs `discover_repos` under `timeout`, fails closed on autodiscovery failure or timeout, and closes git credential prompts (#1492, #1566, #1573); `tools/auto_merge.py --loop` waits on pending checks (#1509); `tools/pr_sweep.py` resolves linked-worktree and `~/.aesop-review/ledger.jsonl` review ledgers and holds per-PR `no checks reported` states (#1565, #1570, #1609); and `daemons/run-watchdog.sh` tracks PR-sweep cooldowns separately (#1630).
- `tools/self_stats.py` fails closed on non-authoritative refreshes (`--require-authoritative`) and `.github/workflows/stats-refresh.yml` opens refresh PRs with `STATS_REFRESH_PR_TOKEN` (#1555, #1556, #1562); `ui/handler.py` drains request bodies on early HTTP refusals (#1552); `ui/wave_prs.py` requires positive readiness evidence (#1624); and `tools/otel_sink.py` delivers and flushes OTLP spans and metrics with fail-closed CLI exits (#1638).

## [0.12.1] - 2026-11-23

Patch release. The shipped Python files compile on Python 3.10 and 3.11, so `aesop doctor` passes on 3.11 and adopters on 3.10 and 3.11 are no longer broken by syntax the floor cannot parse (#1477). This section covers the merged PRs between v0.12.0 and origin/main.

### Fixed

- #1477 fix: keep shipped Python syntax compatible with 3.10
- #1474 fix(ask): split excess CLAUDE.md lines without a model
- #1471 fix(chat): serialize change summary facts in ask
- #1465 fix(ci): regenerate py shard timing from measured serial runs (4 shards, max 417 s; cap unchanged)

### Added

- #1472 ask: constrain proof receipt selection to eligible scalar IDs
- #1460 feat(chat): aesop ask spawns the driver turn engine (TUI driver P6)
- #1464 feat(chat): peer bus v3 - /codex, /codex-app, /agy, /peers and aesop post
- #1466 feat(chat): one shared activity feed under ~/.aesop plus a Python emitter, so driver and peer jobs show in the TUI
- #1470 Extract CI failures with exact source-line links

### Changed

- #1413 event store: append failure modes (durable-but-head-failed, torn tail, stale temp head)
- #1467 docs(readme): bump release version to 0.12.0 and add regression test

## [0.12.0] - 2026-11-21

Release that brings the npm package and the README in line with the current license. The project is MIT-licensed from 2026-10-27 (commit ee9ed649, #1330, which relicensed from PolyForm Noncommercial 1.0.0); npm `latest` 0.11.0 still carried the PolyForm notice. This section covers the merged PRs between v0.11.0 and origin/main.

### Added

- #1441 feat(driver): one-shot turn engine python -m driver.turn (TUI P1)
- #1436 feat(chat): aesop ask: headless one-shot for agents
- #1432 feat(chat): talk to local open-weight models via Ollama (model-agnostic harness)
- #1428 feat(chat): spec-driven TUI improvements
- #1417 feat(loop): pre-test gates on worker patch output
- #1388 feat(chat): repaint in place, timed spinner, streaming pipe source, TAB stops, history seam
- #1385 feat(auth): zero-dependency auth CLI with control ops on the stream-json pipe
- #1384 feat(chat): zero-dependency interactive chat TUI on the stdio TTY seam
- #1379 feat(stdio): generic zero-dependency stdin/stdout pipeline
- #1356 feat(tools): claudemd_lint ratchets a 1024-byte line cap per CLAUDE.md file
- #1354 feat(gates): machinery-map symbol gate, skipped only on a scaffold without the map

### Changed

- Relicensed to MIT (from PolyForm Noncommercial 1.0.0). See #1330.
- #1448 docs: aesop is overhauling into a model-agnostic harness (with measured token economics)
- #1427 docs(specs): frozen specs for planned chat and state-ownership features
- #1422 docs: foreign-agent interop contract (Codex, agy)
- #1421 Add harness-neutral comparison corpus and shared results home
- #1418 Add Google Gemini worker seat with config-selected driver and trial runner
- #1416 Add brief lint for asserted names and imports before first model call
- #1420 test(collect-signals): bound the junk walk, not whole-process wall time
- #1415 wave loop: redispatch on identical repeat failure; repair rounds carry latest test output
- #1414 chore(gates): re-measure inprocess-timeout baseline (approved by Matt 2026-11-18)
- #1412 event store context core (merge of branch event-store-context-core)
- #1410 event store trigger watch (merge of branch event-store-trigger-watch)
- #1408 event store verify requires head (merge of branch event-store-verify-requires-head)
- #1409 event store lock not tracked (merge of branch event-store-lock-not-tracked)
- #1407 shard matrix no fail fast (merge of branch shard-matrix-no-fail-fast)
- #1405 event store one claim slice (merge of branch event-store-one-claim-slice)
- #1404 event store append lock (merge of branch event-store-append-lock)
- #1403 event store verify v1 seq (merge of branch event-store-verify-v1-seq)
- #1406 shell audit log append race (merge of branch shell-audit-log-append-race)
- #1396 docs(dispatch-model): drop unsourced and computed cost figures
- #1394 docs(archive): drop unsourced cost figures
- #1395 docs: drop unsourced cost figures from top-level pages
- #1393 docs(archive): drop unsourced cost figures, cite bench median
- #1392 docs(lane-contract): Mode 2 repos stop at PR open, never armed
- #1390 chore(tests): fix stale comments in auth-cli spec (f-2a1383b1)
- #1386 docs(lane-contract): chunked S3 test-log recipe under the 180 s harness window
- #1383 docs(lane-contract): S3 test-log recipe (foreground reporter log, no reruns)
- #1373 checkpoint(2026-10-29T02:38Z): port 02:18Z-02:38Z orchestrator lines to main
- #1372 checkpoint(2026-10-29T02:16Z): port generator-landed and fail-open-gates lines to main
- #1371 checkpoint(2026-10-29T01:55Z): port MATTWORKPC catch-up deltas (hooks regen, receipt key, compact restore, clock correction) to main
- #1370 chore(receipts): register MATTWORKPC receipt pubkey
- #1369 checkpoint(2026-10-29T01:50Z): cross-box catch-up state captured from mattworkpc session
- #1367 docs(tools): split tools/CLAUDE.md into a map and six per-group pages
- #1366 test(scaffold): teardown never masks the real assertion and the budget failure reports elapsed time
- #1365 docs(lane-contract): S4 SHIP names per-branch message files and scans by range when the tree is committed
- #1293 docs(tools): record Atomics.wait backoff in lock.mjs entry (tracker 4fc897d6b12f)
- #1363 docs(ci-catalog): CI-A31 sync-gate base-ref shape and CI-A32 incident DRIFT on a PR
- #1358 docs(lane-contract): S3 gate list runs the G10 encoding lint
- #1357 docs(ci-catalog): CI-A30 Loop-Proof gate row; CI-A25 says which sed shapes are now allowed
- #1301 chore(deps)(deps): Bump anthropic from 1.13.0 to 2.1.0
- #1297 chore(stats): scheduled refresh
- #1302 chore(deps)(deps): Bump the minor-and-patch group with 4 updates
- #1355 docs(ci-catalog): rows CI-A22 to CI-A29 and the catalog lookup in the S3 and S4 stage rows
- #1350 docs(lane-contract): S3 names the aesop gate list, S4 commits before merge
- #1346 chore(deps): bump ui/web minor-and-patch group with rebuilt dist
- #1344 ckpt(state): NEXT STEPS rewritten for 2026-10-27
- #1339 docs(state): land the 2026-10-27 local STATE.md checkpoint
- #1338 test(lockguard): count the fresh-mkdir acquirer as a winner; add barrier-released reclaim case (f-e2a51807)
- #1337 test(emit_receipt): _alive treats a reaped or zombie pid as dead on POSIX (f-c57accac)
- #1336 docs(ci-catalog): add CI-A16..A21 for the six R-CI-1 categories (f-454bb7ad)
- #1334 docs(hooks): check_* count is 23, list the three unnumbered checks (f-284c87fa)
- #1333 docs(archive): bind essay incident counts to docs/INCIDENTS.md (f-ff93d867)
- #1332 docs: one page per topic; README and CONTRIBUTING enter through the blueprint (R-END-1/2/3)
- #1331 docs(entry): rewrite README, docs index and quickstart for the public MIT repo
- #1328 docs(gates): gates and hooks, claim-binding stub, install guide, gate reference (OSS blueprint L5)
- #1326 docs(event-store): correct the verify guide and CLI paragraph after #1321
- #1330 chore(license): relicense to MIT from PolyForm Noncommercial 1.0.0
- #1329 docs(security): report through GitHub private vulnerability reporting; note the undici advisory resolved
- #1327 docs(receipts): receipts loop, signed receipts, verify guide and receipt format (R-OSS-1)
- #1325 docs(trust): L7 provenance, security, contributing, releasing (OSS blueprint)
- #1324 docs(tools): join two same-tool bullet pairs so tools/CLAUDE.md is under the 150-line cap
- #1320 docs: stage lanes, crash-only and the stage matrix (R-OSS-1)
- #1321 docs: stage lanes, crash-only and the stage matrix (R-OSS-1)
- #1319 docs: retire narrative docs and add the OSS blueprint plan
- #1311 ci(regen-on-main): pass step outputs via env and NUL-safe git add (SEC-8)
- #1309 docs(stage-contracts): keyrun S0 EVIDENCE and S5 VALIDATE cells (R-IMG-1)
- #1306 docs(lane-contract): scan --range after a merge-forward, never retry --staged on an empty index
- #1300 chore(deps)(deps): Bump certifi
- #1303 docs(lanes): S4 scans --range after a merge-forward commit; never push past a refusal (CI-A15)
- #1298 docs(state): pin the INTENT block and goal tree G0-G7 with rulings pointers
- #1296 ci: pin text files to LF and media to binary in .gitattributes (R-CI-2)
- #1292 docs(lane-contract): stage lanes section (G5)
- #1291 docs: stage x category lane contracts (G5, R-LANES-1)
- #1290 docs(state): pin G1.2, G1.3, G3.1, G4 goals and the v0.11.0 version line
- #1289 docs(ci): fold CI-A1 refutation, CI-LINEAR-BASE and CI-LITERAL-PATHS recipes into the catalog (G1.3)
- #1287 ci: sweep recurring CI reds into docs/CI-CATALOG.md with one root fix per category (G1.3)
- #1288 ci(CI-A1): print per-generator timings in the scaffold push-gate step

### Fixed

- #1445 fix(chat): coalesce repaints during bracketed paste
- #1440 fix(chat): bucket Ollama num_ctx (8k/16k/32k) and never shrink it, to stop model reload thrash
- #1444 fix(chat): drop the empty reply bubble on a failed turn and count it as 0 tokens
- #1439 fix(chat): Ctrl-C cancels the active request while later turns are queued
- #1438 fix(chat): cursor movement and deletion across Unicode graphemes
- #1435 fix(chat): size Ollama context via native /api/chat num_ctx and warn when input exceeds the window
- #1426 fix(chat): show failed history saves and write history atomically
- #1425 fix(chat): paste mode can no longer stick after a lost paste-end
- #1424 fix(metrics-gate): exempt root checkpoint journals
- #1397 fix(tripwire): excuse a memory write only on an exact path and sha256 ledger row
- #1391 fix(tests): pin the collect-signals scan root so the suite never walks the real TEMP tree (f-d3175771, f-ae2b205a)
- #1389 fix(auth): restrict win32 credential file ACL to the current user
- #1387 fix(tests): retry rmSync on EPERM/EBUSY/ENOTEMPTY in dash-fresh-init cleanup
- #1381 fix(stdio): single TTY seam, real EPIPE test, ship stdio/ in the tarball
- #1374 fix(backup-fleet): prevent 22-minute autodiscovery hang with early heartbeat + timeout bounds
- #1375 fix: status heartbeat path resolution prefers the machinery checkout (wrong-data P0) + machinery-map citations (f-58ff8836)
- #1376 fix(tools): healthcheck UTF-8 output on Windows cp1252 consoles (f-6905850f)
- #1364 fix(gates): claudemd_sync_gate resolves origin/<base> and fails closed instead of diffing HEAD~1
- #1359 fix(receipts): _kill_process_tree reaches orphaned and re-sessioned descendants
- #1361 fix(incidents): a gate keyword infers an incident only beside an incident verb
- #1360 fix(gates): verify_gates_wired reads every nested tools/**/CLAUDE.md
- #1315 fix(backup-fleet): scan the exact pushed range and fail closed on every listing, tree and push error
- #1352 fix(cli): every runtime subcommand answers --help before its side effect
- #1353 fix(cli): scaffold skips ignored artifact directories at any depth
- #1351 fix(tests): tearDown retries rmtree on a lingering Windows handle
- #1349 fix(claudemd_sync_gate): a dist-only ui/web rebuild is not drift
- #1348 fix(cli): scaffold does not ship the aesop-only machinery map
- #1347 fix(gen_suite_counts): retry one transient git failure, report stderr
- #1345 fix(emit_receipt): docs-only owning shards for tools/*.py changes
- #1343 fix(cli): init and doctor answer --help before any side effect
- #1342 fix(claudemd_lint): count lines the way wc -l does
- #1340 fix(event_store): anchor the day-file tail to a stored head hash so last-line edits fail verify (f-8049b579)
- #1335 fix(metrics-gate): skip $N awk field refs inside HTML comments (f-91214b7d)
- #1323 fix(ci): run hooks/claude node tests (dark node tests, R-AUDIT-TCI-4)
- #1322 fix(watch): report non-zero when the watched child dies by signal (SEM-15)
- #1318 fix(state-root): expand ~ in state_root and map dash signal exits (SEM-1)
- #1317 fix(dash): trust only the bound loopback port for CSRF origin checks
- #1316 fix(secret-scan): stop flagging subscript expressions as secret assignments
- #1314 fix(secret-scan): report real-shaped keys carrying placeholder words; read non-ASCII staged paths
- #1313 fix(portability): catch case and escaped home paths, add --tracked mode, scrub real path from reliability report
- #1312 fix(deps): bump undici to 8.12.3 in ui/web lock (Dependabot #21)
- #1310 fix(security): untrack bench jsonl with personal identifiers (SEC-1)
- #1305 fix(tools): dispatch_lint UTF-8 output; record in tools/CLAUDE.md

## [0.11.0] - 2026-10-22

Release carrying the hash-chained event store, the per-project event store plan, and a dated provenance record. This release covers 18 PRs merged since v0.10.4 (2026-10-22T00:54:37Z), #1264 through #1284. #1284 (event-store projections) landed on main after the first cut and is included.

### Added

- #1280 feat(event_store): v2 store core, registry resolver, append cli (G1.1). Each event carries a sha256 `prev` field over the previous event, so the store is hash-chained.
- #1281 feat(event-store): migrate.py per-project split of the frozen v1 log (G1.1, L3)
- #1282 feat(event-store): init + append-only guard (G1.1 L2)

### Fixed

- #1283 fix(event-store): open store.json-less v1 log read-only (f-b15b603b)
- #1284 feat(event-store): projections; the `project` subcommand renders pending, rulings by goal and checkpoints across per-project stores (squash d007c47d)
- #1264 Fail closed: receipt phase, audit lock spill, exit-2 blocks, Linux-shape covered paths
- #1269 fix(secret_scan): range scans every commit; cache removed; regex/DSN exclusions tightened; zero-file and empty-index fail closed; GIT_DIR scrubbed (audit 2026-10-22)
- #1271 fix(secret_scan): example/test host no longer excuses a real DSN password
- #1275 fix(pre-push): C:/ TMPDIR suite passes 78/0 (identity pin check, PATH-safe stubs)
- #1286 fix(pack): the npm tarball now ships tools/receipt_pubkeys, so the provenance receipt verifies offline from the installed package (`emit_provenance_receipt.py --verify` prints `provenance receipt VALID`)

### Testing

- #1273 test(pre-push): hung-python3 case measures the resolve_py_bin probe, not a full push
- #1274 test(pre-push): pin-table case expects the canonical path the policy prints
- #1276 test(pre-push): add no-hang control for the resolve_py_bin probe

### Documentation

- #1267 docs: checkpoint STATE.md for v0.10.4 and 2026-10-22 decisions
- #1268 docs(contract)+verify-receipt: never update-branch on receipt repos; MISSING names the receipt-less sha and author (f-132aa25c)
- #1270 docs(lane-contract): aesop never update-branch; exact Hook-Proof/Loop-Proof shape
- #1277 docs(state): land goal-tree INTENT block on origin/main
- #1278 docs(state): port pinned INTENT block with goal sub-tree to origin/main
- #1279 docs(plans): per-project event stores plan (G1.1, R-EVENTSTORE-1)

### Provenance

- Added `docs/PROVENANCE.md`, a table of 16 first-commit shas with UTC author and committer dates, and `docs/PROVENANCE.receipt.json`, an Ed25519 receipt over that file. This is a dated record of an independent developer's contributions, published because large language models absorb such work into training and later outputs without attribution.

## [0.10.4] - 2026-10-22

Patch release so the npm package page keeps rendering its README after the GitHub repo goes private. Every README image is now served from the published npm package through the jsDelivr CDN, pinned to this version, and the Mermaid source lives in `docs/img/kernel-boundary.mmd` instead of a README `<details>` block that npm shows as plain text.

### Fixed

- #1262 fix(hooks): pre-push gates pinned to the aesop checkout, escape events counted, escape assignments forbidden in dispatches
- #1265 docs(readme): kernel-boundary Mermaid rendered to SVG and bare-fence gate added (readme_lint)
- this release PR: npm-safe README images (jsDelivr CDN at 0.10.4), Mermaid source moved to docs/img/kernel-boundary.mmd, readme_lint rejects raw.githubusercontent.com and github.com blob/raw image URLs, package.json ships docs/img, assets/logo.png and the lens-fanout clip

## [0.10.3] - 2026-10-21

This release covers 80 PRs since v0.10.2 (2026-10-18), #1174 through #1256, merged after the v0.10.2 release commit.

### Added

- #1191 feat(tools): lossless union reconcile for diverged append-only logs
- #1222 feat(multibox): box fence - BOX_PROTOCOL gate stops a stale box from running
- #1232 feat(gates): LOOP-MANIFEST.json and Loop-Proof gate for aesop loop machinery

### Fixed

- #1181 fix(stats): end stats-refresh PR body with Aesop footer
- #1183 fix(mcp): fleet_status reads watchdog heartbeat from CONDUCTOR_ROOT, not STATE_ROOT
- #1184 fix(dash): conductor root by live heartbeat; UNRESOLVED never STALE
- #1185 fix(secret-scan): fail closed on nonexistent path arguments (17aa5e02e34d)
- #1186 fix(tracker_guard): fail closed on malformed tracker.json or corrupt journal (df1f7058c269)
- #1187 fix(watchdog): announce AESOP_ROOT derivation instead of silent default (cebab35aabeb)
- #1188 fix(dash): bound dash-extra transcript cache and stop persisting prompts (44ce0f022454)
- #1190 fix(scan): cred-harvest suppression uses whole-token clause rule (tracker 94a2cc553503)
- #1194 fix(tracker_reconcile): never print FIXED or exit 0 when the close write fails (70334b87760f)
- #1195 fix(bench): replace retired claude-3-5 default; verified 5.5 prices; fail closed (2d645641c020)
- #1196 fix(git-integrity): malformed --repos-json fails closed instead of blocking on stdin (5999373469c2)
- #1197 fix(wave-loop): surface journal write failures (e107455fa22b)
- #1198 fix(init): --force never writes through a symlinked pre-push hook (7db5af78a8a5)
- #1200 fix(state_store): tracker_append_item retry after WriteConflict no longer duplicates the item (11bececf532c)
- #1203 fix(health-score): resolve python3 then python like sibling tools (397553876e57)
- #1204 fix(secret_scan): scan_content judges DSNs by password, not DB path (scan-content-dsn)
- #1206 fix(mcp): read-only instances helper never creates or writes state.db (t-e9a72d)
- #1207 fix(pre-push): gate-base cache is uid-scoped and never deleted (c730e29d46ea)
- #1208 fix(toolchain): read watchdog heartbeat from CONDUCTOR_ROOT, fail closed
- #1209 fix(dispatch_lint): a URL '//' no longer masks a command (1f024dc61697)
- #1210 fix(tracker_guard): --enforce exits 1 when a zombie revert fails (84e4a43f4140)
- #1211 fix(pr_sweep): no 100-row PR cap; fail closed on required-check reads (5f0c5b842f2b)
- #1213 fix(receipt): bound each receipt-matrix part with a per-part timeout
- #1214 fix(ingest): surface quarantined schema-invalid task events in status (7ddff224ea4c)
- #1215 fix(tools): make wave_history/wave_preflight CLI docs match the parser (6e189130e166)
- #1216 fix(ui/gantt): render unknown durations as 'unknown', never 'nulls' (40bfc022e59e)
- #1217 fix(merge_train): pin every merge to the snapshotted head (tracker 31c0ddd1e22b)
- #1218 fix(tracker): treat 'todo' and 'in-progress' as active statuses (a879cf665047)
- #1219 fix(metrics-gate): BUILDLOG.md retraction marker for historical unverified metrics
- #1220 fix(pr_sweep): pass stdin=DEVNULL to gh so the hidden watchdog stops raising WinError 6
- #1223 fix(pre-push): scope metrics/test-coverage gates away from crash-backup refs
- #1224 fix(secret_scan): exclude regex-literal values from generic_credential_assignment
- #1225 fix(bench): price run_seam_u calculate_cost from the shared pricing table
- #1226 fix(pr-sweep): never arm auto-merge on a stacked PR
- #1227 fix(secret_scan): stop generic_credential_assignment firing on slash-delimited regex literals (f-332fcec2)
- #1229 fix(conductor-root): fail closed when CONDUCTOR_ROOT is unresolved
- #1231 fix(scaffold): skip __pycache__ and *.pyc in template copy
- #1239 fix(stateapi-lint): buildlog-md-write fires only for modules that write
- #1244 fix(state_store): bound write lock wait and serialize in-process writers

### Changed

- #1174 LANE-CONTRACT: sanction two merge modes; default branch not hard-coded
- #1175 docs(readme): add contact policy notice
- #1176 docs(checkpoint): union origin/main and primary checkpoint delta (0258)
- #1177 chore(stats): scheduled refresh
- #1178 docs(contract): one merge-mode rule for lanes (LANE-CONTRACT s6)
- #1179 docs(contract): add 8c shared append files, DIRTY repair rule
- #1180 docs(contract): exempt update-branch merge commits from trailer rule
- #1182 docs(contract): hook probes must not write the real resistance ledger
- #1189 docs: fix broken WHY-CRASH-ONLY links and stale DEMO.md scaffold step
- #1192 test: regression guards for stale watchdog heartbeat and regen fail-closed
- #1199 test: make hygiene-gap tests execute and test behaviour (3f49833d771e, 74a4ab3a1078)
- #1202 ci: pin actionlint to sha256-verified release tarball (tracker 768c26047468)
- #1205 docs: fix remaining broken doc links from tracker 89ddff415b30
- #1221 chore(incident): 2026-10-20 host crash and recovery (aesop demo)
- #1228 docs(readme): explain the kernel boundary
- #1230 docs(readme): add kernel and what you fill in section
- #1233 docs(state): correct Current Version to v0.10.2
- #1234 docs(lane-contract): add 8d Receipt first (push early, draft PR early)
- #1235 docs(lane-contract): s6 draft-then-arm order for Mode 1
- #1236 docs: evening checkpoint 2026-10-20 (NEXT STEPS + BUILDLOG)
- #1237 docs: checkpoint 2026-10-21 00:35Z (keyrun lane honesty while playable PR lands)
- #1238 docs(lane-contract): s6 arming merges at once when no checks are required
- #1240 docs: checkpoint 2026-10-21 00:50Z (pre-compact fleet state)
- #1241 docs(checkpoint): 2026-10-21 01:40Z gh-bound merges and open items
- #1242 docs(checkpoint): 2026-10-21 01:50Z hook-hardening stranded PRs, checkpoint merged
- #1243 perf(pyflakes): scan only changed files in the ratchet gate
- #1245 docs: checkpoint 2026-10-21 02:10Z (keyrun lanes on #370/#366, #396 D54/D55 in flight)
- #1246 perf(secret_scan): clean-verdict cache for path-mode scans
- #1247 docs(lane-contract): CI contract for keyrun lanes
- #1248 docs(plans): throughput regression and scale plan 2026-10-21
- #1249 docs(lane-contract): standing shell and hook shapes, scene tests run by lanes, the brief shape
- #1250 docs(lane-contract): ordering rules and required discovery-cost fields
- #1251 docs(lane-contract): hook-safe shapes (clock, code reads, git paths, push, branch base)
- #1252 LANE-CONTRACT: rules lanes missed this span
- #1253 LANE-CONTRACT: seven lane rules from 2026-10-21 hand-backs
- #1254 contract: five lane rules from 2026-10-21 (worktree collision, stub red, HostLine, cd && npx, fold anchor)
- #1255 contract: trailer for every lane, row file always, ANIM channel, cd && scope, capture mkdir
- #1256 docs(contract): Discovery answer is consequence-free (sensor, not gate)

## [0.10.2] - 2026-10-18



### Fixed

- The local receipt emitter resolves the trunk the way the pre-push hook does (origin/HEAD, origin/main, origin/master, else HEAD on a fresh remote), so a bootstrap or master-trunk push no longer fails with "merge-base origin/main failed". Receipts record the ref used as `trunk_ref`, and a non-GitHub origin (local path or other host) skips the check-run POST with a WARN and records `posted.skipped`; a GitHub-side error still blocks.
- `tools/metrics_gate.py` fails closed on an unresolvable range: any git failure (git exit 128 for an unknown ref such as a `0000000...<sha>` base, or an exception) now prints `METRICS-GATE: BLOCK unresolvable range <range> (git exit N)` and exits 1 instead of passing the push unscanned. A resolvable range with no `.md` changes still passes.
>- The test-isolation tripwire classifies `state/compact-on-stop-job-<pid>.json` (the live Stop-hook job file, rewritten every time a live session stops a turn) as a live-writer event reported as INFO, instead of failing a pre-push run with `(fleet-state root) changed`; every other fleet-state change still fails.
>- `aesop doctor` port check now probes the dashboard port the project configures (`PORT` env, then `aesop.config.json` `dashboard.port`, then 8770, the same resolution `aesop dash` uses) and labels the row with that port, instead of always probing a hardcoded 8770.
- `verify_receipt` scoped profile recomputes its required shards from the receipt's changed files via `emit_receipt._find_owning_shards` and fails closed to all four shards when the owning set is unknown (None) or empty (docs-only), so a scoped receipt that omits an owning shard, or a docs-only scoped receipt, no longer verifies VALID; a full-profile receipt keeps the caller's `--required` list.
- `verify_receipt` resolves its default `--main-ref` with the same trunk resolver the emitter uses (`emit_receipt.resolve_trunk`: origin/HEAD, origin/main, origin/master, else HEAD), instead of a hardcoded `origin/main`; an explicit `--main-ref` that does not resolve is still refused (exit 2).

### Merged pull requests (since v0.10.1)

- #1152 docs: service interaction map (how the aesop machinery actually connects)
- #1153 guard: in-process HTTP timeout lint (resolver escape) + shard-2 flake fix
- #1154 fix(doctor): port check honours the configured dashboard port
- #1155 fix(pre-push): metrics gate and tag ranges scan the pushed refs, not HEAD
- #1156 fix(tripwire): compact-on-stop job file is live-writer INFO, not pollution
- #1157 fix(claudemd-lint): resolve --base-ref to the repo trunk, fail closed
- #1158 fix(receipt): emit_receipt resolves the trunk like the pre-push hook; skip check-run on non-GitHub origin
- #1159 fix(metrics-gate): fail closed on an unresolvable range
- #1160 docs: checkpoint STATE.md + BUILDLOG.md 2026-10-17T23:2xZ
- #1161 docs: checkpoint STATE.md + BUILDLOG.md 2026-10-17T23:46Z
- #1162 fix(receipt): verify_receipt default --main-ref resolves trunk like emit_receipt
- #1163 docs: checkpoint 2026-10-18 00:10Z (STATE + BUILDLOG delta since #1161)
- #1164 docs: checkpoint 2026-10-18 00:20Z STATE/BUILDLOG
- #1165 fix(receipt): scoped profile recomputes required shards from owning shards
- #1166 docs: checkpoint 2026-10-18 00:47Z (STATE/BUILDLOG)
- #1167 docs: add acceptance section (done-per-user, not done-per-CI) to LANE-CONTRACT
- #1168 docs: checkpoint-0048 (STATE/BUILDLOG union)
- #1169 docs: add 8b landing and 9a index-first reading to LANE-CONTRACT
- #1170 fix(verify-receipt): docs-only scoped receipts require no py shards
- #1171 docs: checkpoint 0049 (STATE/BUILDLOG union through 2026-10-18T01:36Z)

## [0.10.1] - 2026-10-17

### Changed

- CI hardening: every GitHub Actions `uses:` pinned to a full commit SHA with a version comment; top-level `permissions: contents: read` in every workflow, with write grants moved to the jobs that need them; npm pinned to 12.2.0 in publish.yml (the version the last green publish used).
- Docs: corrected dependency and Python-floor claims to match the repo (no runtime npm dependencies; CI floor Python 3.11; PyYAML/cryptography/playwright/opentelemetry/anthropic/pyflakes listed in new `pyproject.toml`) and added a prompt-injection threat model to `docs/ARCHITECTURE.md`.
- Test diagnostics: `tests/helpers/timed-spawn.mjs` (`timedSpawnSync`) wraps the spawns in `tests/scaffold-fresh-push.test.mjs` and `tests/scaffold-onboarding.test.mjs`. A failing or timed-out child writes one `[timed-spawn] <label> elapsed=<ms>ms status=... signal=... error=...` line plus the stderr/stdout tails straight to stderr, so the CI log names the spawn that hung. `AESOP_TEST_SPAWN_TIMING=1` also logs successful spawns. Timeouts and assertions are unchanged.
- Diagnostics: a tracker create (`ui/collectors.py:create_tracker_item`) that takes longer than `AESOP_TRACKER_SLOW_SECONDS` (default 1.0) writes one stderr line `tracker-create slow: total= migrate= append= render= state_dir=` naming the slow stage; faster creates write nothing. No behaviour change.
- Receipt honesty: a scoped push that selects zero python shards now posts check-run conclusion `neutral` instead of `success`; red stays `failure` and the verifier is unchanged (#1085).
- `tools/ingest_task_events.py` appends one `agent_done` (or `agent_stalled` on an error stop_reason) event per lane task_event to stream `agent_lifecycle`, deduped on the task event_id (#1083).
- CI: the CI Python test dependencies are single-sourced in a root `requirements-ci.txt` (versions unchanged from ci.yml; cryptography stays pinned to 50.0.2). Every workflow pip step runs `pip install -r requirements-ci.txt`, and `tools/ci_workflow_lint.py` fails any step that re-lists those packages inline, so the shard job can no longer drift from ci.yml.
- Doctor layout detection: an init'd repo (no scaffold directories) reports the five-directory check as n/a instead of failing, and the `~/.claude/skills` check runs only with `--global` (#1092).
- Dependencies: Dependabot bumps merged to main for `playwright`, `@playwright/test`, `@testing-library/user-event`, the minor-and-patch dev group, and the Python `anthropic` client (0.120.0 to 1.13.0, a major-version bump; review the SDK migration notes if you pin it) (#1134, #1135, #1137, #1138, #1148, #1149, #1150).
- Docs: `docs/MACHINERY-MAP.md` is an evidence-bound map of every gate, daemon, store, lane contract and monitor (#1132).
- Docs: `docs/INCIDENTS.md` regenerated at main head after a squash dropped a branch-baked row (#1115).
- Tests: the scaffold test suites stop hitting the CI spawn caps (#1139); the boot-state tests lock the state-dir resolution order `--state-dir`, `AESOP_STATE_ROOT`, repo `state/` (#1084).
- CI: checks trigger on bot-opened stats-refresh PRs (fd7d0822).

### Added

- Added `tools/goal_state.py` (orchestrator GOAL as append-only `goal_set` events in the event store) and `tools/boot_state.py` (one deterministic, byte-capped boot brief from the store, STATE.md ACTIVE, BUILDLOG tail and git; exits 2 on an unreadable store).
- **Boot brief from the event store**: `tools/boot_state.py` projects one canonical boot brief from the event store, with `tools/goal_state.py` for goal events (#1053).
- Added the `state_root` config key as the single live event-store root (`tools/state_root.py`: `--state-dir` > `AESOP_STATE_ROOT` > `aesop.config.json` `state_root` > fail closed); `tools/boot_state.py` and the watchdog ingest now read the same store instead of a silent `<repo>/state` default. (#1090)
- Added `tools/pr_trigger_check.py`, a read-only single-shot detector that reports open PRs whose current head sha has no `pull_request` workflow run (exit 1 if any open non-draft PR lacks one, 2 on gh error); detects only, never remediates (#1088).
- Added `tools/lane_ab_report.py` (stdlib; reports the lane-contract A/B experiment from `lane-ab.jsonl` and the hook-denial ledger: per-arm dispatches, forced count, denials per dispatch, arm B page-fault relaunches, rules_by_fault_count; exits 2 on unreadable input) and `LANE-CONTRACT-MIN.md` (walls-only arm B brief).
- Added supply-chain hygiene: `requirements.lock.txt` (hash-locked runtime deps from `requirements.txt` via `pip-compile --generate-hashes`, verified with `--require-hashes`), `.github/workflows/scorecard.yml` (OpenSSF Scorecard) and `.github/workflows/codeql.yml` (CodeQL for javascript-typescript and python), all actions SHA-pinned.
- Added the refuted ledger: `docs/refuted.jsonl` (committed record of measured-and-killed ideas, gate-bounced claims and REFUTED lanes), `tools/refuted_ledger.py` (validate, add, stats, redact; fail-closed) and `docs/REFUTED.md`.
- Added the `state_store` adopt mode: an explicit, provenance-stamped adopt for disk-only tracker items (#1098).

### Fixed

- Fix: the ASCII ratchet (`tools/encoding-ascii-baseline.json`) now counts non-ASCII characters per file instead of exempting whole files. A baselined file that gains a non-ASCII character fails (`encoding_lint.py --check`); a count that falls passes. `.github/workflows/*.yml` joins the ASCII scope with zero baseline entries (five workflows made ASCII). Tests: `tests/test_encoding_lint.py::AsciiScopeTest`.
- Fix: the pre-push hook no longer hangs when a `python3` on PATH blocks. `resolve_py_bin` probes each candidate with a bounded `timeout 5` run, skips an unusable one with a WARN line, and fails closed (`Error: no usable python interpreter; push blocked.`, non-zero exit) when none is usable. The interpreter is resolved once per push, so the probe costs at most one bound.
- Fix: `baseline_liveness_check.py` consumer discovery now requires a real `--baseline` declaration (`add_argument("--baseline")` or an argv `== "--baseline"` parse), not a bare `--baseline` string; a writer table that lists `--baseline` in argv strings (e.g. `tools/init_project.py` on the PUSH_GATE_GENERATORS branch) is skipped with an INFO line instead of being probed and failing closed as "could not query consumer".
- Fixed: the subagent model-policy hook (`hooks/claude/force-model-policy.mjs`) now fails closed on malformed, empty, timed-out, or errored input (permissionDecision deny) instead of allowing the dispatch unchanged (#1082).
- Fix: `baseline_liveness_check.py` no longer probes writer/seed tables. A `tools/*.py` file that only quotes a baseline filename is a consumer only if it also declares `--baseline`; otherwise it is skipped with one INFO line instead of failing closed as a "consumer error".
- Fix: the no-timeout receipt branch of the pre-push hook now propagates the child's real exit code (red receipt matrix blocks the push on hosts without timeout/gtimeout) (#1091).
- `aesop init` now generates the push-gate artifacts doctor requires and writes a `repos` key (#1079).
- Docs: `LANE-CONTRACT.md` §4a item 8 no longer tells lanes to push with `AESOP_RECEIPT_EMIT=0` (interim ended with #924); receipts are emitted on every push. (#1081)
- Docs: `SECURITY.md` supported-versions table now lists 0.10.x (older lines not supported); `ui/README.md` Python floor and dependency statement aligned with the root README (Python 3.11+).
- Docs: README adopter step now runs `npx @matt82198/aesop doctor` instead of `npx . doctor` (the scaffold writes no `package.json`, so `npx .` failed with ENOENT) (#1080).
- Fixed MCP server metadata drift: `mcp/package.json` author now matches the root package (Matt Culliton), and the `mcp/server.mjs` initialize response advertises protocolVersion `2025-11-25` (was `2024-11-05`); guarded by `tests/mcp-metadata.test.mjs`.
- CI: `.github/shard-timing.json` populated with per-file test counts (a proxy, not measured runtime) so the timing-balanced shard path engages; balanced 4-shard split measured 1674/1673/1673/1673 (was 1607/1583/1520/1983 round-robin) (#1089).
- Fix (CLI): the final summary's `cp ... ~/.claude/CLAUDE.md` instructions now back up the existing global file first; the scaffold never performed that copy, but the printed text would have overwritten it silently (#1086).
- Fix (CLI): `--repos` entries must be existing directories; a missing path, file, or URL now exits 2 before anything is written, instead of recording a nonexistent repo (#1086).
- Fix (receipt emitter): both fail-closed fallbacks in the scoped shard selection (underivable shard map, unowned `tools/` change) now run the injected `registry` instead of `DEFAULT_MATRIX`, so a caller with a different registry no longer gets "unknown matrix part(s)"; production is unchanged because the injected registry equals `DEFAULT_REGISTRY`.
- Fix (init pre-push hook): a malformed stdin line (fewer than four fields, or an empty ref or sha) now prints a one-line diagnostic and exits 1 instead of falling back to a whole-tree scan and passing; the zero-sha new-branch and deleted-ref paths are unchanged.
- Fix (daemons): the watchdog task command is grouped so its log covers the whole run (#1151); the watchdog lock is pid-aware and atomic, its backup scan fails closed, and selfheal honours HALT (#1100).
- Fix (daemons): the installer plan mode never touches the scheduler in tests, and daemon tasks run with no visible window (#1133); tasks re-register when only the trigger interval differs (#1108).
- Fix (dash/monitor): the watchdog heartbeat path and home resolution are correct (#1099); the monitor reads the heartbeat path the watchdog writes (#1116).
- Fix (halt): the merge queue honours the box-wide HALT without `CONDUCTOR_ROOT` (#1095).
- Fix (hooks): the scrollback guard closes transcript-read bypasses (#1103); the pre-push `resolve_py_bin` probe is bounded (#1143); the dispatch-lint gate fails closed on unreadable paths and catches PR-number prose and fenced blocks (#1096); the generated-artifact gate passes files inherited unchanged from base (D46) (#1128); the pyflakes ratchet passes a baseline burn-down and blocks additions (D40) (#1127).
- Fix (liveness/gates): `baseline_liveness_check.py` requires a declared `--baseline` option for consumer discovery (#1144); the encoding-lint scan fails when empty or mis-rooted instead of reporting OK (#1112); the conflict-marker check fails closed on an unreadable tracked file in full-tree mode (#1109); the tripwires exit non-zero for signal-killed test runs (#1101).
- Fix (receipts): scoped shard selection fails closed to the full set with root-anchored discovery (#1122).
- Fix (onboarding): the init hook scans pushed refs; the scaffold keeps user files; `--force` refreshes the scan script (#1124).
- Fix (ci): `regen_all` always emits fixed output and regen-on-main no longer fails on no-drift (#1121); the regen-on-main job fails on regen errors and the pr-footprint gate tool is base-pinned (#1093); the template dispatch workflow runs `@matt82198/aesop`, not the unscoped `aesop` package (#1094).
- Fix (ui): the agent phase comes from structured transcript fields, not substrings (#1126); the gantt emits valid RFC 3339 timestamps and real durations (#1129); the tracker delete strips the query before reading `item_id` (#1125); `useSSE` reconnects after the StrictMode double effect (#1120).
- Fix (state): `boot_state` INGEST never reads fresh after a failed run and bounds GOAL to a quarter of the cap (#1106); `state_store` `compact_claims` keeps the live holder, not the first claim (#1097); `auto_merge` fix path works in a temp worktree and scans the real fix delta (#1107); `ci_merge_wait` reads PR state after a merge timeout or failure before retrying (#1104).
- Fix (logs): `rotate-logs` uses collision-safe archives, takes the lock before deciding, and rotates intact-on-failure (#1123); the transcript-replay `-o` never deletes an unmarked non-empty directory (#1130).
- Fix (mcp): the fleet helper resolves its python interpreter (#1102).
- Fix (bench): frontier runs no longer clobber results, and the candidate environment is scrubbed (#1110).
- Fix (wave): the wave loop shell injection is closed and the gate test is repaired (#1136); the wave-presets dashboard pipeline fails closed and the library module name is hyphen-safe (#1111).
- Fix (packaging): the npm package ships `mcp/instances-claims.py` (#1117).
- Fix (receipts tests): the receipt-flush placeholder tests carry real assertions (#1119).

### Security

- Security: the pre-push hook installed by `aesop init` now scans the pushed commit range (`secret_scan.py --range` over the pre-push stdin refs), not only the index, so committed secrets are blocked; fails closed on findings, scanner error, or missing scanner (#1087).
- Security: `secret_scan` scans vendored blobs, control-byte text, URL credentials and placeholder tokens (#1105).
- Security: the scan allowlist no longer suppresses exfiltration alerts by substring match (#1118).

## [0.10.0] - 2026-10-15

> **Status notice:** Aesop Kernel is mid-way through a major event-based overhaul whose goal is restoring fully fail-closed hooks. The 0.9.x and 0.10.x minor releases may show some degradation versus earlier versions while that lands.

Release-prep minor: receipt and verify-receipt hardening, pre-push policy fixes, incident-report gate
corrections, and test-isolation race fixes. 71 PRs merged since v0.9.2 (2026-10-14).

### Fixed
- **CLI flags**: `aesop --version` and `-v` print the package version and exit 0 without touching the filesystem; any unknown `-` flag exits 2 with `unknown option: <arg>` instead of scaffolding into the current directory (#1044).
- **Scaffold**: a fresh scaffold can push to a fresh remote, covered by the pre-push hook and doctor baseline checks (#1050).
- **Bench**: `bench_runner` refuses the claude-CLI runner when `AESOP_BENCH_OFFLINE=1` (#1048).
- **Merge actors**: `merge_queue` and `merge_train` honour the box-wide halt, and PR head fetches are option-safe (#1049).
- **UI collectors**: an unreadable `tracker.json` no longer marks the migration complete (#1052).
- **Watchdog `--once` smoke**: prints `WATCHDOG SMOKE: FAILED (halt check error, exit N)` and exits 1 when the halt check fails closed; a genuine `.HALT` still passes (#1054).
- **Multi-dispatch path claims**: the claim lease TTL is `max(multibox lease_ttl, --timeout + 60s)` instead of a hard-coded 300s, so a `--timeout 1800` dispatch keeps its claim (#1056).
- **auto_merge**: refuses to run while the box is halted (box-wide `.HALT` or checkout `.HALT`), before any GitHub call, merge or origin write; a halt-check error also halts (#1058).
- **Receipts**: `verify-receipt` trusts the base-tree verifier and keyring, not the PR head (#1020); fails closed on a missing receipt (#970); polls for a 300s window instead of one 60s retry (#1040); spooled receipts post automatically after push (#1012); scoped shard map follows `ci_shard_runner` (#1035).
- **Pre-push policy**: branch policy judges the remote ref, not the local branch (#1034); the hook blocks on a red required receipt part (#1011); the generated-path guard allows a touched path that is exactly generator output (#1028); base extracts include `state_store` alongside `tools` (#1039).
- **Incident report gate**: `environment-shape` class, `test-isolation` alias, HEAD-scoped check and CI gate (#1008); `docs/INCIDENTS.md` regenerated on lane push and in the merge queue (#1036) so the committed log no longer drifts from main's history (#1029, #1030).
- **Windows-sensitive detector**: covers `tools/init_project.py` (#1033) and runs Windows for added or renamed test files (#997).
- **Subprocess / ASCII gates**: ASCII-only `tools/*.py` ratchet and linux-shape contract matching the native leg (#1014).
- **Secret scan**: `generic_credential_assignment` name class adds CREDENTIAL, CRED, PWD, BEARER (#1025).
- **G13 / CI**: any-parent merge drop detected; REMOVED only for non-merge deletes (#1017); required check must render exactly and matrix suffixes must be matrix values (#1018); `verify_gates_wired` classifies documented gate tokens (#1015).
- **Test isolation races**: detached git maintenance no longer races the `test_verify_test_suite_count_prepush` teardown (#1041); `sys.modules` restored after every del-and-reimport (#1022); UI test servers bind port 0 with a pinned tracker state root (#1023); incident gate tests fail loudly instead of skipping (#1031); watchdog test uses a reaped pid (#1038); `init_project` worktree test discriminates resolved values (#1019).
- **Other**: merge-train origin writes gated and pushed branches cleaned up on failure (#1013); `ingest_task_events` quarantines glued torn lines instead of wedging (#1016); box-wide halt sentinel honored from any checkout and fail-closed on halt-check errors (#957); claim-read errors fail closed (#990); `auto_merge` scoped verdict and bench API runner honor the offline seam and require `--confirm-spend` (#995); baseline `--json` protocol answers the portability ratchet only, 69s to 1s (#1024).

### Added
- **Pre-push G6 subprocess ratchet**: the pre-push hook runs the G6 subprocess ratchet exactly as `ci.yml` does (#1037).
- **Linux-shape native leg** runs Node and Shell suites through the isolation tripwire (#1010).
- **Tripwire coverage**: `test_isolation_tripwire` armed around `test:py` and the CI Python shards (#974).

### Changed
- **Task-event ingest and boot brief**: `ingest_task_events.py --status` reports freshness read-only; the boot brief runs one bounded ingest before projecting; the watchdog logs a missing python interpreter as ERROR (#1057).
- **Lane contract**: `LANE-CONTRACT.md` puts domain docs always in scope and lists the push gates (#1046).
- **Test isolation tripwire**: attributes tripwire changes to git deploys and live writers (#1051).
- **Receipt scrubbing**: receipt matrix parts scrub push and lane-control env so a lane's push-time override cannot turn a test red (#1021).
- **Scoped receipt profile**: pre-push matrix is scoped by default (#932).
- **Config tests**: `ui` config tests scrub config-resolution env in `setUp` (#1007).
- **Docs**: `tools/CLAUDE.md` bullets folded to one line each (#985).

### Security
- **secret_scan**: flags unquoted credential values that contain a dot (#1045).
- **Receipts**: signing secrets are kept out of receipt matrix parts, and receipt emission fails closed when scope cannot be derived (#1047).

**Known gaps**: the `verify-receipt` check is non-required and was red on #1056 through #1058 because the scoped emitter covers fewer shards than the verifier requires; receipt coverage is tracked for 0.10.1.

## [0.9.2] - 2026-10-14

Patch release: a fail-closed hardening sweep from the round-1 audit. Fixes span the
state layer, secret scanning, merge automation (MERGED-state verification), CI aggregation,
PR sweep, and the hooks/pre-commit path, plus one new PR-sweep behaviour. 30 PRs merged
since v0.9.1 (2026-10-09).

### Added
- **PR sweep CI retrigger** (#954): armed PRs with zero check runs are retriggered; disarmed after 24h.

### Fixed
- **Security**: `secret_scan` closes F-01 (generic-credential) and F-02 (NUL / UTF-16 / size blind spots) (#971).
- **Merge automation**: `auto_merge` scoped verdict verifies MERGED state per PR (F-03) (#962).
- **PR sweep**: conflicted PRs get `needs-rebase`, never a CI dispatch (#964).
- **State**: one DB path resolver, `state_rebuild` round-trip, MCP reads the instance DB (F-02, F-06) (#953).
- **Driver**: `wave_loop` bounded test/diff exec and `multi_dispatch` claim keyspace (F-03, F-04) (#952).
- **CI**: windows aggregator anchors the docs-only regex and fails closed (F-01, F-02) (#958); accepts a deliberate docs-only skip, unblocking main (#944).
- **Incident classification**: fail-closed via commit trailer (#960); deterministic ordering for multi-line commit bodies (#946).
- **Init**: adopter traps F-09 (dash in a fresh repo) and F-10 (`state/` not git-ignored) (#963).
- **Hooks**: pre-commit dispatch-lint keys on exit code and is installed (#968).
- **Tools**: `state_md_verifier` claim precision, ref-shaped branch claims, origin tags, hermetic tag test (#943); ASCII-safe output and STATE/BUILDLOG drift guardrail, fail closed (#941).
- **Lint and gates**: wave preset `testCmd` lint skips shell builtins (F-11) (#950); G13 nested and re-indented defs survive `pr_symbol_survival_check` (advisory) (#947).
- **Bench**: unit tests can never reach the paid live API (#949).
- **Tests**: serve, tracker, and instance tests isolated from the live state root env (#966).

### Chore
- **Receipts**: box signing key and verifier keyring, CRLF-invariant `key_id` (#965); push-time receipt emission verified on the Mattt box (#972).
- **Docs**: Aesop Kernel rebrand, lineage and proper-noun corrections, recency pass (#937, #938, #939); README hooks fail-closed status notice (#940); typo fix (#942); checkpoints (#945, #961).
- **Deps**: minor-and-patch group bump in `/ui/web` (#936).
- **Stats**: scheduled stats refresh (#934).

## [0.9.1] - 2026-10-09

Hotfix release centered on hooks. Ships two new adopter-facing Claude Code hooks, plus 40
PRs merged since v0.9.0 (2026-10-06): receipt spool/flush durability, pre-push gate
hardening, and Windows/CRLF correctness fixes.

### Added
- **`hooks/claude/no-heredoc-file-authoring.mjs`**: PreToolUse hook (matcher `Bash`) that
  denies authoring file content through any shell heredoc form, including the
  interpreter-piped forms (`python - <<PY`, `node <<JS`, `sh <<SH`) that kept failing
  silently on quoting. Escape hatch `[[ALLOW-HEREDOC-WRITE]]`, logged, never silent.
- **`hooks/claude/no-scrollback-as-record.mjs`**: PreToolUse hook (matcher
  `Bash|Read|Grep|Glob`) that denies reading session transcripts
  (`~/.claude/projects/**/*.jsonl`) as if they were the system of record — the durable
  record is STATE.md/BUILDLOG.md/MEMORY.md/git/artifacts; the `memory/` subtree stays
  readable. Escape hatch `[[ALLOW-TRANSCRIPT-READ]]`, logged, never silent.
- **Receipts**: `receipt_agreement.py` measures local-receipt vs. hosted-CI agreement
  (#911); `verify_receipt` registered in `gate_inventory` (#910); receipt schema
  versioning (#909); receipts now spool at pre-push and flush once the commit sha exists
  on GitHub, via the pre-push hook and `pr_sweep.py` (#923).
- **Gates**: `pr_footprint_gate` fails oversized or fixture-polluted PRs (#922); a pyflakes
  unused-import/variable ratchet (G15) runs before push, fail-open when the tool is absent
  (#890, #929).

### Fixed
- **Receipts**: signing-key path resolution falls back to the default key path before
  warning instead of failing silently (#913, #916); matrix isolation via a detached
  worktree with scrubbed `GIT_*` env vars so matrix parts can't commit into a lane's repo
  (#924); the spool now lives outside the worktree so it survives lane cleanup (#931);
  spool paths are compared by identity so Windows 8.3 short paths match their long-form
  counterparts (#933).
- **Windows / CRLF correctness**: `--check` modes are read-only and EOL-normalized,
  closing a false-stale report under Windows CRLF line endings (#925);
  `generated_push_gate` compares generated artifacts through git EOL normalization
  instead of tripping on autocrlf (#918), restored after a regression (#928); dry pre-push
  range checks run in a detached throwaway worktree and never move the caller's HEAD
  (#892), and verify generated paths the same way the real hook does (#887);
  `wave_manifest_lint` resolves the `testCmd` binary past shell negation and env
  assignments (#893); commit-lint hook-path isolation fixed (#919); test fixtures (gantt,
  the rs3 wave-loop, packaging-portability) no longer leak or depend on ambient git
  identity or timing budgets (#894, #897, #901, #904).
- **Guards**: `generated_push_gate` compares generator output to the pushed tree, not just
  the touched paths (#896); `tools/INDEX.md`'s push gate regenerates rather than unions
  (#882); `merge_queue` refuses to mint `integrate/batch-*` branches outside the dedicated
  queue checkout (#899); `backup-fleet.sh` no longer derives `CONDUCTOR_ROOT` for a
  non-canonical `AESOP_ROOT` (#898).

## [0.9.0] - 2026-10-06

103 pull requests merged since v0.8.0 (2026-09-11). The release theme is event-driven
machinery: state is appended as events and projected (never patched), the merge actor
no longer depends on a live session, and every rule that mattered in this cycle became
a gate that fails closed.

### Event-driven architecture
- **Event-sourced state_store fixes**: a duplicate `item_created` no longer overwrites a
  later `item_updated` in the tracker fold (#845); `tracker_guard --enforce` closes zombie
  items through the WriteAPI as events, so replays no longer resurrect them (#847).
- **Session-independent merge actor**: GitHub native auto-merge is armed at PR-open time
  and `tools/pr_sweep.py` sweeps stragglers without a resident session (#874); `auto_merge.py`
  is fail-closed PR-scoped (#811) and reads the generated-path registry instead of a
  hard-coded copy (#758); the merge train honours the halt kill-switch (#777) and daemon
  halt detection uses `halt.py` as the single source of truth (#773).
- **Bounded bisect for red batches**: eviction-first red handling with culprit isolation
  in the merge queue (#745).
- **Generated-paths registry + typed JSON merge driver**: kills the contended-file class
  (#711); union merge driver for `tools/INDEX.md` (#841); generated artifacts self-heal
  after clean-merge drift (#830).
- **Watchdog heartbeat** is written to `CONDUCTOR_ROOT` (the monitor path) (#877).

### Receipts
- **Receipt gate increments 1-3**: `emit_receipt.py`, `verify_receipt.py`,
  `receipt_common.py`, Ed25519 public key, and a non-required `verify-receipt` Action
  (#854); the Action is neutral, not FAILURE, when no receipt is present (#862).
- **Humanize toolchain**: `humanize_lint.py` (#822), `humanize_ledger.py` append-only
  ledger (#821), `humanize_voice.py` voice profiler (#820); ledger attribution and
  `split_sentences` initials fix (#823).
- **arXiv manuscript**: "The Receipts Loop" draft with dated provenance (#824).

### Gates & guards
- **G13 PR symbol survival** catches conflict-resolution symbol loss (#865).
- **G14 conflict-marker detection** gate, from the PR #834 incident (#870).
- **linux_shape**: shell/Node suites run under WSL before push to catch platform-specific
  failures; skips cleanly when WSL is absent unless `AESOP_REQUIRE_LINUX_SHAPE=1` (#872).
- **new_gate_check.py** runs the whole new-gate checklist in one command, and
  `gate_stub_list.py` derives the pre-push TTY-fixture stub list from the real `check_*`
  functions (#883).
- **node_harness_wiring_check.py**: every Node-suite invocation site must load
  `tests/helpers/isolated-env.mjs`; fixes the unwired `main-full.yml` step (#869).
- **main-full validity + actionlint**: `main-full.yml` rejected by GitHub since #850 is
  fixed and workflow schema semantics are linted (#855).
- **Isolation tripwire**: Python harness isolated from the real git remote and GitHub
  (#837); remote-refs tripwire scoped to attributed verdicts (#840); shell tests isolated
  from the live fleet-state directory (#856); daemon-file validity checks instead of hashes (#857);
  hardcoded paths removed via resolver (#863); scheduled-task tripwire snapshots
  definitions, not run-state (#867).
- **Test isolation**: test-isolation tripwire + harness-level HOME isolation, fail closed
  (#831); `isolated-env.mjs` wired into every Node test invocation (#864); context-pack
  cwd leak from a `tearDown os.chdir("/")` fixed (#848).
- **dispatch_lint**: lint bugs fixed and gate wired to CI (#861); never scans documentation
  as a dispatch template (#866); no longer contradicts the native-auto-merge lane contract
  (#871).
- **GAP series (gates that were defined but not firing)**: lint-evasion detector for
  concat-obfuscated gate tokens (#700); scheduled-task cadence vs SLA (#701) wired into
  `power_selftest` (#833); runtime lane-liveness + fail-closed monitor stall signal (#704);
  hook-tool existence manifest + required-checks drift gate (#705); `--check` modes must
  be read-only meta-gate (#706); status-bucket fail-open lint + crossos_drift fix (#707);
  exhaustive gate inventory, every gate tool must have an invoker (#709); claudemd cap
  checks the merge union (#710); four orphaned gate tools wired into CI (#712);
  `ci_gate_runability` verdicts location-independent (#726); silently-skipped toolchain
  health check revived + sibling-import violations fixed (#756); suite count ignores
  unmerged-stage duplicates (#759); scanner selftest fails closed, never `scanner:None`
  (#834); dead-baseline liveness check (#844).
- **Repo-integrity gates**: G8 git repository integrity check (#806); `gen_tool_index.py
  --check` wired into pre-push and CI (#807); STATE.md freshness gate at >50 commits lag
  (#809); pre-push range computed against `origin/main` for new branches (#860).
- **Standing lane contract**: `LANE-CONTRACT.md` authored (#810) and extended with
  PID-scoped process kills, dirty-PR recovery and claims-need-proof rules (#881).

### CI throughput
- **Path-gated matrix**: PR head-SHA checkout and Windows path gating (#850).
- **Live suite counts**: counts moved to a generated artifact (#776) and computed live with
  `verify_test_suite_count.py` retargeted (#836); hand-authored table drift in
  `docs/TESTING.md` eliminated (#839); count synced after #806 (#812).
- **Docs-only gate** no longer skip-cascades required checks (#835).
- **Weekly cross-OS drift snapshot** is self-landing (#838).
- **Examples validation workflow** (#805).
- **Stats bot**: scheduled stats refreshes (#801, #849) and the CI/auto-merge trigger fix
  for stats-refresh PRs (#825).

### Multibox
- Inc 0: preflight probe + network-FS guard (#699).
- Inc 4b: `FsClaimLog` durability, skew bounds and GC (#722).
- Inc 5: stale-primary failover + fencing generations (#735).
- Inc 6: simulated-multibox CI harness with a falsifiable no-double-grant proof (#738).
- Inc 7: Phase 0.5 complete -- config, hard preflight gate, docs, MCP and CI wiring (#739).
- Canonical paths wired into leases, guard test de-vacuumed, epoch fencing made real (#754).
- The last 32 literal profile paths removed for multi-box portability (#817).

### CLI / product
- **CI modes** (#859): `ci.mode` config key (`hosted` | `self-hosted-runner` |
  `local-receipt-gate`), `aesop init --ci-mode ... [--self-hosted-labels]`, an
  `aesop doctor` CI-capability table, and `aesop runner install|remove` for self-hosted
  runners; surfaced in docs as shipped (#876).
- **Skills installer**: the skills check fails closed and the installer installs skills
  itself (#784).
- **Ready-to-fork Actions dispatch workflow** template + guide (#747).
- `--help` text is ASCII-only (cp1252 `UnicodeEncodeError` fix) (#829).

### Fixes
- UI drawer stale-state, model-mix math and proof falsifiability (#703).
- `wave_manifest_lint` quoting + strict-mode field path; subprocess-guard hygiene and an
  honest baseline (#721).
- Flaky `test_openai_transport_redirect` in shard 0 (#808).
- Stale `ui/web/dist` rebuilt after the deps bump (#832).
- `test_hook_preflight.py` rewritten to actually execute (#842); `agent_detail_roundtrip`
  re-verified stable under `ci_shard_runner` (#843).
- Git `maintenance.auto` disabled in the check-readonly template fixture (gate escape) (#851).
- Inert-code audit cleanup (#852).
- `status_publish` gist-path tests rebased onto the current API (#853).
- Windows test isolation in `test_ui_acceptance_criteria` (#878); POST body drained in the
  test HTTP handler to stop the `WinError 10053` flake (#879).
- Dependencies: `@playwright/test` 1.63.0 (#814), `undici` 8.11.2 (#819),
  `source-map-js` 1.2.2 (#846).

### Docs
- `CITATION.cff` added with the "The Receipts Loop" preferred citation (#885).
- Post-release 0.8.0 checkpoint (#813) and currency refresh (#826).
- STATE.md reconciled with shipped PRs (#858, #868, #875, #880); stale BUILDLOG follow-ups
  closed (#884).

### Notable changes for operators
- New config key `ci.mode`; new CLI commands `aesop runner install|remove`; new flags
  `aesop init --ci-mode`, `--self-hosted-labels`; `aesop doctor` gains a CI-capability table.
- `npm test` / `npm run test:node` now run under an isolated `HOME` via
  `--import ./tests/helpers/isolated-env.mjs`; a raw `node --test` invocation fails the
  tripwire by design.
- The pre-push hook gained conflict-marker, symbol-survival and linux_shape (WSL) checks;
  set `AESOP_REQUIRE_LINUX_SHAPE=1` to make a missing WSL a hard failure.
- Lanes arm GitHub native auto-merge at PR-open; the session merge queue is no longer the
  merge actor.

## [0.8.0] - 2026-09-11

### Changed

- **Relicensed to PolyForm Noncommercial 1.0.0.** Per owner directive (Matt Culliton, sole copyright holder), Aesop moves from MIT to the PolyForm Noncommercial License 1.0.0: free for personal, research, and noncommercial use; commercial use requires a separate agreement. Versions 0.7.0 and earlier remain available under MIT — the relicense is not retroactive (#799).

### Added

#### Merge-pipeline & queue hardening
- **Merge-queue advancer daemon**: deterministic 5-minute actor replaced ad-hoc pulse CI; restores batch construction under contention, recognizes existing batches (no duplication), enforces that base is default branch (#713, #761).
- **Merge-pipeline telemetry**: quantifies contention surface; stacked-PR chains + landed-content close guard debottleneck B1 integration pathways (#692, #693).
- **Q0 concurrency gate**: Fixed inversion that could report CANCELLED falsely; gates now fail-closed on signal-kill (#725, #695).
- **Merge-queue discipline**: Refuse PRs whose base is not default branch; atomic lock + kill switch restored (#761, #753).

#### Multibox coordination MVP (durable identity, lease-by-append claims)
- **Durable instance identity + epoch fencing**: Host-independent canonical paths, atomic dispatch claims seam, identity-epoch corruption guard (#686, #685, #749).
- **Shared-FS lease backend**: FsClaimLog append-only over shared filesystems enables multi-machine orchestration without consensus. Design documented (#697, #687).

#### Guardrail hardenings
- **G5 import-check**: Now actually evaluates pushed range instead of vacuous pass (#760).
- **Silent-job detector**: Identifies defined-but-never-executed CI jobs (#698).
- **Tool-index registration**: INDEX.md registered as generated path, counted in CLAUDE.md sync gate (#751, #752, #757).
- **Encoding crash fix**: em-dash output no longer crashes merge-queue logging; timeout/worktree failure containment hardened (#764, #753).

#### Skills-loader & init-project fail-closed
- **Init-project secret-scan provisioning**: Copies secret_scan.py, hook fails closed on missing script (#769).
- **Cost-ceiling gate**: `--check` now read-only, prevents accidental header creation (#717).
- **Test-suite count gate**: Rejects vacuous zero-file state, detects duplicated assertions (#674, #679).

#### CI repair & observability
- **Red-workflow fixes**: Repaired two scheduled workflows on main (#787).
- **Weekly drift-snapshot**: Now publishes via rolling PR instead of protected-branch push (#790).
- **Stats-refresh job**: Fixed job, restored visibility (#716).

#### Docs & examples
- **Multibox design documented** (#687).
- **Micro-kernel formalization**: syscall table, hypothesis summary (#681).
- **First-wave replay kit**: verified baseline for adoption (#682, #702).
- **RELEASE-NOTES/README honesty pass**: Historical counts restored, 0.7.2 delta verified, hiring claims audit-backed (#696, #688, #678).

#### Performance & UX
- **Snapshot/tail-replay optimization**: Wired into hot paths (#768).
- **Cost trend forecast**: Persistent drawer with ceiling projection (#691).

#### Complexity reductions
- **Merge-queue daemon**: Replaced pulse CI; deterministic actor instead of polling.
- **Tool INDEX**: Extracted into generated INDEX.md, collapses merge-contention surface.

#### Integration batches
- **2026-08-03 integration batch**: Test-discovery validator, multibox Inc 1–3, docs sync, design formalization (#690).

### Known limitations

- `test_openai_transport_redirect` remains flaky in shard 0; no characterization yet.
- `test_hook_preflight` is wired but does not execute; full rewrite needed to fix `tmp_path` NameError and add coverage.
- `test_agent_detail_roundtrip` fix landed (#668); re-verification under ci_shard_runner context still pending.

## [0.7.2] - 2026-07-31

### Fixed

- **`/api/state` served a collector's empty default instead of real data.** The `"data"` CollectorSource seeds `{}` and is mtime-gated, so a quiet collector leaves that default cached. The endpoint only computed a section inline when the cached payload was `None`, and `{}` is not `None` -- so the dashboard's first paint could show an empty data section (watchdog, monitor, repos, events, alerts and messages all missing). An empty section is now treated as not-yet-snapshotted and computed inline (#668).
- Test isolation: `test_agent_detail_roundtrip` called `config.reload()` in `setUp` to pick up fixture paths but restored the environment in `tearDown` without reloading, leaving the config module pointing at a temp directory it then deleted (#668).

## [0.7.1] - 2026-07-31

### Fixed

- **Two fake-green gates.** `state_md_verifier` reported success while extracting ZERO claims -- it had no version-claim pattern at all, so a STATE.md declaring v0.5.0 passed against a repo tagged v0.7.0. `verify_test_suite_count` returned a count of zero instead of erroring when it could not read git (#638, #661).
- **62 subprocess calls decoded output with the platform default** (cp1252 on Windows), corrupting non-ASCII tool output. All now pass explicit `encoding='utf-8'` (#636).
- **Test pollution.** A test mutated the committed fixture `first-wave-report.json` on every run (#643); another wrote a fixture epoch into LIVE fleet heartbeats, which masked a real 10-hour daemon outage (#645).
- `tooling_panel` treated a findings-exit (1) as tool failure, hiding 1,232 dead-code findings and breaking import-cycle and encoding reporting in the UI (#647).
- Cost view rendered backend failure as "still loading"; chart SVGs gained accessible names (#648).
- Bare `except:` clauses and unencoded file opens in `bench/` (#651).
- Merge train crashed with `UnicodeEncodeError` on PR titles containing U+FEFF (#654).
- Live-API test now skips on a missing or rejected credential instead of failing CI and red-flagging unrelated PRs (#666).
- **The portability gate was never reaching a verdict.** The State API lint step failed first and short-circuited it, so hardcoded personal paths rode into the remote-access features unnoticed. With the lint step fixed the gate ran and reported 9 new violations, all real (#667).
- `remote_inbox` hardcoded one GitHub handle as both the polled repository and the sole authorized commenter, so the tool worked for exactly one person (#667).
- `verify_author` now **fails closed**: an owner that cannot be resolved is a rejection, never a widening of who may issue remote commands (#667).
- `ci_shard_runner` counted a deliberate module-level `unittest.SkipTest` as an import failure and failed the whole shard; `SkipTest` subclasses `Exception`, so the blanket handler swallowed it (#667).
- Windows test cleanup no longer fails on `EBUSY` when a scaffolded child process still holds a directory handle (#667).

### Changed

- **Test-suite count is DERIVED at check time** rather than stored in `tests/CLAUDE.md`. The stored literal made parallel branches structurally unable to agree: N branches adding tests produced N conflicting numbers, and every merge re-broke the rest (#661).
- Complexity reductions, all radon-verified: `_run_wave_inner` **F(141) -> C(13)** (#637), `run_wave_scheduler` **F(82) -> C(15)** (#664), SSE collector loop **F(43) -> B(6)** (#658), tracker reconciliation **E(39) -> C(19)** (#662), `do_GET` **D(30) -> A(2)** with all 27 routes preserved (#663).
- Browser proofs consolidated onto the existing `playwright_common` helpers; 8 of 10 had independently reinvented them (#652).
- Four hand-rolled `gh`/`git` subprocess wrappers unified -- **5 scripts that had no subprocess timeout now have one** (#655).
- Python dependencies pinned to exact/compatible-release; `package.json` deliberately left on caret ranges as a published package (#650).
- **New configuration.** Fleet state and remote-command identity are no longer assumed from a home-directory layout: `AESOP_FLEET_STATE_DIR` points at wherever a deployment's daemons write state (defaults to the aesop state root), and `AESOP_REMOTE_REPO` (`owner/name`) plus `AESOP_REMOTE_OWNER` control the remote inbox, falling back to the `gh`-resolved remote. Heartbeat freshness now goes through `health_checks`, which fails closed on an unreadable heartbeat rather than reporting a fleet it could not verify (#667).

### Added

- `requirements.txt` / `requirements-dev.txt` (#631).
- `aesop` CLI dispatch table: 10 namespaces, 53 verbs. Strictly additive -- hooks and CI keep their direct script paths (#653).
- `toolchain_health` gate detecting broken binaries and stale heartbeats (#641); `hook_preflight` verifying hook interpreters actually execute (#642); `sibling_import_check` guard (#660).
- `docs/GATES-FIRED.md` -- which guardrails have actually fired, with commit citations, and an honest count of seven fail-open gates (#665).
- Remote command inbox and status publisher for off-machine observability (#649, #656).

### Known limitations

- **The cost kill-switch is inert.** `cost_ceiling` is wired to four abort checkpoints, but `wave_loop` never writes the ledger, so it evaluates zero spend and cannot fire. The efficiency claim is not substantiable from anything currently on disk.
- **Seven pre-push gates fail open** when their tool file is missing. This is a deliberate two-tier design (tool missing skips, tool error blocks), documented in `hooks/pre-push-policy.sh`, and under review because binaries have twice been deleted from a development machine.
- `parse_audit_backlog` remains D(28); `_quarantine_blocked_files` remains D(23).

## [0.7.0] - 2026-07-31

### Added

- **Guardrails**: Fixture-intent manifest validator (#603), dispatch_lint for merge automation enforcement, CLAUDE.md sync gate (G5), workflow model pin linter (G7), git-stash prohibition check (G8), encoding validation (G10), commit message linter, docstring coverage checker, dead code detector, import cycle detector, TODO/FIXME tracker, test coverage gap finder, file size linter, bash_guard_check for exec-guard validation.
- **Tools**: Port-fidelity-check validator, init-project scaffolder, batch auto-merge tool (auto_merge.py), state-query temporal API, cost forecasting for budget runway, tracker reconciliation (zombie detection), wave-history event store analyzer, health subcommand for fleet visibility, dependency graph generator.
- **Dashboard**: Tooling panel for guardrail/tool metrics summary, benchmark results cache and display panel.
- **Core**: Multi-instance orchestration MVP with lease-based SQLite claims; REST API for state-query time-travel.
- **Documentation**: Architecture decision records (ADR-1 through ADR-6), test strategy document, architecture Mermaid diagrams, cost transparency section in README.

### Changed

- **Benchmarks**: Enhanced fake-green detection scoring; corrected cost-honesty HALT check.
- **Auto-merge**: Eliminated shell=True command injection vulnerability.
- **Instance manager**: Consistency fixes for multi-instance coordination.

### Fixed

- Multi-instance coordination: Lease-claim split-brain bug (path normalization), TOCTOU race on atomic check-and-insert, tracker migration marker/completion separation to prevent resurrection of closed items, acceptanceCriteria field preservation on write.
- CI/test hygiene: Fixed workflow actions env vars, added BASH_SOURCE exec guards to all shell scripts, isolated orchestration tests from live orchestrator state, corrected Windows cp1252 encoding in test file opens, fixed race conditions in instance_manager tests.
- CI gates: Removed fail-open continue-on-error from cross-OS drift workflow, verified gate runability on unknown CLI flags, repaired Windows temp-dir exemption that silently disabled a gate.
- Documentation: Fixed cross-file drift, updated domain CLAUDE.md entries, corrected test counts, resolved multi-instance contradictions.
- Guardrail enforcement: Added missing tool entries, corrected dispatch_lint pattern suppression, fixed benchmark fixture state reversion, corrected arithmetic in sum function test.

## [0.6.0] - 2026-07-30

### Added

#### Hiring Roadmap — Credibility Repairs (Wave 2, 15 items)
- **README hero rewrite** (#522): outcome-first lede with git-verified self-build number and crash-only differentiator; moved Gates-That-Fired receipts up; reframed PR/commit counters as dogfooding throughput with caveats.
- **Stats consistency** (#523): fixed 455-vs-269 merged-PR self-contradiction; populated zero-economics block; added internal-consistency test.
- **Named comparison table** (#524): Aesop vs LangGraph/AutoGen/CrewAI/OpenHands/plain Claude Code across state model, recovery, cost, verification, deployment.
- **Demo mode** (#525): `aesop dash --demo` loads a committed fixture snapshot — full dashboard with zero API key, zero wave required.
- **Convergence log + security ledger sample** (#527): dated 5-round audit convergence (52→23→17→5→0) and redacted SECURITY-AUDIT.log excerpt committed as visible receipts.
- **RECEIPTS.md** (#528): per-wave metrics rollup (PRs, CI-tax %, repair rounds, first-try-green) generated by `wave_scorecard.py`.
- **Freshness gate fix** (#529): regenerate stats in CI; corrected README verify instruction to `--regenerate && git diff`.
- **+20pp attribution fix** (#530): credited the repro-test-in-context prompt lever (not the repair loop); kept honest marginal-effect table.
- **Docs reconciliation** (#531): multi-instance contradiction resolved; 1/3-vs-1/5 Haiku cost reconciled; DEMO.md fabricated output replaced; prereq list split into keyless 2-min vs full setup.

#### Hiring Roadmap — Proof Depth (Wave 3, 7 items)
- **Non-Claude backend live recording** (#539): GPT-4o-mini end-to-end through AgentDriver seam with committed JSON report.
- **Architecture diagram** (Mermaid, shipped in #538 docs batch).
- **Crash-only whitepaper** (docs/crash-only-whitepaper.md, shipped in #538).
- **"How I built Aesop with Aesop" narrative** (docs/how-i-built-aesop.md, shipped in #538).
- **Raw A/B cost dataset** (docs/ab-cost-dataset.md, shipped in #538).
- **EventStore connection pooling** (#540): thread-local connection caching via `threading.local()`, `read_since()` tail-replay, snapshot save/read for claims compaction, scoped Postgres claims. `__del__` + context manager safety nets for Windows cleanup.

#### Hiring Roadmap — Reach (Wave 4, 3 items)
- **Hosted dashboard on GitHub Pages** (#543): `tools/build_static_dash.py` builds a self-contained static snapshot with embedded demo data; `.github/workflows/pages.yml` deploys on push to main.
- **Blog posts** (#542): three HN-ready articles in docs/blog/ — crash-only thesis, self-build recursion, benchmark honesty.
- **Interview deep-dive stories** (#544): three technical narratives in docs/interview-stories/ — dead-gate bug, cross-platform process-tree kill, zombie-resurrection gate.

### Changed

- **EventStore API**: `close()` now releases ALL thread-local connections (not just calling thread's); required on Windows. `StateAPI` and `WriteAPI` also expose `close()` and context manager protocol.
- **Stats pipeline**: regenerated after each wave merge for consistency.

### Fixed

- **Windows CI PermissionError** (#540): thread-local SQLite connections held file locks preventing temp-dir cleanup; fixed with `__del__` safety nets and explicit `close()` in all 12 test files.

## [0.5.0] - 2026-07-29

### Added

#### Relicensing & Open Source
- **MIT relicense** (PR #483): Aesop relicensed from PolyForm Strict to MIT, returning to open source. Original rationale (nonprofit research) no longer applies; team consensus favors maximizing adoption pathways for an orchestration harness.

#### Evidence & Observability (Integration PR #482)
- **Wave latency report** (PR #472, shipped in #482): Per-wave execution timeline with phase breakdown (dispatch, execution, merge, verify), per-agent 50th/95th-percentile latencies, and actionable bottleneck identification for runaway phases.
- **Incident-log generator + docs/INCIDENTS.md** (PR #469, shipped in #482): Automated incident chronicle that classifies git commit subjects and bodies; new `docs/INCIDENTS.md` surfaces incidents with root causes and resolutions for fleet operators.
- **Chaos-wave resilience harness** (PR #474, shipped in #482): Optional opt-in test suite that injects failures (worker kill, checkpoint corruption, planted secret, heartbeat stall, forced red test) at dispatch boundaries to verify crash-only recovery and stall detection. Runs as a separate test lane; no impact when disabled.

#### Machinery Hardening
- **Sandboxed-cwd test guards** (PR #473, shipped in #482): Runtime hygiene enforcement — tests run in isolated temp directories with automatic cleanup; `test_test_hygiene.py` validator prevents pollution of repo root and shared git config. Enforced in CI (fail-closed on violations).
- **Dashboard heartbeat-path fix** (PR #477, shipped in #482): Corrected orchestrator heartbeat emission in dashboard SSE stream; stale-detection timeout now fires correctly after 30min inactivity.
- **Adversarial-review-in-loop phase** (PR #479, shipped in #482): New optional audit phase integrates adversarial verification directly into the wave cycle — findings get cross-checked by independent lens before fix dispatch. Gated by `adversarial_review.enabled` and `sample_frac` (default: false).
- **Cross-operator handoff proof + HANDOFF-CERTIFICATE.md** (PR #479, shipped in #482): Crash-only resume demo with structured handoff log and operator transitions; new `HANDOFF-CERTIFICATE.md` documents custody changes for audit trails and multi-team coordination.
- **Dashboard error boundaries** (PR #476, shipped in #482): React error boundaries added to dashboard views; graceful fallback UI on component render failures (no white-screen-of-death).
- **Dashboard AC authoring** (PR #454, shipped in #482): Operators can now add/edit acceptance criteria (AC) directly in the dashboard for open backlog items; authored AC takes precedence over template-derived AC.
- **Append-only lane journal + zombie-resurrection gate** (PR #487): `tracker_guard` tool enforces append-only lane state and fail-closed resurrection of orphaned agents; prevents state divergence across team coordination.
- **/dashboard skill** (PR #486): New orchestration skill for launching and monitoring the web dashboard; idempotent health check, background serve, and optional stop.

#### Quality & Reliability
- **Self_stats fail-closed --check mode** (PR #481): Stats verification (`--check` flag) now reads-only; no tree mutation in CI. Distinct error messages for missing vs unreadable stats.json; only `--regenerate` writes.
- **Cross-OS drift weekly snapshot** (PR #484): Scheduled GitHub Actions workflow (Monday 09:00 UTC, manual dispatch available) measures Windows vs Linux CI outcome divergence over last 20 runs; results committed as `docs/CROSSOS-DRIFT.json` + `docs/CROSSOS-DRIFT.md` for transparency and forensics.
- **Wave-templates CI gate** (PR #488): Pre-commit validation gate for wave manifest templates, wired into the main CI shard; prevents invalid manifest merges.

#### Dashboard Completion
- **Mission-Control dashboard MVP** (PR #489): Status-first HealthHeader with fleet health roll-up, grouped agents panel with per-agent status cards, and wave progress timeline. Honest zero counts on empty fleet (smoke-test safe).

### Changed

- **README & bench positioning** (PR #485, consolidation): Separated honest-benchmarks section from marketing copy; added known-limitations callout (small N=39 held-out, cost-ceiling tied to ledger not live token spend for Claude Code driver, local-first architecture). Verified-shape headline and receipts in bench methodology consolidation.

### Fixed

- **Stats drift gate compliance**: No stats file mutations in `--check` runs; CI stays clean.
- **Cross-OS transparency**: Baseline drift snapshot seeded (Ubuntu 100%, Windows 95%) with per-run divergence tracking for systematic improvement.

### Documentation

- **INCIDENTS.md**: New incident chronicle for fleet operators (weekly summary of crashes, stalls, recovery actions).
- **HANDOFF-CERTIFICATE.md**: Structured handoff audit trail for multi-team custody.
- **CROSSOS-DRIFT.md / CROSSOS-DRIFT.json**: Weekly cross-OS CI outcome report.
- **Positioning, benchmarks, limitations**: PR #485 consolidated bench methodology, honest-limitations callout, verified-shape headline.

### Security & Compliance

- (No new security vulnerabilities fixed; all prior hardening from v0.4.x remains in effect.)

## [0.4.1] - 2026-07-26

### Added (late-merging items — canonical in the v0.4.1 release notes)
- Dashboard cost view: per-wave / per-agent / per-model spend breakdown with expandable model mix (#402)
- `tools/wave_scorecard.py` — wave quality scorecards from ledger telemetry, StateAPI-conformant (#408)
- `tools/wave_manifest_lint.py` — manifest preflight (file-ownership disjointness, prompt sanity); the pre-existing `wave_preflight.py` repo-readiness tool restored intact after a name-collision clobber was caught by its regression tests (#409)
- Honesty reconciliations: judgment-v3 ceiling addendum (39/39 is a sufficiency floor, not tier equivalence — our own pre-declared ceiling rule trips on it), the wave-24 selection-vs-scoring boundary, and the MIT-until-2026-07-17 license-history disclosure (#414)

### Onboarding overhaul
- **Config home-directory expansion** (PR #413): User-set `aesop_root: "~/myfleet"` now expands correctly via `.expanduser()` instead of treating tilde as a literal path.
- **Reproduce graceful degradation** (PR #413): Fresh scaffolds (`.git` present, no `package-lock.json`) detect scaffold mode and run installed-mode verification instead of failing on `npm ci`; clear one-line message on graceful degrade.
- **Scaffolder absolute paths** (PR #413): All NEXT STEPS `cd` commands in CLI output now print absolute resolved paths matching config's stored resolved paths (no relative dirs).
- **Scaffold and doctor fixes** (PR #407): Corrected path handling in scaffolder and doctor, improved validation logic, clearer guidance on remediation.
- **Setup docs field-name sync** (PR #405): Fixed CONFIGURE block field names and added missing Claude Code install steps; docs now match actual config structure.
- **Watchdog smoke-test verdict** (PR #406): New `watchdog --once` exits with explicit PASS/FAIL verdict for CI/doctor integration; clear signal for fleet health checks.

### CI/test hardening
- **PowerShell syntax gate** (PR #401): Pre-commit CI gate validates all `*.ps1` files for correct syntax; prevents shell-script drift on Windows daemon scripts.
- **Workflow_dispatch on main-full** (PR #399): Main CI now accepts manual dispatch trigger for on-demand full-suite runs without waiting for a commit.
- **Self-updating test suite count gate** (PR #403): New `tools/verify_test_suite_count.py` auto-reconciles test counts in `tests/CLAUDE.md`; `--check` mode for CI (fail-closed on drift), `--fix` mode for lanes. Eliminates merge blocks from concurrent test additions.
- **Frontier-slice test depollution** (PR #400): Frontier-slice benchmark output now writes to gitignored temp location instead of polluting repo; clean CI artifacts.
- **Git-identity isolation + runtime tripwire** (PR #412): Fixed root cause of Test User ghost commits — 6 test files used shell fallthrough causing silent git config writes to shared `.git/config`. Now using direct `spawn('git', …, {cwd})` with no shell; runtime tripwire in `test_test_hygiene.py` fails suite if repo identity mutates during test run.

### Honesty / stats
- **Stats truth-sync + verify tool** (PR #411): Fixed stale v0.1.0 stats in stats.json; new `scripts/verify-stats.sh` documents single-stats-source wrapper (`self_stats --check/--regenerate`); ancestor principles named (Temporal, Candea & Fox crash-only, Erlang/OTP, K8s reconciliation).
- **Self_stats squash-merge fix** (PR #398): Merged PR count now authoritative from GitHub API (387, up from undercounted 268). Git fallback for offline use handles both merge-commit and squash-merge styles; deduplicates on PR number.

### Bench
- **gpt-4o-mini worker seat dogfood** (PR #404): Benchmark expands with gpt-4o-mini seated as worker model; includes real context-tip item-9 discrimination and co-model A/B measurement.

## [0.4.0] - 2026-07-25

### Added
- **Two-seat unified config** (HS-1): New `seats` configuration block allows swapping both worker AND orchestrator models from a single config block — eliminates split configuration and enables model experimentation without code changes. No-op default: existing installations remain unchanged (install-time safety).
- **Live orchestrator-seat swap** (HS-2): Added `final_catch` gate in the wave loop with block/quarantine + crash-only degradation — orchestrator model can be swapped mid-flight without restarting the entire fleet. Failure path quarantines the wave and logs the incident.
- **Microkernel architecture guide** (HS-3): New `docs/MICROKERNEL.md` explains the proof-of-concept model-swap seam, multi-model verification bounds, and a 60-second "swap a seat's model" quickstart for adopters.
- **Scaffold completeness** (`npx aesop init`): driver/ directory now scaffolds on first run (was omitted, breaking adopter first-run experience). Added --force idempotent re-scaffold and child process timeout protection.

### Security / Hardening
- **IPv6 SSRF + DNS-resolution validation**: Requests to orchestrator's `base_url` now validate against IPv6 loopback and route-local semantics; DNS resolution blocked for external hostnames; `is_local` pinned to loopback only.
- **API key environment variable allowlist** (primary enforcement): `api_key_env` rejects obvious secret patterns (AWS_SECRET, AZURE_KEY, etc.) and logs a loud NOTICE for non-standard names; fail-closed on read errors.
- **Worker model field validation**: `worker.model` config field no longer silently ignored if orchestrator uses a non-Claude driver; now validated at load time.
- **Wave execution timeouts**: Added `run_command` timeouts to prevent indefinite wave hangs on subprocess failures; child processes now respect explicit timeout boundaries (no more wave-level hard stops).
- **CI merge-wait fail-closed**: `ci_merge_wait` gate now exits with explicit failure codes (not silent pass) on timeout or missing CI status, preventing accidental merges of untested code.
- **Windows CI shard concurrency cap**: Reduced `max-parallel` for Windows runner to cut container contention flakes; Windows shard now stable on standard GitHub Actions.
- **Path redaction completeness** (bench tooling): Bench results and logs redact full paths before reporting; `is_local` validation prevents accidental leakage of internal network topology.
- **JSON-boundary fail-open holes patched**: Orchestrator/driver seam now validates JSON boundaries at worker<->orchestrator message crossings; malformed messages fail-closed (not skipped).

### Fixed
- **`npx aesop init` driver scaffolding**: Adopters running init on a fresh repo now get a complete driver/ directory tree; was silently omitting driver/, causing "module not found" on first wave.
- **Scaffold idempotency + child timeouts**: Re-running init --force no longer corrupts existing templates; child scaffold processes timeout cleanly instead of hanging.
- **Gate incumbent-validation**: Pre-gate validation of model incumbent (before swap attempt) catches incompatibilities early and logs them for forensics.

## [0.3.2] - 2026-07-23

### Fixed
- **Windows daemons no longer flash a console window**: ad-hoc Scheduled Tasks launched `bash.exe` with Interactive logon, popping a visible console every watchdog interval (5 min). New `daemons/install-tasks.ps1` registers the watchdog/monitor tasks through a hidden `wscript` launcher (`daemons/run-hidden.vbs`) — same cadence, zero window flash.

### Added
- `daemons/install-tasks.ps1` — idempotent Windows task installer (install/uninstall/dry-run, configurable commands + intervals); shipped in the npm package.

## [0.3.1] - 2026-07-22 - Waves 28-31

### Added
- **Non-Claude core proof (release gate 1)**: a Codex-backed worker (gpt-4o-mini via AgentDriver) built, verified, and shipped a full wave increment end to end (PR #325); JSON-schema-capable model gate with `allow_unverified_models` escape.
- **Wave scheduler + gate-1 kit** (wave-28): dispatch prioritization plus the proof harness used for the multi-model gate.
- **WriteAPI seam + OCC** (wave-29): mutation-gate write layer with optimistic concurrency control for state updates.
- **Cost window unification + analytics panel** (wave-30): unified cost-tracking window with dashboard burn-rate and per-model spend views.
- **Parallel local test battery** (`tools/test_battery.py`): runs the 4-harness union (python/node/shell/ui) concurrently with per-harness logs and enforced timeouts; ~5.4 min vs ~10 min serial, now the standard local gate.
- **Frontier external-benchmark slice** (wave-31): spend-capped external grading slice for the held-out benchmark.
- **Stall recovery + preflight backlog flags** (wave-31): recovery heuristics and preflight validation that rejects malformed backlog items before dispatch.

### Fixed
- **Windows CI green and release-blocking**: `eod_sweep` repo-list split on `:` ate drive letters (silent vacuous SAFE) — now `os.pathsep` with fail-closed missing-repo findings; `stall_check` path containment resolves 8.3 short paths on both sides; per-harness timeout now kills the process tree.
- **Refinement-loop convergence (release gate 2)**: 4 full audit rounds, ~30 verified defects fixed, ~10 findings refuted on adversarial verification, final round clean.
- **Test-fixture git-identity isolation**: the pre-push hook self-test wrote `git config user.name` unscoped on every shell-suite run — now scoped inside its fixture; added a writes-only identity-hygiene scanner, self-guarding fixtures, and a README canary in the regression lens.

### Security
- `secret_scan`: narrow reviewed exemption (`ALLOWED-REDACTION-SOURCE`) for the redaction-regex source fixture — single pattern, single file, always reported, never silent.
- Pre-push gate runs **main's** scanner so a branch cannot weaken its own gate.

## [0.2.0] - 2026-07-21

Minor release shipping multi-model orchestration portability and adaptive verification safety.

### Added
- **AgentDriver Phase 1-3 shipping** (wave-32+): Complete multi-model driver abstraction with three production drivers — Claude Code reference adapter, OpenAI-compatible backend (Ollama, OpenRouter, etc.), and Phase 3 wave bridge enabling any backend to drive coding tasks end-to-end with verified-honest verification tiers.
- **Multi-instance identity & coordination** (wave-32): Instance ID tagging (hostname:pid:nonce) and lease-by-append claims enable multi-writer coordination without collisions (fail-closed). Foundation for team-scale Aesop.
- **Honest verification-tier wiring** (wave-32): Weaker backends automatically trigger higher verification (tier 2→tier 4) — no code changes required; orchestrator transparently adapts rigor based on driver capabilities.
- **OpenAI-compatible backend configuration** (wave-32): `aesop.config.json` backend section configures model, base_url, and API key for local Ollama or OpenRouter inference.
- **Cost-ceiling enforcement** (wave-32): Per-wave spend ceiling enforced at dispatch time; blocks work if budget exceeded.
- **Transcript-sampled benchmark Phase 1** (wave-32): Infrastructure to extract coding tasks from real Claude Code session transcripts, enabling dynamic benchmark growth beyond hand-written examples.
- **Backend config & role resolution** (wave-32): `backend_config.py` for per-deployment model mappings (worker/setup/verify roles) without orchestrator changes.
- **Accuracy harness Phase 1** (wave-27): Offline + live benchmark infrastructure; live run measured gpt-4o-mini 32/32 composite on 2026-07-22 (`bench/results/accuracy-live-2026-07-22.json`).
- **Cost projection tool** (wave-27): Burn-rate tracking with 70/90-percentile alerting for proactive spend monitoring.
- **StateAPI read facade** (wave-27): ReadAPI layer delegates to existing parsers (tracker snapshot, orchestrator status, heartbeat via `tools/common`, ledger via `tools/fleet_ledger`); read-only, no logic fork.
- **Cross-repo portability Phase 1** (wave-27): Per-repo aesop.config.json and initialization enables multi-repo orchestration with unified state backend.
- **aesop reproduce subcommand** (wave-27): Re-run completed wave items end-to-end from transcript (debugging, verification, metrics).
- **PORTING guide** (wave-27): Comprehensive docs/PORTING.md for adopters integrating Aesop into existing codebases.
- **Windows CI job** (wave-27): Non-required but validated GitHub Actions workflow for Windows build parity.
- **Transcript-sampled benchmark N=150** (wave-27): Expanded dynamic benchmark sourced from real Claude Code transcripts; N=150 curated task extracts.

### Changed
- **Verification policy transparent** (wave-32): Verification tiers now driven by `AgentDriver.probe_capabilities()` — config-free, capability-driven safety.

### Fixed
- **Authorization header cross-origin stripping** (PR #221): Blocks Authorization headers on cross-origin redirects to prevent credential leakage; security hardening for urllib transport.
- **Secret-scan fail-closed on read errors** (PR #226): `secret_scan.py` now fails CLOSED when unable to read files or git data, blocking pushes instead of silently passing; P1 security.
- **Driver subsystem in npm package** (PR #220): Multi-model AgentDriver backend abstraction now ships in the npm package, enabling production use of alternative backends.
- **CI/publish Node version parity** (PR #225): Unified Node.js version across CI and npm publish workflows for reproducible builds.
- **Adversarial-review safety fixes** (wave-32): Multiple orchestration loop hardening fixes identified and validated by external review (agent-grading-agent risks eliminated).

### Security & Hardening (Post-Release Fixes)

Critical hardening round integrated after 0.2.0 release-artifact preparation (fe6bb04, 2026-07-21):

**AI & Prompt Security:**
- **Codex prompt-injection hardening** (fix/codex-prompt-injection): JSON-wrapped framing prevents prompt injection in orchestration context; multi-layer escaping for task/dispatch boundaries (P1 AI-security).
- **Codex frame integrity** (fix/codex-frame-integrity): SHA-256 digest + retry nudge for frame integrity verification across API boundaries; prevents frame corruption from in-flight mutations.
- **Codex path containment** (fix/codex-driver-path-containment): Cross-platform path normalization (Windows: `resolve()` + `commonpath()`, Unix: realpath) blocks directory traversal in task file operations (P2 security).
- **Codex escape-accounting** (fix/codex-prompt-injection): Measure `max_owned_bytes` post-escape to detect prompt-injection breakout payloads (P1 AI-security).

**System & Daemon Hardening:**
- **Daemon fail-closed on lock errors** (fix/daemons-lock-portability): Pre-push and coordination daemons now fail CLOSED on file-write errors, lock-acquisition timeout, or heartbeat stalls; prevents silently-skipped enforcements. CONDUCTOR_ROOT portability (Windows/Unix path handling).

**Data & Audit Security:**
- **Audit log JSON escaping** (fix/audit-log-repo-escape): Escape `repo_name` and payload fields in audit-log JSON emits to prevent injection attacks on durable audit trail (P1 security).
- **Audit-tail verdict fix** (fix/audit-tail-verdict): Correct column index in wave_audit_tail.py verdict parsing and add validation whitelist to prevent misclassified wave outcomes.

**Transcript & Observability Hardening:**
- **Redaction-proof transcript digest** (verify_ui_trio.py): Single-source redaction patterns (`transcript_digest.py`) ensure sensitive data (API keys, internal tokens, paths) are consistently masked across all observability exports — dashboard, audit, and external integrations.

**Pre-Push & CI Hardening:**
- **Pre-push delete-refspec hardening** (fix/prepush-delete-refspecs): Enforce branch-protection policy on force-delete and fast-forward-only mutations; prevent refspec conflicts from stalling the merge train.
- **Empty-stdin handling** (fix/prepush-delete-refspecs): Guard pre-push hook against stalled CI merge-wait (empty stdin → timeout → fail-closed block).
- **Cost-ceiling fail-closed** (fix/cost_ceiling): Per-wave spend ceiling now enforced at dispatch time; fails CLOSED on file/git read errors. **Caveat:** Enforced at every dispatch gate on ALL backends: drivers reporting live token spend are metered directly; drivers that cannot observe per-instance spend (the Claude Code reference driver, by honest contract) return None and the ceiling reads the outcomes ledger itself with proper period windowing.

### Documentation
- **Multi-model configuration guide** (wave-32): docs/INSTALL.md now includes "Using Non-Claude Backends" section with Ollama example, verification-tier table, and troubleshooting.
- **Driver domain map complete** (wave-32): driver/CLAUDE.md now lists all Files (openai_compatible_driver.py, backend_config.py) with descriptions for one-file-per-domain rule.
- **State_store coordination modules** (wave-32): state_store/CLAUDE.md Module Layout now includes coordination.py and identity.py.

## [0.1.1] - 2026-07-17

Patch release with first-hour adopter fixes, orchestration performance improvements, and observability enhancements. Targets users deploying 0.1.0 to production and the fleet during active wave execution.

### Adopter / First-hour Fixes
- **Git init + --no-git scaffold flag** (wave-rc6): New `--no-git` scaffolder option for adopters integrating into existing repos without re-initializing version control.
- **Port conflict detection** (wave-rc6): CLI and doctor now detect and report port-binding conflicts before dashboard startup; helpful error messages with conflict resolution steps.
- **Next-steps ordering** (wave-rc5): Orchestration template ordering fixed so next-steps appear after state blocks, improving readability for first runs.
- **Aesop doctor subcommand** (wave-rc4): New preflight check validates configuration, hooks, state store health, and port availability before wave startup.
- **Executable bits in tarball** (wave-rc4): Vendored dispatch template + scripts now ship with correct execution bits set (CLI was inventing a standalone validator; real one now included).

### Orchestration / Performance
- **Wave-dispatch template latency** (wave-rc5): Targeted performance repairs — self-check parallelization, postBuild hooks, multi-testCmd batching for faster feedback cycles.
- **Wave preflight validator** (wave-rc5): New structural validation before dispatch prevents malformed config from blocking the build.
- **CI merge-wait fail-closed** (wave-rc3): `ci_merge_wait` timeout now blocks dispatch (fail-closed) instead of silently passing; prevents merging while CI is still running.

### Observability / Instrumentation
- **OUTCOMES-LEDGER producer** (wave-rc5): Append-wave ledger tracks per-wave execution outcomes (dispatch time, wave duration, merge timing) for fleet analytics.
- **CI workflow linter** (wave-rc5): New `tools/ci_workflow_lint.py` statically validates GitHub Actions YAML (npm-ci lockfile presence, every package.json test script is invoked, file references resolve) — catches the green-means-never-ran class.
- **Failure drilldown** (wave-rc3): Enhanced error reporting in dashboard drill-down view — inspect failure reasons, cost metrics, and agent transcript timestamps per-incident.
- **Cost-economics dashboard** (wave-rc4): Wave-level cost analytics with model breakdown, per-day bar chart (pure SVG), verdict scorecard (success/failure/hung rates), pricing estimates from config.
- **MCP cost tools** (wave-rc3): New read-only MCP cost-ledger and cost-ceiling tools expose spend tracking for external Claude integrations.
- **Transcript digest + claudemd_lint** (wave-rc6-obs): New tools/artifact for post-wave transcript summarization and CLAUDE.md scope linting (3-line max per section, enforcement on drift).

### Security & Reliability
- **Gitignore-respecting secret scan** (wave-rc5): `secret_scan.py` now respects `.gitignore` patterns; skips ephemeral runtime files (state/, .env files, node_modules traces) to reduce false positives and scan time.
- **Aesop fleet CLI** (wave-rc3): New `aesop fleet` subcommand suite for production fleet inspection (list agents, query costs, export telemetry).

### Documentation & Portability
- **ANY-REPO portability** (wave-rc4): Aesop now scaffolds into any existing Node/Python repo; setup guides, CONTRIBUTING.md, GitHub issue templates (SECURITY.md, CODE_OF_CONDUCT) included.
- **Domain CLAUDE.md minification** (wave-rc6): All domain-specific documentation scoped to one file per Haiku task; root CLAUDE.md now a pure map for faster load and maintenance.
- **CONTRIBUTING guide** (wave-rc6): Contributor workflow, test running, release process, branching discipline documented with examples.

### Tests
- **Full gate green** (all waves): npm run test:py && test:node + all shell suites + secret-scan pass without signature warnings.

## [0.1.0] - 2026-07-17

First stable release. This is the graduation of `0.1.0-rc.1` to a stable version with the
same feature set — no code changes beyond the version/documentation promotion. It publishes to
npm under the `latest` dist-tag. Highlights carried from rc.1: verified Opus audit (0
hallucinated findings), kill-switch wired into the live dispatch path, cost-ceiling guardrail,
a measured held-out benchmark (39 judgment tasks, Haiku on par with Opus at ~1/3 the cost),
the state-reconcile primitive, browser-proven dashboard views (Wave PR Board + Agent
Inspector), a source-available license, and a slim, reproducible ~409 kB npm package. See the
[0.1.0-rc.1] entry below for the full itemized list, and RELEASE-NOTES.md for the honest-limits
account (small-N benchmark, cost-ceiling not yet tied to live token spend, local-first).

## [0.1.0-rc.1] - 2026-07-17

First release candidate. The dispatch-model claims are now backed by measurement, the
kill-switch and cost-ceiling are wired into the live dispatch path and proven, and the npm
package ships slim and reproducible from a clean clone.

### Added
- **Verified Opus audit** (wave.26): Full release audit run with adversarial verification — 0 hallucinated findings, closing out the all-Haiku severity-inflation risk (wave-24: 4 reported P0s, 0 real).
- **Kill-switch wired into dispatch** (wave.27): Fleet-wide halt control is now wired into the dispatch path and proven end-to-end — an operator can stop all agents from a single signal.
- **Cost-ceiling guardrail** (wave.27): Per-wave spend ceiling halts dispatch when the configured budget is exceeded.
- **Held-out benchmark measured** (wave.28): Real offline benchmark scorer (`tools/bench_runner.py`) over a held-out ground-truth set of 39 judgment tasks — Haiku scores on par with Opus at roughly 1/3 the cost, replacing the previously illustrative numbers.
- **State-reconcile primitive** (wave.29): A reconcile primitive compares tracker state against shipped work so already-done items are not re-dispatched at wave open.
- **Reproduce-from-clean-clone CI** (wave.30): CI job builds and validates the package from a fresh clone, proving the tarball is reproducible and self-contained.
- **Wave PR Board** (wave.31): Dashboard view aggregating per-wave PR status for at-a-glance merge-train visibility (browser-proven).
- **Agent Inspector** (wave.31): Drill-down dashboard view exposing individual agent transcripts, cost, and lifecycle (browser-proven).

### Changed
- **npm package slimmed** (wave.30): Package trimmed to ~400 kB by excluding UI source and node_modules; only built artifacts (`ui/web/dist/`), Python, tools, and docs ship.
- **Adversarially-verified audits** (wave.25): Full audits now verify Haiku-reported findings before scheduling fixes.
- **Tracker reconciliation at wave open** (wave.29): Wave startup reconciles the tracker against shipped work so already-done items are not re-dispatched.

### Fixed
- **CI docs-only deadlock** (wave.30): Broke a docs-gate deadlock that could mask HEAD failures in the CI pipeline.
- **Waveguard worktree marker resolution** (#165): Fixed pre-commit hook to resolve marker to current worktree instead of hardcoded primary tree path (wave-24 fleet-block incident).

### Tests
- **Waveguard regression test** (#165): Added Test 7 to prove worktree commits pass while primary tree writes remain blocked by waveguard (wave-24 regression).

## [0.1.0-wave.23] - 2026-07-15

### Added
- **Adopter-focused documentation restructure** (#164): Reorganized docs into adopter journey with architecture diagram (Mermaid) to improve onboarding clarity.
- **Runtime CLI subcommands** (#164): Added `aesop watch`, `aesop dash`, and `aesop status` to CLI for real-time fleet monitoring.
- **Pre-commit waveguard hook** (#164): New write-guard hook prevents stray primary-tree writes during active wave builds; blocks commits outside worktrees.

### Fixed
- **Tracker projection snapshotting** (#164): Fixed O(n²) replay latency in tracker-snapshotting by caching projection state (wave-19 P2).
- **Log rotation race condition** (#164): Made `rotate_logs` atomic to prevent concurrent write race when logs exceed size limits.
- **Dashboard transcript cache** (#164): Optimized `dash-extra.mjs` by caching transcript metadata (path, size, mtime) to reduce redundant reads.
- **Monitor signal deduplication** (#164): Eliminated double-read of SECURITY-ALERTS.log in monitor signal collector to reduce noise.

### Documentation
- **Architecture diagram** (#164): Added Mermaid diagram showing fleet machinery layers (orchestrator → monitor → daemons → state).
- **Adopter journey** (#164): Restructured README and docs to guide new adopters through setup → operations → troubleshooting workflows.

## [0.1.0-wave.22] - 2026-07-15

### Added
- **GitHub docs overhaul** (#163): Complete README rewrite with "Why Aesop?" problem statement and architectural overview for discoverability.
- **Aesop doctor preflight** (#163): New `aesop doctor` subcommand validates configuration, hooks, and state-store health before running waves.
- **Self-building stats automation** (#163): Extended `self_stats.py` to regenerate `stats.json` and detect README stats drift; auto-regenerate in CI.
- **TypeScript type safety** (#163): Added `tsc --noEmit` CI gate to catch UI type errors before merge.

### Changed
- **Stats drift enforcement** (#163): README stats block now auto-reconciled by CI; stale stats block push gate enforces freshness.

### Fixed
- **TypeScript compiler warnings** (#163): Resolved unused variable and type mismatch warnings in UI layer.

### Documentation
- **README landing rewrite** (#163): Replaced generic boilerplate with concrete "Why Aesop exists" section explaining multi-agent durability and cost optimization.
- **CHANGELOG reconciliation** (#163): Added missing wave 16-20 dated entries and reorganized unreleased backlog to reflect actual shipped state.

## [0.1.0-wave.21] - 2026-07-15

### Added
- **CI performance optimization** (#161): Implemented path-based build filters to skip CI on docs-only changes; added Python test parallelization for faster feedback.
- **Fleet ledger instrumentation** (#161): Added phase and wave tagging to cost ledger for better fleet operations analytics and wave closure reporting.

### Changed
- **CI trigger-level filtering** (#161): Removed `paths-ignore` from trigger layer (was silently blocking required checks) and moved filtering to job level for correctness.

### Fixed
- **Python test parallelization** (#161): Parallel test runner now properly isolates test fixtures and state to prevent race conditions.

### Documentation
- **CI filtering best practices** (#161): Documented correct pattern for docs-only CI bypass (job-level, not trigger-level, to preserve required-check semantics).

## [0.1.0-wave.20] - 2026-07-15

### Added
- **Fail-closed push gate** (#160): Secret-scan gate now blocks pushes on timeout, preventing silent failures that allow commits to bypass scanning.
- **UI liveness improvements** (#160): Enhanced SSE cost collection and HealthHeader status display with better timeout handling.
- **CI state classification** (#160): Improved `ci_merge_wait` handling to distinguish real CI status (success/failure) from temporary waits.
- **Daemon portability fixes** (#160): Fixed `backup-fleet` and `run-watchdog` for Linux CI environments (path handling, process detection).
- **Host normalization** (#160): Added consistent URL normalization in UI handler and monitor collectors to reduce false positives.
- **Monitor cursor improvements** (#160): Enhanced monitor signal collection with better state tracking and recovery.

### Documentation
- **Currency updates** (#160): README and docs refresh for wave 20 machinery improvements.

### Fixed
- **UI handler robustness** (#160): Improved error handling in SSE cost collection and API state rendering.
- **Test harness** (#160): Additional coverage for CI merge state handling and daemon portability.

## [0.1.0-wave.19] - 2026-07-15

### Added
- **Secret-scan range push gate** (#165): Enhanced push hook with per-range verification to block partial/corrupted scans and prevent silent gate bypasses.
- **Host-header guard** (#163): HTTP host validation in UI handler to prevent header injection attacks.
- **CI merge classification** (#162): `ci_merge_wait` now distinguishes real CI status (success/failure) vs temporary waits, improving integration reliability.
- **Scaffolder manifest completeness** (#161): All 10 template directories (state_store, skills, mcp, scan) verified in npm package; consistent onboarding experience.
- **UI collector efficiency** (#164): Optimized agent and cost data collection for better freshness and reduced polling overhead; improved SSE contract.
- **Stall-check test rewrite** (#160): Migrated bare test functions to unittest.TestCase for CI compatibility and better failure reporting.
- **npm publish OIDC diagnostics** (#158): Self-diagnosing workflow for OIDC token generation and npm publish reliability.

## [0.1.0-wave.18] - 2026-07-15

### Added
- **Comprehensive audit fixes**: 8-lens security, correctness, a11y, density, shippability, docs, and tools audit with 13 targeted fixes.
- **Watchdog robustness** (#155): Improved `backup-fleet` and `run-watchdog` daemon stability with better error handling and signal detection.
- **Pre-push policy hardening** (#155): Enhanced branch protection and secret-scan enforcement in hook execution.
- **Config management** (#155): Improved aesop.config.json parsing and CLI handling for reliability.
- **State store hardening** (#155): Fixed concurrency edge cases, improved error recovery, and validated persistence.

### Fixed
- **Security gates** (#155): Fixed secret-scan coverage gaps (node_modules, dynamic content); improved push hook reliability.
- **a11y and UI hardening** (#155): Fixed contrast, keyboard navigation, and state-update timing issues.
- **Test infrastructure** (#155): Added comprehensive test coverage for daemons, state store, SSE reliability, UI hardening, and tools.

## [0.1.0-wave.17] - 2026-07-15

### Added
- **Fleet-ops templates** (#153): Example documents for fleet analysis, recommendations, and proposal tracking to guide operations workflows.
- **Tools suite expansion** (#153): New Python and Node tools for fleet operations:
  - `transcript_replay.py`: Replay agent transcripts with event timing
  - `transcript_timeline.py`: Extract and visualize agent activity timelines
  - `fleet_prompt_extractor.py`: Extract and categorize fleet prompts for analysis
  - `svg_to_png.mjs`: Convert SVG charts to PNG for documentation
  - `session_usage_summary.py`: Aggregate session token usage across fleet
- **CI merge wait improvements** (#153): Enhanced `ci_merge_wait` detection with better status classification.
- **Machinery port** (#153): Completed isolation violation detector, health checks, and signal collection for orchestration monitor.
- **Shippability fixes** (#153): Fixed daemon portability and improved bootstrap process.

### Documentation
- **Fleet-ops guidance** (#153): Added templates and examples for monitoring, analysis, and recommendations workflows.

## [0.1.0-wave.16] - 2026-07-15

### Added
- **Isolation-violation detector** (#152): Monitor now detects and reports when worktrees modify shared state (repository contamination checker).
- **Monitor signal collection** (#152): Enhanced `collect-signals.mjs` with isolation detection and improved signal accuracy.

### Documentation
- **CLAUDE.md minimization** (#151): Streamlined domain-specific documentation; archived cancelled tiered-cognition spike; improved maintainability.
- **Domain map refinement** (#151): Clarified tool, test, and UI layer responsibilities and ownership.

## [0.1.0-beta.5] - 2026-07-15

### Added (Wave-15)
- **State-Sourced State Layer** (#134, #135): Event-sourced SQLite WAL backing store with projections; tracker.json re-rendered as export for git integration; dual-path mutations via StateAPI.
- **Self-Building Stats** (#130): `tools/self_stats.py` computes verified repository metrics (merged PRs, commits, waves, files, coauthors) live from git; README stats block auto-populated via CI drift gate.
- **MCP Fleet Server** (#121): Read-only MCP server exposing fleet status, agents, tracker, costs for external Claude integrations.
- **Alert Webhook Bridge** (#120): Incoming HTTP webhook relay to monitor alerts; configurable signing + filtering.
- **Onboarding Wizard** (#127): Interactive CLI scaffolder with guided config, hook setup, repo discovery.
- **Healthcheck Skill** (#126): Liveness probe skill for orchestrator health; integrated into monitor signal collection.
- **Symlink/Junction Coverage** (#125): Test coverage for path-traversal guards; validates symlink/junction rejection in backup and UI handlers.

### Changed (Wave-15)
- **Agent Detail Rendering** (#128): Transcript lookup fixed for parallel agent teams; handles multi-file agent logs.
- **CI Cascade** (#122, #131, #132, #133): Tools-index alert bridge integration; SSE transcript fixture isolation; favicon verification; node_modules secret-scan gate.

### Fixed (Wave-15)
- **Socket Race** (#129): stderr noise from concurrent SSE keepalive; added locking around socket writes.
- **State Store Concurrency Seams** (#138): Inbox-drain deduplication, render-failure recovery, migration guard.
- **CSRF HTTPS Origins** (#137): Accept https loopback origins in CSRF validation.
- **CI/Daemon Machinery** (#136): Dist-freshness gate enforcement; watchdog script-relative path fix.
- **Dashboard UX Hardening** (#141): Stale-data timestamps, empty states, lane badges, a11y improvements.

### Documentation (Wave-15)
- **RELEASING.md** (#140): Release process documentation; npm publish and CI merge procedures.
- **Currency Sweep** (#140): CHANGELOG #113–#135 documentation; README state_store and stats updates; CLAUDE.md drift correction; beta.5 preparation.
- **Portfolio Case Study** (#139): Matt Culliton personal portfolio documentation; agent-fleet-built showcase.

## [0.1.0-beta.4] - 2026-07-14

### Added (Wave-13)
- UI correctness hardening: a11y improvements, contrast fixes, dead marquee removal, monitor-status class.
- Dashboard UX: accessibility fixes, keyboard navigation improvements.
- npm packaging fixes: dependency alignment, build optimization.
- Docs currency: dead-link sweep, reference updates, HOW-THE-LOOP-WORKS clarifications.
- Test/CI wiring: doc-drift and domain-map test verification.
- Machinery gates: secret-scan enforcement, pre-push hook gating.

### Added (Wave-14)
- **Dashboard Rewrite**: Complete React 18 + Vite + TypeScript redesign with 4 hash-routed views (Overview, Work, Activity, Cost), sticky health header, live SSE updates, light/dark theming with WCAG AA contrast, keyboard navigation, and `aria-live` regions.
- **Frontend Architecture**: Zero runtime dependencies beyond React/React-dom; Vite dev server with API proxy; committed `dist/` serves as authoritative build with content-hashed assets and immutable cache headers.
- **Backend Additions**: `/api/state` consolidated first-paint snapshot (one round trip), `/api/session` for Vite dev server CSRF fallback, `/api/cost` cost/scorecard collector from `OUTCOMES-LEDGER.md` with optional pricing map and per-model/per-day aggregates.
- **Cost Analytics**: Per-model token totals, per-day bar chart (pure SVG), verdict scorecard (success/failure/hung rates), configurable pricing estimates from `aesop.config.json`.
- **Testing Infrastructure**: Vitest + Testing Library component tests, rewritten `tools/verify_dash.py` (Playwright) with data-testid-based assertions, CI drift gate for committed dist, a11y/theme verification in CI.

### Changed (Wave-14)
- **Dashboard Cutover**: `ui/templates/dashboard.html` deleted; `ui/handler.py` serve_html now returns hard 500 if dist missing (no fallback).
- **Render Module**: `render.py` requires `template_path` parameter (no legacy default); raises TypeError if called without it.
- **API Contract**: SSE emits 6 sections (added `cost`); `/api/state` returns consolidated snapshot for optimal first paint.

### Fixed (Wave-14)
- **Wave-12 Stability**: Swallowed failures now loud; `sse.reset_state()` locked for concurrent test isolation; tracker writes in tempdir; symlink/path-injection guards in rotate-logs.
- **Wave-11 Security**: Dangling symlink inbox rejection; real handler exercise over HTTP; staged merge tier + model policy hook.

## [Wave-10] - 2026-07-10

### Added
- **UI API Package** (`ui/api/`): Extracted mutation-gate helpers (`validate_mutation()`, `append_to_inbox()`, tracker CRUD handlers) from monolithic handler.py for direct unit testing.
- **Work-item Tracker**: 4-lane kanban (proposed | ranked | in-progress | done) with full CRUD API and SSE updates, priority chips (P0-P3), expandable item details.
- **Orchestrator Status Panel**: Real-time activity, phase, age display with stale detection (>30m).
- **Dashboard ASCII Banner**: Animated audit-phase indicator (tortoise + magnifying glass).
- **UI Module Refactoring**: Split monolithic `serve.py` → focused modules (`config.py`, `csrf.py`, `render.py`, `handler.py`, `collectors.py`, `agents.py`, `sse.py`).

### Improved
- **Security**: CSRF on /api/tracker create; XSS whitelist for pr_link (http/https only, blocks javascript:); fail-closed lock with PID liveness.
- **Stability**: SSE exception handling; timezone-aware datetime; stale lock timestamp spoofing prevention.

## [Wave-9] - 2026-06-30

### Added
- **UI Module Split**: Monolithic `serve.py` refactored into composable modules for maintainability and direct testing (config, csrf, render, handler, collectors, agents, sse).
- **Real Handler Tests**: Seam tests exercising render, collectors, agents without full HTTP coupling (wave-10 P0 foundation).

## [0.1.0-beta.3] - 2026-07-12

### Added
- Hardened rule documentation (CARDINAL-RULES, DISPATCH-MODEL, GOVERNANCE.md).
- Real orchestration monitor with 10 standing health checks (replaced stub).

### Improved
- Production observability infrastructure.

---

## Initial Release

This is the first public release of Aesop, a clean-room source-available implementation of the multi-agent orchestration harness. The codebase includes:

- The complete orchestration engine with watchdog and monitor
- Web dashboard for fleet observability
- Legacy TUI interface (bash + jq)
- Configuration framework and examples
- Comprehensive documentation and guides
- PolyForm Strict License 1.0.0 (source-available, © 2026 Matt Culliton)

Aesop is production-ready and implements the complete cardinal rules for cost-optimized, durable multi-agent coordination.
