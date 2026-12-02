# Spec: Aesop TUI v2 — Lossless Mem-Pointer Chat, Uniform Pool Dispatch & Cross-LLM Studio

Companion spec to `chat/SPEC.md` (`R1..R24`, whose frozen original `chat/SPEC.original.md` never changes).
Verified by `tests/chat-tui-ac-proof.test.mjs`, `tests/test_cas_store.py`, `tests/test_turn_ptr_loop.py`,
`tests/test_fact_guard.py`, `tests/test_worker_pool.py`, `tests/test_fleet_probe.py`, `tests/test_cross_llm_bus.py`,
`tests/chat-viewport.test.mjs`, `tests/chat-chrome.test.mjs`, `tests/test_chat_bridge.py`, and `tests/chat-orchestrator-source.test.mjs`.

## Acceptance Criteria

- **AC-1 (Lossless Qwen Chat via Mem Pointers)**:
  - Chat turns seal inbound prompts and returned assistant/worker payloads as immutable SHA-256 `AesopPointerEnvelope` v1 objects in `~/.aesop/state/cas/` (`AESOP_CAS_ROOT` override).
  - Qwen turns lock `options.num_ctx = 16384` on native `/api/chat` and page `> 4096 B` payloads via deterministic `ptr_inspect`, `ptr_slice`, `ptr_search`, and `dispatch_intent` tools (`driver/turn_ptr_loop.py`).
  - `driver/fact_guard.py` enforces read-provenance grounding (`SUMMARY:` / `CHANGES:` / `NEXT:` only; ungrounded hex/paths/PRs/numbers dropped) and `--direct` offline parity.
  - `Ctrl+O`, `/open <ptr>`, and `/raw <ptr>` verify SHA-256 on disk and render byte-exact lines (`sha256✓`, flipping to `sha256✕` on tamper).

- **AC-2 (Uniform Worker Pool Dispatch)**:
  - `@<worker_id> <msg>` and `/dispatch <worker_id> <msg>` route every active client surface (`qwen`, `codex-app`, `codex-exec`, `agy`, `agy-headless`, `claude`/`orchestrator`) through the identical `Seal InputPointer -> Surface Adapter -> Seal OutputPointer -> Qwen Lossless Return` pipeline (`driver/worker_pool.py` + `chat/peer_bus.mjs`) without blocking foreground typing.
  - Headless Agy dispatches respect `AgyPoolGovernor(max_concurrent=3, stagger_ms=10000)`. Interactive `@agy` defaults to append-only `ui-inbox.md` pointer delivery (opt-in `--ping-console`).

- **AC-3 (Cross-LLM Interaction Visibility)**:
  - `driver/cross_llm_bus.py` (`tui-cursors.json` private sidecar) correlates `activity.jsonl`, `ui-inbox.md`, `inbox-msgs/*.md`, `handbacks/*/index.jsonl`, `review-pipeline-outcomes.jsonl`, and lane streams into deduplicated `from_agent ──► to_agent` causal cards, filterable via `Alt+3` or `/bus`.

- **AC-4 (Full 5-Family / 6-Surface Worker Visibility)**:
  - `driver/fleet_probe.py` + `chat/fleet_client.mjs` surface **Qwen**, **Codex App**, **Headless Codex**, **Agy** (interactive + headless stagger slots), and **Claude** (orchestrator + Haiku workers) in the 2-row Fleet Presence Ribbon and `Shift+Tab` / `Alt+W` Swarm Roster & Inspector.

- **AC-5 (`Claude Code × Antigravity` TUI Chrome & Zero-Flicker Viewport)**:
  - `chat/chrome.mjs` + `chat/viewport.mjs` render a `140×40` split studio (`54`-col roster + stream) and `80×24` compact accordion with `❯ ` hairline composer, floating `@`/`/` popup, semantic family palette, and DEC Mode 2026 (`\x1b[?2026h...\x1b[?2026l`) dirty-row `\x1b[K` patching (zero `ESC[2J]` / `ESC[H]`, `0.0%` `R1..R24` drift). <!-- metrics-verified: node tools/chat_spec_drift.mjs --baseline origin/main -->
