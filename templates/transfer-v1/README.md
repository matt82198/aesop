# Aesop transfer templates v1

Dispatch one validated set of fields through agy print mode, Codex exec or an existing Codex App chat. The worker sees the same plain-text routing lines on every surface. Its report starts with a status word and cites the dispatch it actually read. conductor3 owns the dispatch and report bodies. Aesop supplies these format definitions. No new object store is required.

## A dispatch and its return

Start with `brief.template.json` for the substantive instructions. Freeze the rendered brief bytes before constructing the dispatch. Fill `dispatch.template.json` with the task ID, purpose and classification, sender, recipient, reply-to address, worktree, branch, immutable base commit, brief path and SHA-256, and the worktree-relative report path. The dispatch also carries owned paths, constraints and observable acceptance criteria. Recipient-visible headers occupy consecutive lines starting at byte zero.

The three adapters pass **exactly the same prompt**: the rendered dispatch body followed by the rendered pointer footer. Both blocks end in LF. The worker reads the brief under its normal permissions, verifies the manifest, and returns the handback fields. No front matter or environment variable carries a required field. Example header shape:

```text
TASK T-71
PURPOSE: Explain the legacy failure; status: real
SENDER owner
RECIPIENT worker
REPLY-TO chat-71
WORKTREE lane-71
BRANCH feature/example
BASE-SHA 1111111111111111111111111111111111111111
BRIEF-PATH briefs/T-71.md
BRIEF-SHA256 <full digest of the frozen brief>
REPORT-PATH reports/T-71.md
```

The angle-bracketed value above is explanatory. The executable fixture generates actual digests. WORKTREE is a locator resolved against the registered assignment on each host. Reply-to identifies the exact thread, conversation or peer inbox. The caller binds the worker's cwd to the registered worktree.

`handback.template.json` puts DONE, PARTIAL, BLOCKED or FAILED alone on line one, repeats the routing headers with the return addresses, then records the dispatch root, head SHA, literal `git ls-remote` output, discovery cost, failure class, and one `GH-REQUEST <task> <exact question>` per outstanding GitHub lookup. Use the literal tab between the head and branch in a positive remote observation. A missing observation is null in the typed record and a single dash on the wire. An unpublished branch or a failed lookup belongs in the outcome with its evidence. A task requiring publication cannot be accepted with an absent remote observation. Workers request GitHub facts from the owner using the registered reply route. Include the same requests in the report even if the worker can also submit the peer inbox notice.

The worker or local adapter writes the rendered report at REPORT-PATH **inside the assigned worktree**. The orchestrator verifies and ingests its exact bytes into conductor3. Use the assignment's permitted scratch/report location so the report does not invalidate the existing clean-tree check. Never ask a sandboxed worker to write conductor3 directly. For partial or blocked work, name the missing input and the next owner action. A DONE report remains a claim pending the task's acceptance checks. For code lanes covered by `tools/verify_handback.py`, preserve its existing signed receipt, event-chain, scope, test and checkout checks.

## Transport profiles

| Template | Input | Return |
| --- | --- | --- |
| `agy-print.template.json` | One argv value after `agy -p`. Use the registered worktree and read grants. | Require a successful terminal response under `--output-format json --json-schema <local-file>`. Extract the version-tested structured result, validate it, and render the local report. |
| `codex-exec.template.json` | Write the prompt as UTF-8 bytes on stdin to `codex exec … -`. Supply the local handback schema and a fresh per-attempt output file. | Read the final object from `-o` after process success. Keep JSONL stdout as transport evidence. Reject an empty, stale or invalid final file. |
| `codex-app.template.json` | Use the App's local daemon executable and `queue --thread <registered-UUID> --message <prompt>` as separate argv entries. | Bind the native queue ID to the intended thread. On the returning turn, validate the handback read from REPORT-PATH or the exact structured reply, and correlate its dispatch root and recipient. |

Prepare an invocation from a frozen archive using the recipient and root recorded by its owner. The command verifies the inventory and returns JSON containing argv, stdin and the native result channel. Pass argv directly to the launcher. For Codex exec, reserve a fresh output path with `--output`. For the App pass the registered target UUID with `--thread`.

