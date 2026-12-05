// Static structural tests for the vendored one-turn-wave dispatch template.
// The template is a Workflow script (runs inside the Claude Code harness runtime),
// exercised below with the public CLI and a controlled agent transport.
import test from 'node:test';
import assert from 'node:assert';
import { readFileSync } from 'node:fs';
import { join, dirname } from 'node:path';
import { fileURLToPath } from 'node:url';
import flatHost from '../skills/buildsystem/flat-host.cjs';

const src = readFileSync(join(dirname(fileURLToPath(import.meta.url)), '..', 'skills', 'buildsystem', 'wave-flat-dispatch.template.mjs'), 'utf8');

test('host-backed flat wave verifies batches directly before and after repair', async t => {
  const { mkdtempSync, writeFileSync, rmSync } = await import('node:fs');
  const { tmpdir } = await import('node:os');
  const { spawnSync } = await import('node:child_process');
  const cli = fileURLToPath(new URL('../bin/cli.js', import.meta.url));
  const work = mkdtempSync(join(tmpdir(), 'flat host '));
  t.after(() => rmSync(work, { recursive: true, force: true }));
  writeFileSync(join(work, 'gate.cjs'), [
    "const fs = require('node:fs');",
    "const n = process.argv[2];",
    "const code = n === '1' && fs.readFileSync('b.py','utf8') !== 'ready' ? 7 : 0;",
    "fs.appendFileSync('exits-' + n, code + '\\n');",
    "if (code) console.log('FAILED b.py::readiness');",
    'process.exit(code);',
  ].join('\n'));
  for (const mode of ['clean', 'fixed', 'ineffective', 'second repair', 'missing repaired file', 'scalar', 'scalar with checks']) {
    const scalar = mode.startsWith('scalar');
    const commands = ['node gate.cjs 0', 'node gate.cjs 1', 'node gate.cjs 2'];
    writeFileSync(join(work, 'b.py'), mode === 'clean' ? 'ready' : 'before');
    for (let i = 0; i < commands.length; i++) writeFileSync(join(work, 'exits-' + i), '');
    const item = { slug: 'b', ownsFiles: ['b.py'], prompt: 'build' };
    if (mode === 'missing repaired file' || mode === 'scalar with checks') item.selfCheckCmd = 'node --version';
    const manifest = { workDir: work, items: [{ slug: 'a', prompt: 'build', ownsFiles: ['a.py'] }, item],
      repairCap: mode === 'second repair' ? 2 : 1, requireAdversarialReview: false, git: { branch: 'fixture', expectTopLevel: work },
      ...(scalar ? { testCmd: commands[1] } : { testCmds: commands }) };
    const labels = [];
    const seat = async (prompt, opts) => {
      labels.push(opts.label);
      let report;
      if (opts.phase === 'Build') report = { slug: opts.label.slice(6), wrote: false, filesWritten: [] };
      else if (opts.label === 'verify:integrate' && mode === 'scalar') {
        const first = spawnSync(process.execPath, ['gate.cjs', '1'], { cwd: work });
        assert.equal(first.status, 7);
        report = { green: false, failed: null, passed: null, failingItems: ['b'], detail: first.stdout.toString() };
      } else if (opts.label === 'verify:integrate' && scalar) {
        const encoded = prompt.split('\n').at(-2);
        const child = spawnSync(process.execPath, [cli, 'wave', 'check', 'self', '--manifest', '-', '--url-encoded'],
          { input: encoded, encoding: 'utf8' });
        assert.equal(child.status, 1, child.stderr);
        report = { selfCheckReceipt: child.stdout };
      } else if (opts.label === 'repair:b') {
        const ineffective = mode === 'ineffective' || (mode === 'second repair' && labels.filter(l => l === 'repair:b').length === 1);
        writeFileSync(join(work, 'b.py'), ineffective ? 'still broken' : 'ready');
        report = { slug: 'b', wrote: true, filesWritten: mode === 'missing repaired file' ? ['absent.txt'] : ['b.py'] };
      } else if (opts.phase === 'Ship') report = { committed: false, pushed: false, receipt: '' };
      else assert.fail('unexpected model dispatch ' + opts.label);
      return { report, outputTokens: 1 };
    };
    const report = await flatHost.runFlatWave(manifest, seat, () => {});
    const green = !['ineffective', 'missing repaired file'].includes(mode);
    const expected = ['build:a', 'build:b'];
    if (scalar) expected.push('verify:integrate');
    const repairs = mode === 'clean' ? 0 : mode === 'second repair' ? 2 : 1;
    expected.push(...Array(repairs).fill('repair:b'));
    if (mode === 'clean') assert.equal(report.repairsUsed, 0);
    if (green) expected.push('ship:batched');
    assert.deepEqual(labels, expected);
    assert.equal(report.mergeReady, green);
    assert.equal(report.ship !== null, green);
    const exits = [...Array(repairs).fill(7), mode === 'ineffective' ? 7 : 0];
    assert.equal(readFileSync(join(work, 'exits-1'), 'utf8'), exits.join('\n') + '\n');
    if (!scalar) {
      for (const i of [0, 2]) assert.equal(readFileSync(join(work, 'exits-' + i), 'utf8'), '0\n'.repeat(repairs + 1));
    }
    if (mode === 'missing repaired file') assert.deepEqual(report.selfCheck.b.missingFiles, ['absent.txt']);
  }
});

