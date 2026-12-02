# Deterministic Harness Architecture

Aesop separates reasoning from enforcement. Enforcement, verification, and watchdogs execute as deterministic code rather than model cognition. The model orchestrator only decomposes work, routes bounded tasks, and escalates terminal blocks.

## Architecture overview

The harness is organized into three layers:

```text
+======================================================================+
| Layer 1: Thin Model Orchestrator                                     |
| Decomposes goals -> routes scoped briefs -> escalates BLOCKED tasks  |
+======================================================================+
         |                                                 ^
         | scoped brief                                    | gate report
         v                                                 | or lane report
+======================================================================+
| Layer 2: Deterministic State-Machine Enforcement                     |
|  * Pre-push gates + Ed25519 receipts (verify_receipt.py)             |
|  * Watchdog (run-watchdog.sh) + hash-chained and WAL event stores    |
+======================================================================+
         |                                                 ^
         | isolated spawn                                  | receipt + diff
         v                                                 |
+======================================================================+
| Layer 3: Stateless Isolated Workers (Linux, macOS, Windows)          |
| One sibling git worktree per lane -> killed on failure, never fixed  |
+======================================================================+
```

1. **Thin model orchestrator.** Holds high-level intent, decomposes changes into single-domain briefs with explicit file-scope globs, routes each brief to a worker, and escalates only when a deterministic gate reports a terminal failure. Because enforcement lives outside the prompt, the orchestrator model is a swappable configuration lever on the orchestrator seat (see [Two swappable seats](./archive/MICROKERNEL.md) and [../driver/wave_loop.py](../driver/wave_loop.py)).
2. **Deterministic state-machine enforcement layer.** Runs before tool execution, at `git push`, and on background timers. Transitions are computed from exit codes, cryptographic signatures, and git tree hashes on disk.
3. **Stateless isolated workers.** Execute inside fresh sibling git worktrees across Linux, macOS, and Windows (see [Crash-only operation](./concepts/crash-only.md) and [../LANE-CONTRACT.md](../LANE-CONTRACT.md)). Workers hold no durable memory in-process; a failed lane is terminated and replaced by a fresh dispatch rather than repaired in conversation.

## Deterministic code vs model cognition

| Responsibility | Owner | Aesop mechanism |
| :- | :- | :- |
| Task decomposition and scope slicing | Model cognition | Orchestrator seat splits a goal into bounded briefs with owned path globs ([Two swappable seats](./archive/MICROKERNEL.md)). |
| Routing and model tier selection | Model cognition + config | Seat configuration in [../driver/backend_config.py](../driver/backend_config.py) and policy enforcement in [../hooks/claude/force-model-policy.mjs](../hooks/claude/force-model-policy.mjs). |
| Escalation and contract updates | Model cognition | Triggered only after a deterministic gate reports a terminal failure. |
| Pre-tool policy denials | Deterministic code | Pre-tool hook guards such as [../hooks/claude/no-heredoc-file-authoring.mjs](../hooks/claude/no-heredoc-file-authoring.mjs) and [../hooks/claude/no-scrollback-as-record.mjs](../hooks/claude/no-scrollback-as-record.mjs). |
| Push gates and signed receipts | Deterministic code | [../hooks/pre-push-policy.sh](../hooks/pre-push-policy.sh), [../tools/emit_receipt.py](../tools/emit_receipt.py), and [../tools/verify_receipt.py](../tools/verify_receipt.py) verify Ed25519 signatures (or HMAC-SHA256) against a recomputed git tree hash. |
| Tamper-evident history and state | Deterministic code | SHA-256 hash-chained JSONL logs in [../tools/event_store/store.py](../tools/event_store/store.py) and WAL-mode SQLite state in [../state_store/store.py](../state_store/store.py). |
| Fleet backup, secret scan, and halt brake | Deterministic code | [../daemons/run-watchdog.sh](../daemons/run-watchdog.sh), [../daemons/selfheal.sh](../daemons/selfheal.sh), [../tools/secret_scan.py](../tools/secret_scan.py), and [../tools/halt.py](../tools/halt.py). |
| Retry caps and heartbeat staleness | Deterministic code | [../tools/retry_ledger.py](../tools/retry_ledger.py) keeps a SQLite WAL ledger of task `start`, `heartbeat`, `fail`, `status`, and `stale` state. A task whose failures reach `max_retries` becomes BLOCKED, and `start` keeps it BLOCKED. |

## Hand-back verifier

[../tools/verify_handback.py](../tools/verify_handback.py) is a deterministic gate between worker completion and orchestrator review. It accepts a lane hand-back only when the signed receipt verifies, the worktree is clean, every changed path matches the declared scope, and the recorded test run exited 0. Its verdict is `ACCEPT`, `REJECT`, or `ERROR`, and `ERROR` fails closed when inputs or receipt material cannot be evaluated.

## Not yet shipped

The three pieces below are designed but are not on `main`. Do not cite them as shipped until they land. The doc-truth test (tests/test_deterministic_harness_doc.py) fails while any path here exists, and fails while any cited path in the shipped sections is missing, so this section must be updated in the same change that lands one of them.

- `schemas/gate-denial.v1.json` and `hooks/claude/gate-denial.mjs`: planned typed denial schema and shared emitter for pre-tool hook denials. The gate-denial schema and hook are not built, and no PR exists for them.

## Related pages

- [The receipts loop](./concepts/receipts-loop.md): why an iteration counts only when a gate verifies its signed receipt.
- [Signed receipts](./concepts/signed-receipts.md): envelope fields, Ed25519 keys, and tree-hash binding.
- [Event store](./concepts/event-store.md): hash-chained append-only JSONL storage in [../tools/event_store/store.py](../tools/event_store/store.py).
- [Gates and hooks](./concepts/gates-and-hooks.md): local pre-push enforcement and hosted verification boundaries.