```text
python transfer_v1.py agy-print --pointer JOB/dispatch-pointer.json --objects-root JOB --expected-root DISPATCH_ROOT --recipient worker
```

The adapter specifications contain typed `$bind` slots. Resolve each once from trusted runtime values. Prompt data is never evaluated by a shell. The renderer accepts only the fields selected by the local schema. The model's routing values must match the assignment, including the expected reversal of sender and recipient, before its report may be written or ingested. Derive output paths and authorized targets from the assignment, never from unverified model text.

Aesop's current `driver/headless_cli_driver.py` already passes Codex prompts on stdin and reads a last-message file. Its agy text parser accepts raw stdout as fallback. A v1 adapter must reject that fallback on the structured route. Stage a checked copy of the brief/attachments where the recipient can read them, including on Ubuntu. Test actual read access from the worker's permission profile before sending. If a CLI build rejects the native schema or returns an unrecognized wrapper, fail the attempt and retain its diagnostics. The protected worker queue uses the Codex exec profile with a supervisor-owned output file. The agy and App profiles have offline binding tests. Live delivery for those profiles still depends on the installed client's structured-output or queue acknowledgement.

## Validation at both ends

The producer validates the typed record, renders the named template, checks its byte limits and freezes its bytes. The receiver independently validates the pointer, measures and verifies the manifest/body/attachments, parses the expected template, validates the reconstructed record and requires byte-identical re-rendering before acting. In a dispatch prompt split off the last five pointer lines, then require the preceding bytes to equal the manifest's body leaf. The trusted assignment supplies the expected task, sender, recipient, reply-to, branch, base, scope, authorized roots and dispatch root. Refuse a validly shaped packet addressed to another lane.

Use strict UTF-8 and LF for generated bodies. Header values are single-line scalars. Parse the PURPOSE classification from its final fixed suffix. A GH-REQUEST can repeat only in its declared position. DETAILS is a single compact JSON object with the template's listed keys, so multiline text, quotes, and braces round-trip. `record.schema.json` declares the body variants and `handback.schema.json` is independently usable by the native CLIs. Resolve schemas from the shipped files, with the handback URN registered locally. Reject duplicate JSON keys, unknown versions, kinds and fields, extra plaintext, missing required entries, invalid UTF-8 and nonfinite values. A raw transcript or a legacy brief is identified explicitly as an attachment with a path, byte count and digest. New task instructions, progress, questions, answers, nudges, errors and receipts use structured templates. No diagnostic line or status preview can silently become an instruction.

## Manifest, pointers and recovery

- Freeze all body and attachment files first. For each, write exactly `{"bytes":N,"path":"…","sha256":"…"}` with the length and SHA-256 of its **original bytes**. Sort the list by case-sensitive ASCII logical path. Serialize UTF-8 JSON with sorted keys, no spaces, no BOM or trailing newline, decimal integer sizes and lowercase full hexadecimal digests. The manifest is the top-level array itself. Its SHA-256 is the transfer root. For example the canonical manifest for a single empty file named `a` is `[{"bytes":0,"path":"a","sha256":"e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"}]`.
- Resolve manifest and leaf paths through trusted logical root mappings into the existing conductor3 brief, inbox and progress directories or their authorized worktree staging copies. Object paths use portable ASCII segments and forward slashes. Reject absolute paths, dot or empty segments, parent traversal, platform aliases, symlinks escaping a registered root, duplicate names and case-fold collisions. Open and hash the same bytes consumed. Use at most 128 leaves, 16 MiB per leaf, 64 MiB total and a 128 KiB manifest. Reject over-budget inputs before materializing them.
- Store the manifest alongside the body as `<root>.manifest.json`, using atomic write-once publication. The pointer footer cites the root and body path. Keep the footer outside the hashed body so the root does not have to hash itself. A handback includes its **parent dispatch root** and gets its own root after the report is frozen. Receipts cite the subject's root and body SHA. An index entry or short filename is a locator. A trusted route or signed receipt establishes authority separately from integrity.
- **Defer binary Merkle proofs.** A flat list authenticates every part on the owner's machine and supports exact replay. Introduce a separately versioned proof only when one reader needs a subset of a many-part transfer (the eight-chunk ACR review is a candidate), or must prove a part to another host without shipping the rest. Preserve the v1 leaf descriptors and ordering. A new tree needs its own algorithm ID, domain-separated hashes and proof vectors.

