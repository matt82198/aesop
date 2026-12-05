# Source-backed reports

Pipe the UTF-8 JSON packet used by `ask --change-summary` or `ask --proof-receipt` to `aesop report change-summary` or `aesop report proof-receipt`. Add `--haiku-fallback` to let headless Haiku receive the title and supplied purposes, or the eligible receipt IDs, if local Qwen is unavailable or returns an invalid choice. Each seat has a 60-second timeout. A window refusal or interrupted response ends selection. An empty menu skips inference.

The JSON output records the backend, status, result and source pointer. Read `source.path` for the original packet, including unknown fields, whitespace and repeated evidence. Its byte count and SHA-256 identify the snapshot under `AESOP_CAS_ROOT` (default `~/.aesop/state/cas`). If both seats fail, status `unavailable` accompanies the deterministic summary or receipt ID `NONE`. Status `abstained` records an explicit model choice. Invalid packets and corrupt storage exit 2.
