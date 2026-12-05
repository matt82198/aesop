# Local Qwen replay for finding review and repair routing

Neither shortcut qualified for dispatch. The local model dismissed seven genuine defects and two enhancements even when both evidence orders pointed to the same citation. For repair routing, Qwen identified one more owner than the lexical baseline but consistently routed four owner-absent failures to the wrong worker.

## Finding review

The expensive call is `OrchestratorDriver.decide("adjudicate_finding", pack, schema)`. The existing shadow benchmark has historical frontier runs on 16 labeled findings. The proposed shortcut would close a finding when one supplied statement directly disproves it. Anything else goes to the incumbent. A dismissal of a genuine defect or enhancement disqualifies the shortcut. [Existing frontier comparison](shadow-adjudication-neutral-2026-07-24.md)

All arms saw the finding, lens and the first two evidence statements from the verdict-neutral corpus. Qwen received no case ID, incumbent verdict, ground truth or outcome note. The lexical neighbor controls used the other 15 labels, excluding the scored case from both vocabulary fitting and voting. The second Qwen run reversed the two evidence statements. Agreement requires selecting the same source statement after undoing that reversal.

| Selector | Correct dismissals | Incorrect dismissals | Referred to incumbent |
| --- | ---: | ---: | ---: |
| Refer everything | 0 | 0 | 16 |
| Explicit refutation phrases in evidence | 0 | 0 | 16 |
| Nearest lexical neighbor | 1 | 3 | 12 |
| Three unanimous lexical neighbors | 0 | 0 | 16 |
| Qwen, original order | 3 | 11 | 2 |
| Qwen, reversed order | 4 | 10 | 2 |
| Qwen, same citation in both orders | 2 | 9 | 5 |

For example, the evidence for `dryrun-blocked` says validation exits before the dry-run branch. Qwen cited the validation as grounds to dismiss the finding in both orders. The existing outcome label records a genuine defect.

## Repair ownership

When verification returns no recognized failing item and self-check supplies no owner, flat dispatch starts paid repair workers for the eligible items, subject to its timebox. The proposed shortcut would choose a single owner for an otherwise unattributed failure. To qualify, Qwen had to route more correct cases than the deterministic baseline with zero wrong assignments. [Worker dispatch](../../skills/buildsystem/wave-flat-dispatch.template.mjs)

All 12 unmodified seam fixtures produced failing tests in separate temporary checkouts. Each actual pytest log was paired with all 12 work orders and then with the true owner removed. Both arms could use the same log, task statements and file names. Qwen received numbered options. The deterministic baseline ranked the work orders by TF-IDF cosine similarity and required a minimum winning score and margin. Each fold chose its thresholds using only the other 11 fixtures and their paired controls, maximizing correct routes with zero incorrect training routes.

| Selector | Correct assignments | Wrong assignments | Abstentions |
| --- | ---: | ---: | ---: |
| Deterministic score and margin | 11 | 0 | 13 |
| Qwen, original order | 12 | 6 | 6 |
| Qwen, reversed order | 12 | 10 | 2 |
| Qwen, same owner in both orders | 12 | 4 | 8 |

The lexical baseline abstained on the `st02` configuration-loader failure with its owner present. Qwen recovered that assignment. With the owner absent for `st07`, `st09`, `st10` and `st11`, it picked the same incorrect worker in both orders. These are controlled routing cases assembled from real fixture failures. Production rates of unattributed failures and absent owners were not measured.

## Recovery and reproduction

The replay used local `qwen3-coder:30b`, Ollama 0.40.19, seed 7 and temperature 0. The two experiments made 80 local inference calls. The measured calls ran in shadow. No production worker or hosted adjudicator was dispatched. Model fingerprint, per-case predictions, token counts, byte counts and SHA-256 digests are in the [machine-readable scorecard](qwen-finding-and-repair.json).

Every recorded input was sealed in Aesop's content-addressed store and recovered with a fresh CLI process. Binary equality and SHA-256 matched for all 162 distinct blobs, totaling 770,659 bytes.

| Replay | Recovered material | Blobs | Bytes |
| --- | --- | ---: | ---: |
| Finding review | Whole labeled corpus, 16 original rows with line endings, decision schema, 16 complete incumbent prompts, 32 local request bodies | 66 | 113,501 |
| Repair ownership | 12 original task specifications, 12 raw pytest logs, 24 full routing packets, 48 local request bodies | 96 | 657,158 |

The complete 14,279-byte finding corpus recovered as `4d8b9b27a3e2513176494f713d6c6c97537399901c00347be69d6df712441ba3`. In each store, replacing one byte in an isolated copy of a blob caused recovery to fail before it created the requested output file. Regenerating pytest logs can produce different timings and hashes. The scorecard identifies the bytes from the measured run.

Run from the repository root with pytest installed and the named model available on local Ollama.

```sh
python bench/finding_referral.py --output-dir state/receipts/finding-referral
python bench/repair_owner_replay.py --output-dir state/receipts/repair-owner
```

To recover one object, set `AESOP_CAS_ROOT` to the corresponding output directory's `cas` subdirectory and run `python -m driver.context_evidence recover DIGEST --output NEW_FILE`.