## Delivery, consumption and acceptance

| State | Required evidence |
| --- | --- |
| Delivered | A writer index entry with timestamp, path, byte length and full body SHA, plus transport confirmation tied to that record. For a brain handback, join the prepared report and `shape-confirmed` using `delivery_id`. For App use the explicit thread and native queue ID. For a peer use the posted ui-inbox index line plus the full-digest record. |
| Consumed | A separate reader acknowledgement after reading the verified body. Require expected reader, task, manifest root and full body SHA. A mismatched or absent acknowledgement keeps consumption unproven. |
| Accepted or rejected | The owner records the task's independent checks and evidence. A consumed blocked report is a legitimate handback and leaves the task open. |

Reuse the conductor3 layouts `state/briefs`, `state/progress`, `state/inbox-msgs` and the peer index `state/ui-inbox.md`. The brain hooks' existing reader uses `state/handbacks/<session>/index.jsonl` and a body named `<agent>-<sha12>.md`. In `hooks/lib/handback-index.mjs` a confirmation has `kind: shape-confirmed`, `delivery_id` and `row_line`. An `index-ack` carries `receipt_sha256`. Join it to the original row and add the verified manifest root in the v1 receipt. The peer writer `inbox_post.py` verifies full bytes but prints an eight-character digest in the index. `inbox_drain.py` tracks seen timestamps. Neither alone supplies a v1 full-digest reading acknowledgement. Readers must emit the missing evidence. Retain legacy rows and distinguish their historical level of proof. Transport receipts need no new mandatory signature.

Write objects before the index. Retry an ambiguous delivery with the same task, immutable manifest and target. Keep separate attempt IDs and transport acknowledgements. Use an atomic receiver claim keyed by task and dispatch root before execution, and return the recorded acknowledgement on replay. A reused task ID with another dispatch root requires an explicit owner-issued revision. Pin files until all required acknowledgements and the configured replay period have elapsed.

## Reproduce

Run `python templates/transfer-v1/check_examples.py` with Python 3.10+ and jsonschema 4.18+. The example renders every profile against one fixture, checks a returned report, parses the exact plain-text dispatch and report back into schema-validated records, computes the manifest and challenges wrong acknowledgements, corrupt leaves, path aliases and injected header lines. It runs offline. Production rollout needs a real canary on each adapter covering successful read, sandbox-local report ingestion, a stale or wrong-thread reply, interrupted delivery and replay after restart. The shared renderer and verifier are in `transfer_v1.py`.

## Implemented transfers

| Transfer | Writer and reader behavior |
| --- | --- |
| Wave resume | The wave journal compares the SHA-256 manifest root of the current dispatch item, including acceptance criteria, before reusing a verified result. Historical partial fingerprints trigger a rebuild. |
| Review to repair | A refutation records the reviewed HEAD, dispatch root, finding ID and evidence digest. Repair verifies all four before sending the evidence to a worker. |
| Orchestrator verdict | Each verbatim citation must occur exactly once in the visible pack. The owner records the source snapshot digest, visible text digest, excerpt digest and half-open UTF-8 byte offsets in visible text. |
| Successor handoff | The scripts handoff writer freezes the full contract alongside its source and emits its root in the short prompt. The successor verifies it with `--consume ROOT --ack-file FILE`. |
| Protected checkout | The queue supervisor stages the brief, dispatch and schema under the existing job logs, outside the checkout. A dispatch may include the exact rendered brief in `inline_brief`. The supervisor validates the final JSON and rechecks branch and HEAD before publishing the handback pointer. |
| Handback discoveries | The reader accepts the optional typed `discoveries` array and deduplicates by report root. Existing Discovery lines remain readable. |
| Handback findings | Typed findings have a local ID, summary, files, evidence and reported disposition. Intake verifies the referenced objects and files each finding once per report root and ID in the existing findings ledger. |
| GitHub question and reply | Intake emits a question ID bound to the task, return address and report root. The GitHub status collector accepts `--question FILE`. Its `answer` command requires that question, PR, receipt ID and expected head before emitting the response for the original requester. |
| CI repair closure | The CI escape resolver accepts `--outcome fixed --repair-sha SHA --verifying-run ID` and checks the successful run, branch and check name. Administrative resolutions and superseded runs carry distinct outcomes. |

