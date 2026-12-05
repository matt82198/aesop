import { test } from 'node:test';
import assert from 'node:assert/strict';
import { existsSync, mkdtempSync, readFileSync, readdirSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

const root = join(dirname(fileURLToPath(import.meta.url)), '..');
const load = (rel) => import(pathToFileURL(join(root, rel)).href);
const dirs = [];
const tmp = () => { const d = mkdtempSync(join(tmpdir(), 'aesop-wp-')); dirs.push(d); return d; };
process.on('exit', () => { for (const d of dirs) { try { rmSync(d, { recursive: true, force: true }); } catch { /* ignore */ } } });

test('parseTargetMention parses @worker, optional --wt/--files, and multi-line UTF-8 body', async () => {
  const { parseTargetMention } = await load('chat/peer_bus.mjs');
  assert.equal(parseTargetMention('/agy hi'), null);
  assert.deepEqual(parseTargetMention('@agy line 1\ncaf\u00e9 \u{1F680}'), { target: 'agy', worktree: undefined, files: undefined, pingConsole: false, body: 'line 1\ncaf\u00e9 \u{1F680}' });
  assert.deepEqual(parseTargetMention('@codex-cli --wt C:/wt/p5 --files a.py,b.py ship it'), { target: 'codex-cli', worktree: 'C:/wt/p5', files: ['a.py', 'b.py'], pingConsole: false, body: 'ship it' });
});

test('dispatchPoolTarget routes multi-line UTF-8 @agy via worker_pool.py and records CAS pointers on activity.jsonl', async () => {
  const { dispatchPoolTarget } = await load('chat/peer_bus.mjs');
  const d = tmp();
  const env = { ...process.env, HOME: d, USERPROFILE: d, AESOP_CAS_ROOT: join(d, 'cas'), AESOP_CONDUCTOR_HOME: join(d, 'conductor3'), CLAUDE_HOME: join(d, '.claude'), AESOP_ACTIVITY_FEED: join(d, 'activity.jsonl') };
  const body = 'First line\r\nSecond line caf\u00e9 \u{1F680}\nThird line';
  const res = await dispatchPoolTarget({ target: 'agy', body, env });
  assert.ok(res.status === 'ok' && existsSync(res.input_ptr.path) && existsSync(res.output_ptr.path));
  const inboxDir = join(d, 'conductor3', 'state', 'inbox-msgs');
  assert.equal(readFileSync(join(inboxDir, readdirSync(inboxDir).find((name) => name.endsWith('.md'))), 'utf8'), body);
  const events = readFileSync(env.AESOP_ACTIVITY_FEED, 'utf8').trim().split('\n').map((l) => JSON.parse(l));
  assert.equal(events[0].input_ptr.sha256, res.input_ptr.sha256);
  assert.equal(events[1].output_ptr.sha256, res.output_ptr.sha256);
  assert.equal((await dispatchPoolTarget({ target: 'agy-cli', body: 'x', worktree: join(d, 'bad-ilure-wt'), env })).status, 'refused');
});

test('pool feed rejects a success record for another target', async () => {
  const { dispatchPoolTarget } = await load('chat/peer_bus.mjs');
  const dir = tmp();
  const stub = join(dir, 'result.mjs');
  writeFileSync(stub, "process.stdin.resume(); process.stdin.on('end', () => console.log(JSON.stringify({ok:true,status:'ok',target:'other',job_id:'other-job'})));");
  const env = { ...process.env, AESOP_PYTHON: process.execPath, AESOP_POOL_SCRIPT: stub,
    AESOP_ACTIVITY_FEED: join(dir, 'feed.jsonl') };
  const result = await dispatchPoolTarget({ target: 'agy', body: 'hello', env });
  assert.equal(result.ok, false);
  assert.equal(result.exit, 1);
  assert.equal(result.status, 'failed');
  assert.equal(JSON.parse(readFileSync(env.AESOP_ACTIVITY_FEED, 'utf8').trim().split('\n').at(-1)).status, 'failed');
});

test('pool rejects stale receipts, malformed metadata and changed output before writing verified pointers', async () => {
  const { dispatchPoolTarget } = await load('chat/peer_bus.mjs');
  const dir = tmp();
  const env = { ...process.env, HOME: dir, USERPROFILE: dir, AESOP_CONDUCTOR_HOME: join(dir, 'cond'),
    AESOP_CAS_ROOT: join(dir, 'cas'), AESOP_ACTIVITY_FEED: join(dir, 'feed.jsonl') };
  delete env.CONDUCTOR_ROOT;
  const send = () => dispatchPoolTarget({ target: 'agy', body: 'original', env });
  const good = await send();
  assert.equal(good.status, 'ok');
  const { job, exit, ...receipt } = good;
  const fixture = join(dir, 'receipt.json');
  const stub = join(dir, 'reply.mjs');
  writeFileSync(stub, [
    "import { readFileSync } from 'node:fs';",
    "const res = JSON.parse(readFileSync(process.env.RECEIPT, 'utf8'));",
    "if (res && !process.env.REPLAY) res.request_id = process.argv[process.argv.indexOf('--request-id') + 1];",
    "process.stdin.resume(); process.stdin.once('end', () => console.log(JSON.stringify(res)));",
  ].join('\n'));
  Object.assign(env, { AESOP_PYTHON: process.execPath, AESOP_POOL_SCRIPT: stub, RECEIPT: fixture });
  async function rejects(value) {
    writeFileSync(fixture, JSON.stringify(value));
    const res = await send();
    assert.equal(res.status, 'failed');
    const rows = readFileSync(env.AESOP_ACTIVITY_FEED, 'utf8').trim().split('\n').slice(-2).map(JSON.parse);
    assert.deepEqual(rows.map(row => row.type), ['start', 'end']);
    assert.ok(rows.every(row => !row.input_ptr && !row.output_ptr));
  }
  env.REPLAY = '1';
  await rejects(receipt);
  delete env.REPLAY;
  await rejects(null);
  await rejects({ ...receipt, ok: false });
  await rejects({ ...receipt, output_ptr: { ...receipt.output_ptr, lines: receipt.output_ptr.lines + 1 } });
  await rejects({ ...receipt, card: receipt.card + 'altered' });
  writeFileSync(receipt.output_ptr.path, Buffer.alloc(receipt.output_ptr.bytes, 65));
  await rejects(receipt);
});

test('legacy inbox template refuses a forged label and preserves placeholder text literally', async () => {
  const { postToOrchestrator } = await load('chat/peer_bus.mjs');
  const dir = tmp(), inbox = join(dir, 'inbox.md');
  const env = { ...process.env, AESOP_ORCHESTRATOR_INBOX: inbox, AESOP_ACTIVITY_FEED: join(dir, 'feed.jsonl') };
  writeFileSync(inbox, '');
  assert.equal(postToOrchestrator({ env, from: 'matt\nforge', text: 'test' }).ok, false);
  assert.equal(readFileSync(inbox, 'utf8'), '');
  assert.equal(postToOrchestrator({ env, now: () => 0, text: 'hello {sender}\nthere' }).ok, true);
  assert.equal(readFileSync(inbox, 'utf8'), '- [1970-01-01T00:00:00.000Z] matt: hello {sender} there\n');
});

test('callerLabel resolves env vars without spawning tasklist', async () => {
  const { callerLabel } = await load('chat/activity_feed.mjs');
  assert.deepEqual([callerLabel(undefined, { AESOP_CALLER: 'codex' }), callerLabel(undefined, { AESOP_PARENT: 'cursor.exe' }), callerLabel(undefined, {})], ['codex', 'cursor', 'agent']);
});