test('meta block is a pure literal export', () => {
  assert.match(src, /export const meta = \{/);
  assert.match(src, /name: 'wave-flat-dispatch'/);
});

test('no runtime-breaking calls (Date.now/Math.random unavailable in workflow scripts)', () => {
  assert.ok(!src.includes('Date.now('), 'Date.now() breaks workflow resume');
  assert.ok(!src.includes('Math.random('), 'Math.random() breaks workflow resume');
});

test('args parse-if-string defense present', () => {
  assert.match(src, /typeof A === 'string'/);
});

test('preflight disjoint-ownership guard aborts before Build', () => {
  assert.ok(src.includes("'ownership_overlap'"), 'ownership_overlap abort missing');
  assert.ok(src.indexOf('ownership_overlap') < src.indexOf("phase('Build')"),
    'guard must precede the Build fan-out');
});

test('safety brake and cost ceiling are wired', () => {
  assert.ok(src.includes('A.brake'), 'brake gate missing');
  assert.ok(src.toLowerCase().includes('ceiling'), 'cost-ceiling support missing');
});

test('real-repo ship guard hard-fails on bad expectTopLevel', () => {
  assert.ok(src.includes('expectTopLevel') && src.includes('bad_expectTopLevel'));
});

test('no personal or private paths ship in the template', () => {
  assert.ok(!/C:[\/]+Users|conductor3|matt8/i.test(src), 'private path leaked into shipped template');
});

test('selfCheckCmd per-item validation support present', () => {
  assert.ok(src.includes('selfCheckCmd'), 'selfCheckCmd field missing');
  assert.ok(src.includes("it.selfCheckCmd"), 'selfCheckCmd usage missing');
  assert.ok(src.includes("'Self-Check'"), 'Self-Check phase missing');
});

test('build-report existence check code present', () => {
  assert.ok(src.includes('filesWritten'), 'filesWritten validation missing');
  assert.ok(src.includes('selfCheckResults'), 'selfCheckResults tracking missing');
});

test('tail-cap output requirement in verify agents', () => {
  assert.ok(src.includes('tail -n 40'), 'output tail-cap instruction missing');
});

test('pipefail / EXIT CODE handling documented', () => {
  assert.ok(src.includes('EXIT CODE'), 'EXIT CODE requirement missing');
  assert.ok(src.includes('set -o pipefail'), 'pipefail guidance missing');
});

test('absolute path requirement in worker prompts', () => {
  assert.ok(src.includes('absolute paths'), 'absolute path requirement missing in worker prompt');
  assert.ok(src.includes('IMPORTANT: All file writes MUST use absolute paths'), 'absolute path requirement not emphasized');
});

test('selfCheckCmd and postBuild do not use Date.now/Math.random', () => {
  const selfCheckSection = src.substring(src.indexOf("'Self-Check'"), src.indexOf("'Integrate'"));
  const postBuildSection = src.substring(src.indexOf("'PostBuild'"), src.indexOf("'Ship'"));
  assert.ok(!selfCheckSection.includes('Date.now('), 'Date.now() in selfCheck phase');
  assert.ok(!selfCheckSection.includes('Math.random('), 'Math.random() in selfCheck phase');
  assert.ok(!postBuildSection.includes('Date.now('), 'Date.now() in postBuild phase');
  assert.ok(!postBuildSection.includes('Math.random('), 'Math.random() in postBuild phase');
});

test('deterministic label counter used instead of random', () => {
  assert.ok(src.includes('_labelCounter'), 'deterministic counter missing');
  assert.ok(src.includes('nextLabel'), 'nextLabel function missing');
  assert.ok(!src.includes('Math.random()'), 'Math.random() should not appear');
});

test('existing backward compatibility: single testCmd still works', () => {
  assert.ok(src.includes('testCmd:'), 'single testCmd support removed');
  assert.ok(src.includes('verify('), 'verify function still exists');
});

// ============================================================================
// FIX 1: Repair prompt with targeted-tests + run-once-to-file directives
// ============================================================================
test('FIX 1: repair prompt contains targeted-tests directive (latency fix #1)', () => {
  assert.ok(src.includes('TARGETED TEST DISCIPLINE'), 'TARGETED TEST DISCIPLINE directive missing');
  assert.ok(src.includes('You own these files'), 'owned files listing missing from repair prompt');
  assert.ok(src.includes('Identify which test files/tests exercise your owned files'), 'targeted tests identification missing');
  assert.ok(src.includes('never the full union suite'), 'full suite prohibition missing');
});

test('FIX 1: repair prompt contains run-once-to-file directive (latency fix #1)', () => {
  assert.ok(src.includes('RUN-ONCE-TO-FILE'), 'RUN-ONCE-TO-FILE directive missing');
  assert.ok(src.includes('/tmp/repair-output.log'), 'output file name missing');
  assert.ok(src.includes('never re-run the suite'), 'no-rerun guidance missing');
  assert.ok(src.includes('Read the file to see results'), 'read file instead of rerun missing');
});

// ============================================================================
// FIX 2: Per-agent timebox support
// ============================================================================
test('FIX 2: agentTimeboxNote parameter documented (latency fix #2)', () => {
  assert.ok(src.includes('agentTimeboxNote'), 'agentTimeboxNote parameter missing from args docs');
  assert.ok(src.includes('wall-clock budget'), 'timebox description missing');
  assert.ok(src.includes('backward-compatible'), 'backward compatibility note missing');
});

test('FIX 2: timeboxLine() helper function defined (latency fix #2)', () => {
  assert.ok(src.includes('function timeboxLine()'), 'timeboxLine() helper missing');
  assert.ok(src.includes('TIMEBOX_MINUTES'), 'TIMEBOX_MINUTES constant missing');
  assert.ok(src.includes('remaining work exceeds'), 'timebox guidance text missing');
});

test('FIX 2: Build phase includes timebox line when agentTimeboxNote set (latency fix #2)', () => {
  const buildSection = src.substring(src.indexOf("phase('Build')"), src.indexOf("phase('Self-Check')"));
  assert.ok(buildSection.includes('timeboxLine()'), 'timeboxLine() call missing from Build phase');
});

test('FIX 2: Repair phase includes timebox line when agentTimeboxNote set (latency fix #2)', () => {
  const repairSection = src.substring(src.indexOf("const repairPrompt"), src.indexOf("return agent(repairPrompt"));
  assert.ok(repairSection.includes('timeboxLine()'), 'timeboxLine() call missing from Repair phase');
});

test('FIX 2: Repair targets capped at 3 items when timebox is set (latency fix #2)', () => {
  assert.ok(src.includes('TIMEBOX_MINUTES && targets.length > 3'), 'timebox-conditional cap missing');
  assert.ok(src.includes('targets = targets.slice(0, 3)'), 'top-3 slice missing');
  assert.ok(src.includes('deferredItems.push'), 'deferred items tracking missing');
  assert.ok(src.includes('repair round'), 'repair round capping message missing');
});

test('FIX 2: timebox line only added when agentTimeboxNote is set (backward compat)', () => {
  assert.ok(src.includes('if (!TIMEBOX_MINUTES) return'), 'conditional return for absent timebox missing');
  assert.ok(src.includes('return `\\n'), 'conditional newline prefix missing');
});

// ============================================================================
// CENTER-VERIFICATION: Adversarial Review Phase
// ============================================================================
test('requireAdversarialReview parameter documented in args', () => {
  assert.ok(src.includes('requireAdversarialReview: boolean | null'), 'requireAdversarialReview parameter not documented');
  assert.ok(src.includes('when truthy, after integration green'), 'trigger condition not documented');
});

test('adversarialReview block exists and is gated on args', () => {
  // ADVERSARIAL_REVIEW now consumes manifest-provided A.requireAdversarialReview (resolved in Python)
  assert.ok(src.includes("const ADVERSARIAL_REVIEW = typeof A.requireAdversarialReview === 'boolean' ? A.requireAdversarialReview : true"), 'ADVERSARIAL_REVIEW constant with manifest consumption missing');
  assert.ok(src.includes("if (ADVERSARIAL_REVIEW && ADVERSARIAL_REVIEW_MODE === 'blocking' && v && v.green)"), 'gate condition missing');
  assert.ok(src.includes("phase('AdversarialReview')"), 'AdversarialReview phase missing');
});

test('adversarialReview uses refute-oriented prompt', () => {
  assert.ok(src.includes('CONTRACT REFUTATION review'), 'REFUTATION prompt missing');
  assert.ok(src.includes('Try to construct a concrete input, scenario'), 'refutation strategy missing');
  assert.ok(src.includes('VIOLATES its stated contract'), 'violation keyword missing');
  assert.ok(src.includes('You are NOT running tests'), 'test-warning missing');
  assert.ok(src.includes('reason about the specification and the code'), 'reasoning directive missing');
});

test('adversarialReview spawns reviewer agents in parallel per item', () => {
  assert.ok(src.includes('await parallel('), 'parallel call missing in review phase');
  const reviewSection = src.substring(src.indexOf('if (ADVERSARIAL_REVIEW'), src.indexOf("phase('Report')"));
  assert.ok(reviewSection.includes('(built || []).filter(Boolean).map'), 'item iteration missing from review phase');
  assert.ok(reviewSection.includes("model: 'haiku'"), 'haiku model not specified for reviewers');
});

test('adversarialReview collects contract findings for holds=false items', () => {
  assert.ok(src.includes('contractFindings'), 'contractFindings tracking missing');
  assert.ok(src.includes('if (!r.holds)'), 'holds check missing');
  assert.ok(src.includes('contractFindings.push'), 'findings collection missing');
  assert.ok(src.includes('breakingScenario'), 'breakingScenario field missing');
});

test('adversarialReview result schema has holds and breakingScenario fields', () => {
  const reviewSection = src.substring(src.indexOf('if (ADVERSARIAL_REVIEW'), src.indexOf("phase('Report')"));
  assert.ok(reviewSection.includes("holds: { type: 'boolean' }"), 'holds schema missing');
  assert.ok(reviewSection.includes("breakingScenario: { type: 'string' }"), 'breakingScenario schema missing');
  assert.ok(reviewSection.includes("required: ['slug', 'holds', 'breakingScenario']"), 'required fields not listed');
});

test('adversarialReview tokens tracked separately', () => {
  assert.ok(src.includes('const reviewStart = budget.spent()'), 'review token tracking start missing');
  assert.ok(src.includes('adversarialReviewOut = budget.spent() - reviewStart'), 'review token tracking end missing');
  assert.ok(src.includes('adversarialReviewOut'), 'adversarialReviewOut variable missing');
});

test('contractFindings included in report result', () => {
  const reportSection = src.substring(src.indexOf("const result = {"), src.indexOf('log(`DONE'));
  assert.ok(reportSection.includes('contractFindings:'), 'contractFindings field missing from result');
  assert.ok(reportSection.includes('contractFindings.length > 0 ? contractFindings : null'), 'null-when-empty logic missing');
});

test('contractFindings added to all early-return paths (ceiling/brake aborts)', () => {
  // Check that ceiling-exceeded returns include contractFindings
  const ceilingReturns = src.match(/contractFindings: (contractFindings\.length > 0 \? contractFindings : null|null)/g);
  assert.ok(ceilingReturns && ceilingReturns.length >= 3, 'contractFindings not in all return paths (expected >=3 occurrences)');
});

test('adversarialReview standing default enabled: absent A.requireAdversarialReview defaults to true', () => {
  // Standing default flip: when A.requireAdversarialReview is not set, defaults to true (enabled).
  // Set explicit false to disable.
  assert.ok(src.includes("if (ADVERSARIAL_REVIEW && ADVERSARIAL_REVIEW_MODE === 'blocking' && v && v.green)"), 'gating condition missing');
  // Verify the gate uses the ADVERSARIAL_REVIEW constant (now consuming manifest field with true default)
  assert.ok(src.includes("const ADVERSARIAL_REVIEW = typeof A.requireAdversarialReview === 'boolean' ? A.requireAdversarialReview : true"), 'ADVERSARIAL_REVIEW constant with true default not found');
});

test('adversarialReview backward-compatible: all existing assertions still pass', () => {
  // Spot-check a few key existing assertions to ensure nothing was broken
  assert.match(src, /export const meta = \{/);
  assert.ok(src.includes('BUILD'), 'BUILD phase description missing');
  assert.ok(src.includes('await parallel('), 'parallel utility missing');
  assert.ok(!src.includes('Date.now('), 'Date.now() not allowed');
  assert.ok(!src.includes('Math.random('), 'Math.random() not allowed');
});

test('adversarialReview log message includes contract violations count', () => {
  assert.ok(src.includes('contractViolations=${contractFindings.length}'), 'contract violations count missing from log');
});

// ============================================================================
// LEVER 1 (token): repair worker gets ONLY failing-suite verdict + own diff,
// NOT the full prior build context. May read owned files + named contract only.
// ============================================================================
test('LEVER 1: repair prompt has SCOPED REPAIR CONTEXT (cache-read tax fix)', () => {
  assert.ok(src.includes('SCOPED REPAIR CONTEXT'), 'SCOPED REPAIR CONTEXT block missing');
  assert.ok(src.includes('the diff of YOUR OWN files'), 'own-diff scoping missing');
  assert.ok(src.includes('Do NOT re-read the whole prior build'), 'no-full-context directive missing');
});

test('LEVER 1: repair prompt directs worker to diff ONLY its owned files', () => {
  assert.ok(src.includes('git -C ${WORK} diff --'), 'git diff of owned files command missing');
  assert.ok(src.includes('(your owned files only)'), 'owned-files-only qualifier missing');
});

test('LEVER 1: repair worker may read owned files + named contract, not the whole build', () => {
  assert.ok(src.includes('the named contract'), 'named-contract read allowance missing');
  assert.ok(src.includes("do NOT read sibling workers' files or dump the whole build"), 'sibling/full-build prohibition missing');
});

test('LEVER 1: old full-context invitation is removed', () => {
  assert.ok(!src.includes('read sibling files and the full contract/specs'),
    'old "read sibling files and the full contract/specs" invitation must be gone');
});

test('LEVER 1: repair still edits only owned files (behavior preserved)', () => {
  assert.ok(src.includes('Fix ONLY your owned files with Edit/Write'), 'owned-files edit restriction missing');
  // existing latency-fix blocks must remain intact (backward compatible)
  assert.ok(src.includes('TARGETED TEST DISCIPLINE'), 'TARGETED TEST DISCIPLINE removed by LEVER 1');
  assert.ok(src.includes('RUN-ONCE-TO-FILE'), 'RUN-ONCE-TO-FILE removed by LEVER 1');
});

// ============================================================================
// LEVER 2 (wall-clock): adversarialReviewMode blocking|concurrent-note lets the
// orchestrator overlap the refutation with the CI-wait window.
// ============================================================================
test('LEVER 2: adversarialReviewMode documented in args', () => {
  assert.ok(src.includes("adversarialReviewMode: 'blocking' | 'concurrent-note' | null"),
    'adversarialReviewMode arg not documented');
  assert.ok(src.includes('gate MERGE (not CI)'), 'MERGE-not-CI gate semantics not documented');
});

test('LEVER 2: mode constant defaults to blocking (backward compatible)', () => {
  assert.ok(src.includes("const ADVERSARIAL_REVIEW_MODE = A.adversarialReviewMode === 'concurrent-note' ? 'concurrent-note' : 'blocking'"),
    'ADVERSARIAL_REVIEW_MODE constant with default-blocking missing');
});

test('LEVER 2: blocking gate runs the inline review only in blocking mode', () => {
  assert.ok(src.includes("if (ADVERSARIAL_REVIEW && ADVERSARIAL_REVIEW_MODE === 'blocking' && v && v.green)"),
    'blocking-mode gate on inline review missing');
});

test('LEVER 2: concurrent-note branch defers review and flags pending', () => {
  assert.ok(src.includes("if (ADVERSARIAL_REVIEW && ADVERSARIAL_REVIEW_MODE === 'concurrent-note' && v && v.green)"),
    'concurrent-note branch missing');
  assert.ok(src.includes('let adversarialReviewPending = false'), 'adversarialReviewPending declaration missing');
  assert.ok(src.includes('adversarialReviewPending = true'), 'pending flag not set in concurrent-note mode');
});

test('LEVER 2: result exposes mode + pending flag for the orchestrator', () => {
  const reportSection = src.substring(src.indexOf('const result = {'), src.indexOf('log(`DONE'));
  assert.ok(reportSection.includes('adversarialReviewMode: ADVERSARIAL_REVIEW ? ADVERSARIAL_REVIEW_MODE : null'),
    'adversarialReviewMode not in result');
  assert.ok(reportSection.includes('adversarialReviewPending'), 'adversarialReviewPending not in result');
});

test('LEVER 2: report note documents the CI/review overlap protocol', () => {
  assert.ok(src.includes('gating MERGE (not CI) on contractFindings'), 'overlap gate note missing');
  assert.ok(src.includes('overlapping the review with the CI-wait window'), 'overlap description missing');
});

test('LEVER 2: mergeReady still reflects integration-green only (unchanged)', () => {
  assert.ok(src.includes('mergeReady: !!(v && v.green)'), 'mergeReady semantics changed unexpectedly');
});

// ============================================================================
// VERIFICATION POLICY: resolved by Python, consumed by JS (no recomputation)
// ============================================================================
test('verificationTier parameter documented in args', () => {
  assert.ok(src.includes('verificationTier: number | null'), 'verificationTier parameter not documented');
  assert.ok(src.includes('backend verification tier'), 'tier description missing');
  assert.ok(src.includes('driver/verification_policy.py'), 'source-of-truth reference missing');
});

test('policy is resolved in Python and consumed in JS (no JS recomputation)', () => {
  // The tierPolicy function has been DELETED. Policy is resolved in Python
  // (build_manifest_item) and carried as literal manifest fields (repairCap,
  // requireAdversarialReview, spotCheckFrac, validateAllJson). JS consumes them.
  assert.ok(!src.includes('function tierPolicy(tier)'), 'tierPolicy function should be DELETED (policy resolved in Python)');
  assert.ok(src.includes('source of truth: driver/verification_policy.py'), 'Python source reference missing');
  assert.ok(src.includes('JS consumes them directly'), 'consumption note missing');
});

test('manifest field consumption: CAP reads A.repairCap with fallback', () => {
  assert.ok(src.includes("const CAP = typeof A.repairCap === 'number' ? A.repairCap : 1"),
    'CAP should consume A.repairCap with tier-1 default 1');
});

test('manifest field consumption: ADVERSARIAL_REVIEW reads A.requireAdversarialReview with fallback', () => {
  assert.ok(src.includes("const ADVERSARIAL_REVIEW = typeof A.requireAdversarialReview === 'boolean' ? A.requireAdversarialReview : true"),
    'ADVERSARIAL_REVIEW should consume A.requireAdversarialReview with default true');
});

test('tier-1/absent manifest fields yield tier-1 defaults (backward compat)', () => {
  // When the manifest does NOT include repairCap/requireAdversarialReview (legacy),
  // the template defaults to tier-1 behavior: CAP=1, ADVERSARIAL_REVIEW=true (enabled by default).
  const tierLogic = src.substring(src.indexOf('const CAP'), src.indexOf('const ADVERSARIAL_REVIEW_MODE'));
  assert.ok(tierLogic.includes("typeof A.repairCap === 'number' ? A.repairCap : 1"), 'CAP fallback to 1 missing');
  assert.ok(tierLogic.includes("typeof A.requireAdversarialReview === 'boolean' ? A.requireAdversarialReview : true"), 'ADVERSARIAL_REVIEW fallback missing');
});


test('policy comment documents that JS no longer recomputes (no drift trap)', () => {
  assert.ok(src.includes('no recomputation'), 'recomputation statement missing');
  assert.ok(src.includes('no drift'), 'drift trap reference missing');
  assert.ok(src.includes('literal manifest fields'), 'manifest field reference missing');
});

// ============================================================================
// BUG FIX 1: TDZ ReferenceError — declarations must precede while loop
// ============================================================================
test('TDZ fix: contractFindings declared before while loop', () => {
  const beforeWhile = src.substring(src.indexOf("phase('Repair')"), src.indexOf('while (v && !v.green'));
  assert.ok(beforeWhile.includes('let contractFindings = []'), 'contractFindings must be declared before while loop');
  const whileIdx = src.indexOf('while (v && !v.green');
  const declIdx = src.indexOf('let contractFindings = []');
  assert.ok(declIdx < whileIdx, 'contractFindings declaration must precede while loop');
});

test('TDZ fix: adversarialReviewOut declared before while loop', () => {
  const beforeWhile = src.substring(src.indexOf("phase('Repair')"), src.indexOf('while (v && !v.green'));
  assert.ok(beforeWhile.includes('let adversarialReviewOut = 0'), 'adversarialReviewOut must be declared before while loop');
  const whileIdx = src.indexOf('while (v && !v.green');
  const declIdx = src.indexOf('let adversarialReviewOut = 0');
  assert.ok(declIdx < whileIdx, 'adversarialReviewOut declaration must precede while loop');
});

test('TDZ fix: adversarialReviewPending declared before while loop', () => {
  const beforeWhile = src.substring(src.indexOf("phase('Repair')"), src.indexOf('while (v && !v.green'));
  assert.ok(beforeWhile.includes('let adversarialReviewPending = false'), 'adversarialReviewPending must be declared before while loop');
  const whileIdx = src.indexOf('while (v && !v.green');
  const declIdx = src.indexOf('let adversarialReviewPending = false');
  assert.ok(declIdx < whileIdx, 'adversarialReviewPending declaration must precede while loop');
});

test('TDZ fix: no duplicate declarations after while loop', () => {
  const afterRepairLabel = src.substring(src.indexOf("// -------- Adversarial Review"));
  assert.ok(!afterRepairLabel.startsWith("let contractFindings = []"), 'no duplicate contractFindings declaration');
  assert.ok(!afterRepairLabel.includes("let adversarialReviewOut = 0\nlet adversarialReviewPending"), 'no duplicate declarations in review section');
});

// ============================================================================
// BUG FIX 3: Standing default flip — ADVERSARIAL_REVIEW defaults to true
// ============================================================================
test('Standing default flip: manifest omitting requireAdversarialReview enables adversarial review', () => {
  // When A.requireAdversarialReview is undefined/absent, ADVERSARIAL_REVIEW defaults to true.
  // This means adversarial review runs by default (if integration green and blocking mode).
  assert.ok(src.includes("const ADVERSARIAL_REVIEW = typeof A.requireAdversarialReview === 'boolean' ? A.requireAdversarialReview : true"),
    'Default must be true so omitted flag enables adversarial review');
});

test('Standing default flip: explicit false disables adversarial review', () => {
  // When A.requireAdversarialReview is explicitly false, ADVERSARIAL_REVIEW is false (review disabled).
  const constant = "const ADVERSARIAL_REVIEW = typeof A.requireAdversarialReview === 'boolean' ? A.requireAdversarialReview : true";
  assert.ok(src.includes(constant), 'ternary must evaluate A.requireAdversarialReview if boolean (including false)');
});

test('wave integration grades the CLI receipt and ignores an agent verdict', async t => {
  const { mkdtempSync, writeFileSync, rmSync } = await import('node:fs');
  const { tmpdir } = await import('node:os');
  const { spawnSync } = await import('node:child_process');
  const work = mkdtempSync(join(tmpdir(), 'wave-receipt-'));
  t.after(() => rmSync(work, { recursive: true, force: true }));
  const cli = join(dirname(fileURLToPath(import.meta.url)), '..', 'bin', 'cli.js');
  const logfile = join(work, 'stdout.txt');
  const Workflow = Object.getPrototypeOf(async () => {}).constructor;
  const run = new Workflow('args', 'agent', 'parallel', 'phase', 'log', 'budget',
    src.replace('export const meta', 'const meta'));
  const cmd = 'python tools/ci_shard_runner.py 0 4';
  const args = { workDir: work, testCmd: cmd, items: [{ slug: 'a', prompt: 'write a note', ownsFiles: ['a.txt'] }],
    repairCap: 0, requireAdversarialReview: false };
  for (const [line, expected] of [
    ['AESOP_SHARD_COUNT mode=unittest expected=3 ran=2 skipped=1', true],
    ['AESOP_SHARD_COUNT mode=unittest expected=3 ran=1 skipped=1', false],
  ]) {
    writeFileSync(logfile, line + '\n');
    const calls = [];
    const agent = async (prompt, opts) => {
      calls.push(opts.phase);
      if (opts.phase === 'Build') return { slug: 'a', filesWritten: ['a.txt'], wrote: true };
      assert.equal(opts.phase, 'Integrate');
      assert.match(prompt, /aesop wave check shard/);
      assert.deepEqual(opts.schema.required, ['receipt', 'failingItems', 'detail']);
      const r = spawnSync(process.execPath, [cli, 'wave', 'check', 'shard', '--log', logfile,
        '--exit-code', '0', '--mode', 'unittest'], { encoding: 'utf8' });
      assert.equal(r.status, expected ? 0 : 1, r.stderr);
      return { receipt: r.stdout, green: !expected, passed: 999, detail: 'fixture receipt', failingItems: [] };
    };
    const report = await run(args, agent, jobs => Promise.all(jobs.map(j => j())), () => {}, () => {}, { spent: () => 0 });
    assert.deepEqual(calls, ['Build', 'Integrate']);
    assert.deepEqual(report.integration, { green: expected, passed: expected ? 2 : null,
      failed: expected ? 0 : null, skipped: expected ? 1 : null });
    assert.equal(report.mergeReady, expected);
  }
  for (const receipt of ['', '{"exitCode":0}']) {
    const calls = [];
    const report = await run({ ...args, repairCap: 1 }, async (_, opts) => {
      calls.push(opts.label);
      if (opts.phase === 'Build') return { slug: 'a', filesWritten: [], wrote: false };
      return { receipt, failingItems: ['a'], detail: 'unconfirmed owner' };
    }, jobs => Promise.all(jobs.map(j => j())), () => {}, () => {}, { spent: () => 0 });
    assert.equal(report.mergeReady, false);
    assert.equal(report.repairsUsed, 0);
    assert.deepEqual(calls, ['build:a', 'verify:integrate']);
  }
});

test('self-checks bind process and filesystem evidence to manifest slugs through integration', async t => {
  const { mkdtempSync, writeFileSync, existsSync, mkdirSync, rmSync } = await import('node:fs');
  const { tmpdir } = await import('node:os');
  const { spawnSync } = await import('node:child_process');
  const work = mkdtempSync(join(tmpdir(), 'aesop self checks '));
  t.after(() => rmSync(work, { recursive: true, force: true }));
  mkdirSync(join(work, 'commands'));
  const cli = join(dirname(fileURLToPath(import.meta.url)), '..', 'bin', 'cli.js');
  const Workflow = Object.getPrototypeOf(async () => {}).constructor;
  const run = new Workflow('args', 'agent', 'parallel', 'phase', 'log', 'budget',
    src.replace('export const meta', 'const meta'));
  const bash = process.platform === 'win32' ? join(process.env.ProgramFiles, 'Git', 'bin', 'bash.exe') : 'bash';
  const quotePath = path => "'" + path.replaceAll('\\', '/').replaceAll("'", "'\\''") + "'";
  const slugs = ['seven', 'absent', 'control'];
  const outputs = ['seven.txt', "missing file's name.txt", 'control.txt'];
  const items = slugs.map((slug, i) => ({
    slug, ownsFiles: [outputs[i]], workDir: join(work, 'commands'), prompt: 'build',
    selfCheckCmd: i === 0 ? 'node check.cjs' : 'test -f check.cjs',
  }));
  const postBuild = { afterItems: ['control'], cmd: 'node -e "require(\'fs\').writeFileSync(\'post-ran\',\'yes\')"' };
  const args = { workDir: work, items, testCmd: 'node --version', repairCap: 0,
    requireAdversarialReview: false, git: { branch: 'fixture', expectTopLevel: work }, postBuild };
  const parallel = jobs => Promise.all(jobs.map(j => j())).then(rows => rows.reverse());
  for (const mode of ['red', 'repair', 'receipt lost', 'partial receipt', 'swapped', 'green']) {
    writeFileSync(join(work, 'commands', 'check.cjs'), 'process.exit(7)');
    rmSync(join(work, outputs[1]), { force: true });
    rmSync(join(work, 'post-ran'), { force: true });
    const calls = [], repaired = [], batches = [];
    const manifest = { ...args, repairCap: ['repair','partial receipt','receipt lost'].includes(mode) ? 1 : 0 };
    if (mode === 'green') {
      manifest.testCmds = [
        `node -e "const fs=require('fs'); fs.readFileSync('post-ran'); fs.writeFileSync('first-suite','ok')"`,
        `node -e "require('fs').readFileSync('first-suite')"`,
      ];
      manifest.postBuild = { ...postBuild, afterItems: slugs };
    }
    else manifest.postBuild = { ...postBuild, afterItems: ['absent', 'control'] };
    const agent = async (prompt, opts) => {
      calls.push(opts.label);
      const slug = opts.label.split(':').at(-1), i = slugs.indexOf(slug);
      if (opts.phase === 'Build' || opts.label.startsWith('repair:')) {
        if (opts.phase === 'Repair') repaired.push(slug);
        if (i !== 1 || mode === 'green' || opts.phase === 'Repair') writeFileSync(join(work, outputs[i]), 'built');
        if (i === 0 && (mode === 'green' || opts.phase === 'Repair')) {
          writeFileSync(join(work, 'commands', 'check.cjs'), 'process.exit(0)');
        }
        // A wrong model-echoed slug and reversed completion order must not change attribution.
        return { slug: slugs[(i + 1) % 3], wrote: true, filesWritten: [outputs[i]], note: '' };
      }
      if (opts.phase === 'Ship') return { committed: false, pushed: false, note: 'fixture' };
      assert.ok(['Integrate', 'Repair'].includes(opts.phase), opts.label);
      // One integration relay per attempt: testCmds run inside this single batch, never as sibling agents.
      const match = /aesop wave check self --manifest - --url-encoded --bash "\$BASH" <<'AESOP_CHECKS'\n[^\n]+\nAESOP_CHECKS/.exec(prompt);
      assert.ok(match, 'integration must carry the batch command');
      const script = `function aesop() { ${quotePath(process.execPath)} ${quotePath(cli)} "$@"; }\n${match[0]}`;
      const proc = spawnSync(bash, ['-c', script], { cwd: work, encoding: 'utf8' });
      assert.ok([0, 1].includes(proc.status), JSON.stringify({ status: proc.status, error: proc.error?.message, stderr: proc.stderr, stdout: proc.stdout }));
      const receipt = JSON.parse(proc.stdout);
      batches.push(receipt);
      if (mode === 'swapped') {
        [receipt.checks.seven, receipt.checks.absent] = [receipt.checks.absent, receipt.checks.seven];
      }
      // Array receipts (testCmds) carry one zero-based row per command; scalar testCmd keeps `integration`.
      const rows = Array.isArray(receipt.integrations) ? receipt.integrations : [receipt.integration];
      const cmds = manifest.testCmds ?? [manifest.testCmd];
      assert.equal(rows.length, cmds.length, 'one integration row per command');
      rows.forEach((row, i) => {
        assert.equal(row.exitCode, 0, `integration row ${i} exit code`);
        if (Array.isArray(receipt.integrations)) {
          assert.equal(row.index, i, 'integration rows must be zero-based and in command order');
          assert.equal(row.command, cmds[i], 'integration row must carry its literal command');
        }
      });
      assert.deepEqual(opts.schema.required, ['selfCheckReceipt']);
      if (mode === 'partial receipt') {
        delete receipt.checks.absent;
        delete receipt.integration;
      }
      // A relay's free-form verdict is irrelevant, including for repair targeting.
      return { green: false, passed: 999, failed: 7, failingItems: ['control'],
        selfCheckReceipt: mode === 'receipt lost' ? '' : JSON.stringify(receipt) };
    };
    const report = await run(manifest, agent, parallel, () => {}, () => {}, { spent: () => 0 });
    assert.deepEqual(calls.filter(c => c.startsWith('selfcheck:')), []);
    assert.equal(batches.length, ['repair','partial receipt'].includes(mode) ? 2 : 1);
    assert.equal(report.mergeReady, ['repair', 'green'].includes(mode));
    assert.equal(calls.includes('ship:batched'), report.mergeReady);
    if (mode === 'green') assert.equal(calls.filter(x => x.startsWith('verify:integrate')).length, 1, 'testCmds batch is one relay, not one agent per command');
    if (mode === 'red') {
      assert.deepEqual(slugs.map(s => report.selfCheck[s].passed), [false, false, true]);
      assert.deepEqual(slugs.map(s => report.selfCheck[s].exitCode), [7, 0, 0]);
      assert.deepEqual(slugs.map(s => report.selfCheck[s].missingFiles), [[], [outputs[1]], []]);
      assert.deepEqual(calls, ['build:seven', 'build:absent', 'build:control', 'verify:integrate']);
    }
    if (mode === 'repair') assert.deepEqual(repaired.sort(), ['absent', 'seven']);
    if (mode === 'partial receipt') assert.deepEqual(repaired, ['seven']);
    if (mode === 'receipt lost') assert.equal(report.repairsUsed, 0);
    if (mode === 'receipt lost') assert.ok(slugs.every(s => !report.selfCheck[s].passed));
    if (mode === 'swapped') assert.deepEqual(slugs.map(s => report.selfCheck[s].passed), [false, false, true]);
    assert.equal(existsSync(join(work, 'post-ran')), ['green', 'repair'].includes(mode));
  }
});

test('integration gate: one relay runs three real commands; index-bound rows fail closed', async t => {
  const { mkdtempSync, writeFileSync, rmSync } = await import('node:fs');
  const { tmpdir } = await import('node:os');
  const { spawnSync } = await import('node:child_process');
  const work = mkdtempSync(join(tmpdir(), 'aesop integration gate '));
  t.after(() => rmSync(work, { recursive: true, force: true }));
  const cli = join(dirname(fileURLToPath(import.meta.url)), '..', 'bin', 'cli.js');
  const Workflow = Object.getPrototypeOf(async () => {}).constructor;
  const run = new Workflow('args', 'agent', 'parallel', 'phase', 'log', 'budget',
    src.replace('export const meta', 'const meta'));
  const bash = process.platform === 'win32' ? join(process.env.ProgramFiles, 'Git', 'bin', 'bash.exe') : 'bash';
  const quotePath = path => "'" + path.replaceAll('\\', '/').replaceAll("'", "'\\''") + "'";
  // One real script, three invocations: identical "all done" stdout, distinct index and exit code.
  const gateScript = join(work, 'gate.cjs');
  writeFileSync(gateScript, [
    "const fs = require('fs');",
    "const output = 'all done\\n';",
    "fs.appendFileSync('calls-' + process.argv[2], output);",
    "process.stdout.write(output);",
    "if (process.argv[4] && Number(process.argv[3])) {",
    "  if (fs.readFileSync('t_b.py', 'utf8') === 'READY = True') process.exit(0);",
    "  if (process.argv[4] === 'owned') console.error('FAILED t_b.py::test_example');",
    "}",
    'process.exit(Number(process.argv[3]));',
  ].join('\n'));
  const scenarios = [
    { name: '0,7,0 stays red and never ships, even when the relay claims green', codes: [0, 7, 0], expectGreen: false },
    { name: 'missing row stays red without code repair', codes: [0, 0, 0], cap: 1,
      tamper: r => { r.integrations.splice(1, 1); }, expectGreen: false },
    { name: 'owned exit 7 repairs only b', codes: [0, 7, 0], cap: 1, repairB: true, expectGreen: true },
    { name: 'unattributed exit 7 skips explicitly empty a and b repairs its file', codes: [0, 7, 0],
      cap: 1, fallbackFiles: [[], ['t_b.py']], repairB: true, expectGreen: true },
    { name: 'unattributed exit 7 keeps omitted ownership eligible', codes: [0, 7, 0],
      cap: 1, fallbackFiles: [undefined, ['t_b.py']], repairA: true, repairB: true, expectGreen: true },
    { name: 'unattributed exit 7 with all ownership explicitly empty stays red', codes: [0, 7, 0],
      cap: 2, fallbackFiles: [[], []], expectGreen: false },
    { name: 'missing sibling preserves owned exit 7', codes: [0, 7, 0], cap: 2, repairB: true,
      tamper: r => { r.integrations.splice(0, 1); }, expectGreen: false },
    { name: 'swapped rows fail closed', codes: [0, 0, 0], cap: 1,
      tamper: r => { [r.integrations[0], r.integrations[1]] = [r.integrations[1], r.integrations[0]]; }, expectGreen: false },
    { name: 'control 0,0,0 passes and ships', codes: [0, 0, 0], expectGreen: true },
  ];
  for (const sc of scenarios) {
    writeFileSync(join(work, 't_b.py'), 'READY = False');
    for (let i = 0; i < sc.codes.length; i++) rmSync(join(work, 'calls-' + i), { force: true });
    const diagnosis = sc.fallbackFiles ? ' unattributed' : sc.repairB ? ' owned' : '';
    const cmds = sc.codes.map((code, i) => `node ${quotePath(gateScript)} ${i} ${code}${diagnosis}`);
    const items = ['a', 'b'].map((slug, i) => {
      const files = sc.fallbackFiles ? sc.fallbackFiles[i] : [`t_${slug}.py`];
      return { slug, prompt: 'build', ...(files === undefined ? {} : { ownsFiles: files }) };
    });
    const args = { workDir: work, items, testCmds: cmds, repairCap: sc.cap ?? 0,
      requireAdversarialReview: false, git: { branch: 'fixture', expectTopLevel: work } };
    const calls = [], relays = [];
    const agent = async (prompt, opts) => {
      calls.push(opts.label);
      if (opts.phase === 'Build') return { slug: opts.label.slice(6), wrote: true, filesWritten: [], note: '' };
      if (opts.label.startsWith('repair:')) {
        if (sc.repairA && opts.label === 'repair:a') return { slug: 'a', wrote: false, filesWritten: [], note: '' };
        assert.equal(opts.label, 'repair:b', sc.name);
        assert.equal(sc.repairB, true, sc.name);
        writeFileSync(join(work, 't_b.py'), 'READY = True');
        return { slug: 'b', wrote: true, filesWritten: ['t_b.py'], note: '' };
      }
      if (opts.phase === 'Ship') return { committed: false, pushed: false, sha: '', receipt: '', note: 'fixture' };
      assert.ok(opts.label.startsWith('verify:'), opts.label);
      relays.push(prompt);
      const match = /aesop wave check self --manifest - --url-encoded --bash "\$BASH" <<'AESOP_CHECKS'\n[^\n]+\nAESOP_CHECKS/.exec(prompt);
      assert.ok(match, `${sc.name}: integration must carry the batch command`);
      const script = `function aesop() { ${quotePath(process.execPath)} ${quotePath(cli)} "$@"; }\n${match[0]}`;
      const proc = spawnSync(bash, ['-c', script], { cwd: work, encoding: 'utf8' });
      const codes = relays.length === 1 ? sc.codes : [0, 0, 0];
      assert.equal(proc.status, codes.every(code => code === 0) ? 0 : 1, proc.stderr);
      const receipt = JSON.parse(proc.stdout);
      if (sc.fallbackFiles && relays.length === 1) assert.deepEqual(receipt.integrations[1].failingItems, [], sc.name);
      assert.deepEqual(receipt.integrations.map(({ index, command, exitCode }) => ({ index, command, exitCode })),
        codes.map((exitCode, index) => ({ index, command: cmds[index], exitCode })),
        `${sc.name}: CLI must emit one zero-based row per integrationCmds entry`);
      sc.tamper?.(receipt);
      // The relay's own free-form verdict is always green here; grading must come from the receipt only.
      return { green: true, passed: 999, failed: 0, failingItems: [], detail: 'relay claims green',
        selfCheckReceipt: JSON.stringify(receipt) };
    };
    const report = await run(args, agent, jobs => Promise.all(jobs.map(j => j())), () => {}, () => {}, { spent: () => 0 });
    const expectedRepairs = [...(sc.repairA ? ['repair:a'] : []), ...(sc.repairB ? ['repair:b'] : [])];
    assert.deepEqual(calls.filter(label => label.startsWith('repair:')), expectedRepairs, sc.name);
    assert.equal(report.repairsUsed, expectedRepairs.length, sc.name);
    assert.equal(relays.length, sc.repairB ? 2 : 1, sc.name);
    for (let i = 0; i < cmds.length; i++) {
      assert.equal(readFileSync(join(work, 'calls-' + i), 'utf8'), 'all done\n'.repeat(relays.length), `${sc.name}: command ${i}`);
    }
    if (!sc.tamper) assert.deepEqual(report.integration.commands.map(r => r.exitCode), sc.repairB ? [0, 0, 0] : sc.codes);
    assert.equal(report.integration.green, sc.expectGreen, sc.name);
    assert.equal(report.mergeReady, sc.expectGreen, sc.name);
    assert.equal(calls.includes('ship:batched'), sc.expectGreen, `${sc.name}: Ship dispatch must track integration green`);
  }
});
