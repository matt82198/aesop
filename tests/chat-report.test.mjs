import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import { fileURLToPath } from 'node:url';
import { mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test from 'node:test';
import { makeReport, headlessHaiku } from '../chat/report.mjs';

const why = 'Preserve repeated evidence.';
const change = { data: { title: 'Café', diff_headers: ['diff --git a/a b/a'],
  evidence: ['# fail 2', 'private diagnostic', '# fail 2'], why_options: [why] } };
const row = { sha: 'a', shell: 'sh', scenario: 'exit during held stream', exit: 0, seconds: 1 };
const proof = { data: { sha: 'a', shell: 'sh', menu: [
  { ...row, id: 'timed-out', timed_out: true }, { ...row, id: 'ok', detail: 'private diagnostic' },
] } };

async function fixture(t, packet) {
  const root = await mkdtemp(join(tmpdir(), 'aesop-report-'));
  t.after(() => rm(root, { recursive: true, force: true }));
  const raw = Buffer.from(JSON.stringify(packet, null, 2).replaceAll('\n', '\r\n') + '\r\n');
  return { root, raw };
}

test('change summary falls back with only selectable fields and preserves every original byte', async t => {
  const { root, raw } = await fixture(t, change);
  const calls = [];
  const report = await makeReport('change-summary', raw, { root, fallback: true,
    qwen: async prompt => { calls.push(prompt); return { text: '"invented"' }; },
    haiku: async prompt => { calls.push(prompt); return { text: JSON.stringify(why) }; } });
  assert.equal(report.backend, 'haiku');
  assert.deepEqual(report.result, { title: 'Café', paths: ['a'], counts: ['# fail 2', '# fail 2'], why });
  assert.equal(calls.length, 2);
  assert.equal(calls[0], calls[1]);
  assert.doesNotMatch(calls[0], /private diagnostic|# fail 2|diff --git/);
  assert.deepEqual(await readFile(report.source.path), raw);
  assert.equal(report.source.sha256, createHash('sha256').update(raw).digest('hex'));
  assert.equal(report.source.bytes, raw.length);
});

test('receipt selection is restricted to eligible IDs on both seats', async t => {
  const { root, raw } = await fixture(t, proof);
  const qwen = async prompt => {
    assert.doesNotMatch(prompt, /timed-out|private diagnostic/);
    return { text: '"ok"' };
  };
  const local = await makeReport('proof-receipt', raw, { root, qwen, fallback: true,
    haiku: () => assert.fail('unexpected fallback') });
  assert.equal(local.backend, 'qwen');
  assert.equal(local.result, 'ok');
  const invalid = await makeReport('proof-receipt', raw, { root, fallback: true,
    qwen: async () => ({ retry: true }), haiku: async () => ({ text: '"timed-out"' }) });
  assert.equal(invalid.backend, 'source');
  assert.equal(invalid.status, 'unavailable');
  assert.equal(invalid.result, 'NONE');
  assert.deepEqual(await readFile(invalid.source.path), raw);
});

test('Haiku reads its structured choice and keeps packet text off the command line', () => {
  const prompt = 'Eligible receipt: private-choice';
  const response = envelope => headlessHaiku(prompt, { enum: ['private-choice', 'NONE'] }, (_bin, args, options) => {
    assert.equal(options.input, prompt);
    assert.equal(args[args.indexOf('--output-format') + 1], 'json');
    assert.equal(args[args.indexOf('--tools') + 1], '');
    assert.ok(!args.join(' ').includes('private-choice'));
    return { status: 0, stdout: JSON.stringify(envelope) };
  });
  assert.deepEqual(response({ is_error: false, structured_output: { index: 0 } }),
    { text: '"private-choice"' });
  assert.deepEqual(response({ is_error: false, result: '["private-choice"]' }), { retry: false });
  assert.deepEqual(response({ is_error: true, structured_output: { index: 0 } }), { retry: false });
  assert.deepEqual(response({ is_error: false, structured_output: { index: 2 } }), { retry: false });
});

test('a refusal, abstention, or disabled fallback never sends to Haiku', async t => {
  const { root, raw } = await fixture(t, proof);
  for (const [reply, fallback, status] of [
    [{ retry: false }, true, 'unavailable'], [{ text: '"NONE"' }, true, 'abstained'],
    [{ retry: true }, false, 'unavailable'],
  ]) {
    const report = await makeReport('proof-receipt', raw, { root, fallback,
      qwen: async () => reply, haiku: () => assert.fail('unexpected fallback') });
    assert.equal(report.status, status);
  }
});

test('public CLI round-trips a piped packet and rejects malformed UTF-8', async t => {
  const { root, raw } = await fixture(t, { data: { ...change.data, why_options: [] }, extra: ['unabridged'] });
  const cli = fileURLToPath(new URL('../bin/cli.js', import.meta.url));
  const run = input => spawnSync(process.execPath, [cli, 'report', 'change-summary'], {
    input, cwd: root, env: { ...process.env, AESOP_CAS_ROOT: root }, encoding: 'utf8' });
  const good = run(raw);
  assert.equal(good.status, 0, good.stderr);
  const report = JSON.parse(good.stdout);
  assert.equal(report.status, 'no-options');
  assert.deepEqual(report.result.counts, change.data.evidence.filter(line => line.startsWith('#')));
  assert.deepEqual(await readFile(report.source.path), raw);
  const bad = run(Buffer.from([0xff]));
  assert.equal(bad.status, 2);
  assert.equal(bad.stdout, '');
});

test('empty menu needs no model and corrupt source storage fails before model use', async t => {
  const { root, raw } = await fixture(t, { data: { ...proof.data, menu: [] } });
  const opts = { root, fallback: true, qwen: () => assert.fail(), haiku: () => assert.fail() };
  const both = await Promise.all([makeReport('proof-receipt', raw, opts), makeReport('proof-receipt', raw, opts)]);
  assert.deepEqual(both[0], both[1]);
  assert.equal(both[0].status, 'no-options');
  await writeFile(both[0].source.path, 'corrupt');
  await assert.rejects(makeReport('proof-receipt', raw, opts), /source.*integrity/i);
  await assert.rejects(makeReport('proof-receipt', Buffer.from('{}'), opts), /expected data/);
});