Install the matching claude-scripts consumers and set `AESOP_ROOT` to the Aesop checkout containing this directory. To verify a protected report, run the scripts consumer against the job archive. Supply the dispatch root from the original assignment and the report root from the terminal queue row.

```text
python handback_consume.py --pointer JOB/report-pointer.json --objects-root JOB --expected-dispatch DISPATCH_ROOT --expected-root REPORT_ROOT --recipient supervisor --apply --ack-file JOB/consumed.txt
```

A separate dispatch archive can be supplied with `--dispatch-directory` and `--dispatch-pointer`. Omit `--apply` for a read-only verification. The cross-repository regression uses a temporary Git checkout and a synthetic final response. From the scripts checkout with `AESOP_ROOT` configured, run `python -m pytest -q tests/test_worker_queue.py -k host_capture`.

The worker pool uses `pool-pointer.template.json` for Codex App and interactive agy notices and `pool-result.template.json` for the return card and exit codes. Chat checks the request ID and both CAS pointers before recording the result. The interactive pool uses `peer-index.template.json` and seals the original index line, including its LF, alongside the body in a flat manifest. Install the full-digest inbox reader from claude-scripts PR #552 before deploying the writer. An addressed reader can record consumption with `inbox_post.py show --line N --reader NAME --ack-file FILE`. Human and roster commands use `inbox-line.template.json` for their legacy single-line inbox posts.

Direct peer commands use `native-return.template.json` for queue confirmations, console receipts, launcher quoting and decimal exit records. A successful visible Codex job also names its final UTF-8 file by path, size and SHA-256. The headless agy JSON contract is `agy-answer.schema.json`. Its answer aliases must agree when several occur. Stream mode keeps the complete NDJSON after validating its terminal answer. Native send confirmations record delivery only. Reader acknowledgement remains a separate operation.

### Chat, inbox and review transfers

| Route | Contract and validation |
| --- | --- |
| Dashboard and GitHub comments | `ui-inbox.template.json` keeps each message on one LF-terminated row. Printable legacy rows stay readable. Controls and multiline notes use a quoted UTF-8 text representation. The GitHub poller reads each REST page and uses the existing seen journal to recover a delivery interrupted before the comment ID was marked. |
| Tracker inbox and API | `tracker-item.template.json` checks title, source, tags, notes and acceptance criteria. The normal and crash-recovery drains share validation and retain failed batches for retry. |
| Orchestrator chat | `chat-request.template.json` identifies the turn in the inbox. `chat-reply.schema.json` defines the return stream. The first sequence is zero. Writers and readers require contiguous chunks and a boolean final marker. |
| Activity and peer posts | `activity.template.json` defines required fields by event type. File consumers process complete UTF-8 records. A terminal event needs an explicit status. Worker output in the activity display remains a preview. |
| Worker launch | `launch.template.json` carries the brief path and its SHA-256 in the launch notice. Codex App delivery requires a thread ID and a turn ID. |
| Prompt review | `review-prompt.schema.json` carries the full agent prompt, original byte count and SHA-256. The existing key remains available for deduplication. |

Run `python templates/transfer-v1/audit_routes.py` to find unreviewed source files that reference the named transports, inbox paths and transfer APIs. It scans tracked and nonignored source, including pending worktree changes. Its groups name the tests for each route. A zero means every matching source file was reviewed and the named test files exist. Run those tests to verify behavior.
