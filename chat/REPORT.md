# Source-backed reports

Pipe the UTF-8 JSON packet used by `ask --change-summary` or `ask --proof-receipt` to `aesop report change-summary` or `aesop report proof-receipt`. Change summaries use Qwen to match the title to a supplied purpose. Add `--haiku-fallback` to allow headless Haiku to make that choice if Qwen is unavailable or returns an invalid choice. Proof reports select the first eligible receipt in input order locally, including when the fallback flag is present. They return `NONE` when no receipt qualifies. Each seat has a 60-second timeout. A window refusal or interrupted response ends selection. An empty menu skips inference.

The JSON output records the backend, status, result and source pointer. Read `source.path` for the original packet, including unknown fields, whitespace and repeated evidence. Its byte count and SHA-256 identify the snapshot under `AESOP_CAS_ROOT` (default `~/.aesop/state/cas`). If both seats fail, status `unavailable` accompanies the deterministic change summary. Status `abstained` records an explicit model choice. Invalid packets and corrupt storage exit 2.

## Transcript error selection

`aesop transcript digest --select-error agent-example.jsonl` prints a digest of one transcript. Add `--haiku-fallback` to allow tool-free Haiku to take over for Qwen. The full unredacted JSONL is archived locally in `AESOP_CAS_ROOT`. Each seat sees the error categories, occurrence counts and line numbers. Each category offers its latest occurrence. The digest leads with the selected error and records its one-based JSONL line and zero-based content block index (null for a top-level event).

With a single category, the digest features its latest occurrence without calling a model. With multiple categories, a refusal, abstention or unavailable model yields the first error. The JSON records the selection status. Read `source.sha256` and run `python -m driver.context_evidence recover DIGEST --output restored.jsonl` against the same store to recover the complete file, including blank or malformed rows.
