# Quality per worker wave

Run one small text task on Python 3.11+ from the repository root. Use a new output directory for each trial.

```sh
python bench/quality_wave.py bench/quality_wave.json state/slug-01 --planner codex:gpt-6.3-astra --worker qwen2.5-coder:14b
```

A bare model name uses local Ollama. `codex:<model>` uses a signed-in Codex CLI in a fresh read-only session and sends the supplied task data to that provider. Use trusted specs and shareable inputs. Set `--reviewer` to override the planner model for both reviews.

Copy [the sample spec](quality_wave.json). Map each output path to a UTF-8 seed file relative to the spec. Keep the task small enough for each model to see all files. Give Product, Marketing and Sales a concrete promise each. Two planners reconcile those promises into steps per requirement and record exceptions. Every retrieval compares the spec bytes to the original before supplying the full spec or withholding it for blind review. A revision change invalidates the experiment. Semantic alignment still needs judgment.

For a public release, add an optional `"release": {"repository":"owner/repo","package":"@scope/name","version":"1.2.3"}` field. The planners see whether the latest GitHub release and npm latest match. Unknown stays unknown. The harness never publishes.

## What to compare

- `raw/` captures one worker per file, up to four concurrent workers.
- `round-1/` captures the architecture and design refinement. A blind adversarial reviewer receives only the cumulative diff.
- `round-2/` captures the second refinement with that feedback. The final adversarial reviewer sees the spec, plan, files, diff and previous review. Findings end the run without another repair.

Install AesopCodeReview for advisory verification. Each review file goes to `aesop-review pr-check --review-model none` with its own snapshot digest and diff digest. No extra model seats, retries or approval gates. Missing ACR yields `ERROR`. Keep the ACR ledger for later adjudication. Only confirmed defects or false positives should inform future rules.

Compare cumulative seconds, tokens and changes in `summary.json` against independent checks. Approval alone does not prove correctness. Inspect generated code before executing it in isolation. For the sample, repeat this command with `raw`, `round-1` and `round-2` after generation so the models never see the answers.

```sh
python bench/harness-compare/check_task.py --task bug-slugify --workdir state/slug-01/raw
```
