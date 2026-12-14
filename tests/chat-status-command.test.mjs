import assert from 'node:assert/strict';
import { mkdir, mkdtemp, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import test from 'node:test';
import { Session } from '../chat/session.mjs';

const header = '| Item | Status | Source | Age | Next step |';
const separator = '| --- | --- | --- | --- | --- |';
const done = Array.from({ length: 41 }, (_, i) => `| Task ${i + 1} | DONE | report | 1d | |`);
done[0] = String.raw`| Task 1 \| build | DONE | report | 1d | |`;
const active = [
  '| Review | BLOCKED | report | 2h | Retry |',
  String.raw`| Build \| release | PARTIAL | report | 1h | Test |`,
];
const board = [header, separator, ...done, ...active].join('\r\n') + '\r\n';

async function fixture(t) {
  const dir = await mkdtemp(join(tmpdir(), 'aesop-status-'));
  t.after(() => rm(dir, { recursive: true, force: true }));
  return join(dir, 'board.md');
}

test('/status displays active rows first and counts omitted data rows in the frame', async (t) => {
  const path = await fixture(t);
  await writeFile(path, board);
  let frame;
  const session = new Session({
    env: { AESOP_STATUS_FILE: path }, columns: 240, rows: 60, onFrame: (value) => { frame = value; },
  });
  await session.submit('/status');
  const expected = [header, separator, ...active, ...done.slice(0, 38), `3 rows omitted. ${path}`];
  assert.deepEqual(session.state.transcript, [{ role: 'system', text: expected.join('\n') }]);
  const lines = frame.split('\n');
  const start = lines.findIndex((line) => line.endsWith(header));
  assert.ok(start >= 0);
  assert.deepEqual(lines.slice(start, start + expected.length).map((line) => line.slice(4)), expected);
});

test('/status all reads the environment override and displays every row', async (t) => {
  const path = await fixture(t);
  await writeFile(path, board);
  const previous = process.env.AESOP_STATUS_FILE;
  t.after(() => {
    if (previous === undefined) delete process.env.AESOP_STATUS_FILE;
    else process.env.AESOP_STATUS_FILE = previous;
  });
  const session = new Session();
  process.env.AESOP_STATUS_FILE = path;
  await session.submit('/status all');
  const [entry] = session.state.transcript;
  assert.deepEqual(entry.text.split('\n').filter((line) => line.startsWith('|')), [header, separator, ...active, ...done]);
});

test('/status defaults to conductor3/state/STATUS.md under the runtime home', async (t) => {
  const home = dirname(await fixture(t));
  const path = join(home, 'conductor3', 'state', 'STATUS.md');
  await mkdir(dirname(path), { recursive: true });
  await writeFile(path, [header, separator, active[0]].join('\n'));
  const session = new Session({ env: { HOME: home, USERPROFILE: home } });
  await session.submit('/status');
  const [entry] = session.state.transcript;
  assert.ok(entry.text.includes(active[0]));
  assert.ok(entry.text.endsWith(`0 rows omitted. ${path}`));
});

for (const problem of ['missing', 'empty', 'header only', 'unreadable']) {
  test(`/status shows one line with the path when the board is ${problem}`, async (t) => {
    const path = await fixture(t);
    if (problem === 'empty') await writeFile(path, '  \r\n');
    if (problem === 'header only') await writeFile(path, [header, separator].join('\n'));
    if (problem === 'unreadable') await mkdir(path);
    let frame;
    const session = new Session({
      env: { AESOP_STATUS_FILE: path }, columns: 240, onFrame: (value) => { frame = value; },
    });
    await session.submit('/status');
    assert.equal(session.state.transcript.length, 1);
    const [entry] = session.state.transcript;
    assert.equal(entry.role, 'system');
    assert.match(entry.text, problem === 'header only' ? /empty/i : new RegExp(problem, 'i'));
    assert.ok(entry.text.includes(path));
    assert.ok(frame.split('\n').some((line) => line.includes(entry.text)));
  });
}

test('/help documents the status board command', async () => {
  const session = new Session();
  await session.submit('/help');
  assert.ok(session.state.transcript.some((entry) => entry.text.includes('/status')));
  assert.ok(session.state.transcript.some((entry) => entry.text.includes('/status') && entry.text.includes('prs')));
});

const prHeader = '| PR | State | Merge | Auto-merge | ACR | Checks | Head |';
const prSeparator = '| --- | --- | --- | --- | --- | --- | --- |';

function reviewRow(repo, pr, head, verdict, extra = {}) {
  return JSON.stringify({
    kind: 'review_run',
    payload: { trusted: true, repo_slug: repo, pr_number: pr, head_sha: head, verdict, ...extra },
  });
}

function outcomeRow(repo, pr, head, s3Verdict, verdict = 'MERGE-OK') {
  return JSON.stringify({
    repo,
    pr,
    head,
    verdict,
    stage3Run: s3Verdict === null ? {} : { verdict: s3Verdict },
  });
}

const reviewHead = '1234567890abcdef1234567890abcdef12345678';

async function reviewBoard(t) {
  const path = await fixture(t);
  await writeFile(path, [header, separator,
    `| acme/widget#21 | OPEN, merge CLEAN | https://github.com/acme/widget/pull/21 (${reviewHead}) | 5m | |`,
  ].join('\n'));
  return { HOME: dirname(path), AESOP_STATUS_FILE: path };
}

async function displayedVerdict(env) {
  const session = new Session({ env });
  await session.submit('/status prs');
  return session.state.transcript[0].text.split('\n')[2].split('|')[5].trim();
}

test('/status prs keeps the other default review source when either path is overridden', async (t) => {
  const env = await reviewBoard(t);
  const ledger = join(env.HOME, '.aesop-review', 'ledger.jsonl');
  const outcomes = join(env.HOME, '.claude', 'state', 'review-pipeline-outcomes.jsonl');
  await mkdir(dirname(ledger), { recursive: true });
  await mkdir(dirname(outcomes), { recursive: true });
  await writeFile(ledger, reviewRow('acme/widget', 21, reviewHead, 'CHANGES_REQUESTED'));
  await writeFile(outcomes, outcomeRow('acme/widget', 21, reviewHead, 'CHANGES_REQUESTED'));
  const moved = join(env.HOME, 'moved.jsonl');
  await writeFile(moved, reviewRow('acme/widget', 21, reviewHead, 'APPROVED'));
  const movedLedger = await displayedVerdict({ ...env, AESOP_REVIEW_LEDGER: moved });
  await writeFile(moved, outcomeRow('acme/widget', 21, reviewHead, 'APPROVED'));
  const movedOutcomes = await displayedVerdict({ ...env, AESOP_REVIEW_OUTCOMES_FILE: moved });
  assert.deepEqual([movedLedger, movedOutcomes], ['CONFLICT', 'CONFLICT']);
});

test('/status prs accepts review_run verdicts only with explicit boolean trust', async (t) => {
  const env = await reviewBoard(t);
  env.AESOP_REVIEW_LEDGER = join(env.HOME, 'ledger.jsonl');
  const verdicts = [];
  for (const trusted of [undefined, null, 'true', true]) {
    await writeFile(env.AESOP_REVIEW_LEDGER, reviewRow('acme/widget', 21, reviewHead, 'APPROVED', { trusted }));
    verdicts.push(await displayedVerdict(env));
  }
  assert.deepEqual(verdicts, ['UNTRUSTED', 'UNTRUSTED', 'UNTRUSTED', 'APPROVED']);
});

test('/status prs reconciles unique SHA prefixes and withholds approval for collisions', async (t) => {
  const env = await reviewBoard(t);
  env.AESOP_REVIEW_LEDGER = join(env.HOME, 'ledger.jsonl');
  env.AESOP_REVIEW_OUTCOMES_FILE = join(env.HOME, 'outcomes.jsonl');
  const approval = reviewRow('acme/widget', 21, reviewHead, 'APPROVED');
  const prefix = reviewHead.slice(0, 7);
  await writeFile(env.AESOP_REVIEW_LEDGER, approval);
  await writeFile(env.AESOP_REVIEW_OUTCOMES_FILE, outcomeRow('acme/widget', 21, prefix, 'CHANGES_REQUESTED'));
  const conflict = await displayedVerdict(env);
  await writeFile(env.AESOP_REVIEW_OUTCOMES_FILE, outcomeRow('acme/widget', 21, prefix, 'APPROVED'));
  const agreement = await displayedVerdict(env);
  const otherHead = prefix.padEnd(40, 'f');
  await writeFile(env.AESOP_REVIEW_LEDGER, [approval, reviewRow('acme/widget', 21, otherHead, 'APPROVED')].join('\n'));
  const collision = await displayedVerdict(env);
  assert.deepEqual([conflict, agreement, collision], ['CONFLICT', 'APPROVED', 'AMBIGUOUS']);
});

test('/status prs joins open/draft PRs with ACR verdicts, flags stale heads, and orders ready PRs first', async (t) => {
  const boardPath = await fixture(t);
  const dir = dirname(boardPath);
  const ledgerPath = join(dir, 'ledger.jsonl');
  const outcomesPath = join(dir, 'outcomes.jsonl');

  const prBoard = [
    header,
    separator,
    '| Worker report | INCOMPLETE | report | 5m | |',
    '| Task 1 | DONE | report | 1d | |',
    '| acme/widget#10 Old PR | MERGED, merge CLEAN, auto-merge off, checks: 5 SUCCESS | https://github.com/acme/widget/pull/10 (aaaaaaaa) | 2d | |',
    '| acme/widget#11 Draft loop | DRAFT, merge BLOCKED, auto-merge off, checks: 2 FAILURE, 8 SUCCESS | https://github.com/acme/widget/pull/11 (11111111) | 2h | |',
    String.raw`| acme/widget#12 Fix \| parser | OPEN, merge BLOCKED, auto-merge off, checks: 1 FAILURE, 15 SUCCESS | https://github.com/acme/widget/pull/12 (22222222) | 1h | |`,
    '| acme/widget#13 Stale head | OPEN, merge DIRTY, auto-merge off, checks: none reported | https://github.com/acme/widget/pull/13 (33333333) | 30m | |',
    '| acme/widget#14 Ready PR | OPEN, merge CLEAN, auto-merge on, checks: 23 SUCCESS | https://github.com/acme/widget/pull/14 (44444444) | 10m | |',
  ].join('\n') + '\n';

  await writeFile(boardPath, prBoard);
  await writeFile(ledgerPath, [
    reviewRow('acme/widget', 11, '1111111100000000000000000000000000000000', 'ESCALATE_HUMAN'),
    reviewRow('acme/widget', 12, '2222222200000000000000000000000000000000', 'APPROVED'),
    reviewRow('acme/widget', 12, '2222222200000000000000000000000000000000', 'CHANGES_REQUESTED'),
    reviewRow('acme/widget', 13, '9988776655443322110099887766554433221100', 'APPROVED'),
  ].join('\n') + '\n');
  await writeFile(outcomesPath, [
    outcomeRow('acme/widget', 14, '44444444abcdef0123456789abcdef0123456789', 'APPROVED'),
  ].join('\n') + '\n');

  const session = new Session({
    env: {
      AESOP_STATUS_FILE: boardPath,
      AESOP_REVIEW_LEDGER: ledgerPath,
      AESOP_REVIEW_OUTCOMES_FILE: outcomesPath,
    },
    columns: 240,
    rows: 60,
  });
  await session.submit('/status prs');

  const expected = [
    prHeader,
    prSeparator,
    '| acme/widget#14 Ready PR | OPEN | CLEAN | on | APPROVED | 23 SUCCESS | 44444444 |',
    String.raw`| acme/widget#12 Fix \| parser | OPEN | BLOCKED | off | CHANGES_REQUESTED | 1 FAILURE, 15 SUCCESS | 22222222 |`,
    '| acme/widget#13 Stale head | OPEN | DIRTY | off | none (stale APPROVED @99887766) | none reported | 33333333 |',
    '| acme/widget#11 Draft loop | DRAFT | BLOCKED | off | ESCALATE_HUMAN | 2 FAILURE, 8 SUCCESS | 11111111 |',
    `0 pull requests omitted. ${boardPath}`,
  ];
  assert.deepEqual(session.state.transcript, [{ role: 'system', text: expected.join('\n') }]);
});

test('/status prs fails closed on corrupt, non-object, directory, untrusted, colliding, or conflicting ledgers', async (t) => {
  const boardPath = await fixture(t);
  const dir = dirname(boardPath);
  const onePrBoard = [
    header,
    separator,
    '| acme/widget#21 Target PR | OPEN, merge CLEAN, auto-merge off, checks: 5 SUCCESS | https://github.com/acme/widget/pull/21 (22222222) | 5m | |',
  ].join('\n');
  await writeFile(boardPath, onePrBoard);

  for (const kind of ['truncated-json', 'non-object', 'directory']) {
    const badPath = join(dir, `ledger-${kind}.jsonl`);
    if (kind === 'truncated-json') {
      await writeFile(badPath, `${reviewRow('acme/widget', 21, '22222222aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa', 'APPROVED')}\n{"kind": "review_run"`);
    } else if (kind === 'non-object') {
      await writeFile(badPath, `${reviewRow('acme/widget', 21, '22222222aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa', 'APPROVED')}\n[]\n`);
    } else {
      await mkdir(badPath);
    }
    const session = new Session({ env: { HOME: dir, AESOP_STATUS_FILE: boardPath, AESOP_REVIEW_LEDGER: badPath } });
    await session.submit('/status prs');
    const text = session.state.transcript[0].text;
    assert.ok(text.includes('| ledger unreadable |'), `${kind}: must fail closed as ledger unreadable: ${text}`);
    assert.ok(!text.includes('| APPROVED |'), `${kind}: must never show APPROVED when ledger is invalid`);
    assert.ok(text.endsWith(`(ACR ledger unreadable: ${badPath})`), `${kind}: footer must name unreadable ledger`);
  }

  const untrustedPath = join(dir, 'ledger-untrusted.jsonl');
  await writeFile(untrustedPath, `${reviewRow('acme/widget', 21, '22222222aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa', 'APPROVED', { trusted: false })}\n`);
  const untrustedSession = new Session({ env: { HOME: dir, AESOP_STATUS_FILE: boardPath, AESOP_REVIEW_LEDGER: untrustedPath } });
  await untrustedSession.submit('/status prs');
  assert.ok(untrustedSession.state.transcript[0].text.includes('| UNTRUSTED |'));
  assert.ok(!untrustedSession.state.transcript[0].text.includes('| APPROVED |'));

  const collidePath = join(dir, 'ledger-collide.jsonl');
  await writeFile(collidePath, [
    reviewRow('acme/widget', 21, '22222222aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa', 'APPROVED'),
    reviewRow('acme/widget', 21, '22222222bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb', 'CHANGES_REQUESTED'),
  ].join('\n'));
  const collideSession = new Session({ env: { HOME: dir, AESOP_STATUS_FILE: boardPath, AESOP_REVIEW_LEDGER: collidePath } });
  await collideSession.submit('/status prs');
  assert.ok(collideSession.state.transcript[0].text.includes('| AMBIGUOUS |'));
  assert.ok(!collideSession.state.transcript[0].text.includes('| APPROVED |'));

  const conflictLedger = join(dir, 'ledger-conflict.jsonl');
  const conflictOutcomes = join(dir, 'outcomes-conflict.jsonl');
  await writeFile(conflictLedger, reviewRow('acme/widget', 21, '22222222aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa', 'APPROVED'));
  await writeFile(conflictOutcomes, outcomeRow('acme/widget', 21, '22222222aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa', 'CHANGES_REQUESTED'));
  const conflictSession = new Session({
    env: { AESOP_STATUS_FILE: boardPath, AESOP_REVIEW_LEDGER: conflictLedger, AESOP_REVIEW_OUTCOMES_FILE: conflictOutcomes },
  });
  await conflictSession.submit('/status prs');
  assert.ok(conflictSession.state.transcript[0].text.includes('| CONFLICT |'));
  assert.ok(!conflictSession.state.transcript[0].text.includes('| APPROVED |'));
});

test('/status prs handles missing ledger, 40-row cap, /status prs all, /status pr alias, empty PR board, and usage', async (t) => {
  const boardPath = await fixture(t);
  const dir = dirname(boardPath);
  const missingLedger = join(dir, 'absent-ledger.jsonl');
  const manyPrs = Array.from({ length: 42 }, (_, i) => {
    const n = i + 1;
    const sha = String(n).padStart(8, '0');
    return `| acme/widget#${n} PR ${n} | OPEN, merge CLEAN, auto-merge off, checks: 1 SUCCESS | https://github.com/acme/widget/pull/${n} (${sha}) | 1h | |`;
  });
  await writeFile(boardPath, [header, separator, ...manyPrs].join('\n'));

  const env = { HOME: dir, AESOP_STATUS_FILE: boardPath, AESOP_REVIEW_LEDGER: missingLedger };
  const session = new Session({ env });
  await session.submit('/status pr');
  const cappedLines = session.state.transcript[0].text.split('\n');
  assert.equal(cappedLines.filter((l) => l.startsWith('| acme/widget#')).length, 40);
  assert.ok(cappedLines[2].includes('| none |'));
  assert.equal(cappedLines.at(-1), `2 pull requests omitted. ${boardPath}`);

  await session.submit('/status prs all');
  const allLines = session.state.transcript[1].text.split('\n');
  assert.equal(allLines.filter((l) => l.startsWith('| acme/widget#')).length, 42);
  assert.equal(allLines.at(-1), `0 pull requests omitted. ${boardPath}`);

  const noPrPath = join(dir, 'no-prs.md');
  await writeFile(noPrPath, [header, separator, '| Worker report | INCOMPLETE | report | 5m | |'].join('\n'));
  const emptyPrSession = new Session({ env: { ...env, AESOP_STATUS_FILE: noPrPath } });
  await emptyPrSession.submit('/status prs');
  assert.equal(emptyPrSession.state.transcript[0].text, `No open pull requests on status board. ${noPrPath}`);

  await emptyPrSession.submit('/status bogus');
  assert.equal(emptyPrSession.state.transcript[1].text, 'usage: /status [all | prs [all]]');
});

test('/status prs enforces versioned schema_version and provenance parity with pr_sweep and record_acr_verdict', async (t) => {
  const env = await reviewBoard(t);
  env.AESOP_REVIEW_LEDGER = join(env.HOME, 'ledger.jsonl');
  const cases = [
    [{ schema_version: 1, trusted: true }, 'APPROVED'], [{ schema_version: 2, trusted: true }, 'UNTRUSTED'], [{ schema_version: '1', trusted: true }, 'UNTRUSTED'],
    [{ schema_version: 0, trusted: true }, 'UNTRUSTED'], [{ trusted: true, trust_level: 'untrusted' }, 'UNTRUSTED'], [{ trusted: true, trust_level: ['untrusted'] }, 'UNTRUSTED'],
    [{ trusted: true, grade_source: 'EXTERNAL_S5' }, 'UNTRUSTED'], [{ trusted: true, grade_source: ['external_s5'] }, 'UNTRUSTED'], [{ trusted: true, defect_id: 'S5:1' }, 'UNTRUSTED'],
    [{ trusted: true, provenance: { trusted: false } }, 'UNTRUSTED'], [{ trusted: true, provenance: { trusted: null } }, 'UNTRUSTED'], [{ trusted: true, provenance: { trusted: 0 } }, 'UNTRUSTED'],
    [{ trusted: true, provenance: { trusted: 'false' } }, 'UNTRUSTED'], [{ trusted: true, layer1_passed: false }, 'UNTRUSTED'], [{ trusted: true, p0_count: 1 }, 'UNTRUSTED'],
    [{ trusted: true, p0_count: 1, layer1_passed: false }, 'CHANGES_REQUESTED', 'CHANGES_REQUESTED'],
  ];
  const got = [];
  for (const [extra, , v = 'APPROVED'] of cases) {
    await writeFile(env.AESOP_REVIEW_LEDGER, reviewRow('acme/widget', 21, `  ${reviewHead}  `, v, extra));
    got.push(await displayedVerdict(env));
  }
  assert.deepEqual(got, cases.map(([, exp]) => exp));

  for (const actor of ['reconcile-pr', 'Reconcile-PR', ['reconcile-pr'], '\ufeffreconcile-pr']) {
    await writeFile(env.AESOP_REVIEW_LEDGER, JSON.stringify({
      kind: 'review_run', actor,
      payload: { schema_version: 1, trusted: true, repo_slug: 'acme/widget', pr_number: 21, head_sha: reviewHead, verdict: 'APPROVED' },
    }));
    assert.equal(await displayedVerdict(env), 'UNTRUSTED');
  }

  await writeFile(env.AESOP_REVIEW_LEDGER, JSON.stringify({
    kind: 'review_run', actor: 'reconcile-pr',
    payload: { schema_version: 1, trusted: true, repo_slug: 'acme/widget', pr_number: 21, head_sha: reviewHead, verdict: 'APPROVED', provenance: { trusted: true } },
  }));
  assert.equal(await displayedVerdict(env), 'APPROVED');
});
