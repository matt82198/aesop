import { test } from 'node:test';
import assert from 'node:assert/strict';
import { existsSync, mkdtempSync, readFileSync, readdirSync, rmSync } from 'node:fs';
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
  const body = 'First line\nSecond line caf\u00e9 \u{1F680}\nThird line';
  const res = await dispatchPoolTarget({ target: 'agy', body, env });
  assert.ok(res.status === 'ok' && existsSync(res.input_ptr.path) && existsSync(res.output_ptr.path));
  const inboxDir = join(d, 'conductor3', 'state', 'inbox-msgs');
  assert.equal(readFileSync(join(inboxDir, readdirSync(inboxDir)[0]), 'utf8'), body);
  const events = readFileSync(env.AESOP_ACTIVITY_FEED, 'utf8').trim().split('\n').map((l) => JSON.parse(l));
  assert.equal(events[0].input_ptr.sha256, res.input_ptr.sha256);
  assert.equal(events[1].output_ptr.sha256, res.output_ptr.sha256);
  assert.equal((await dispatchPoolTarget({ target: 'agy-cli', body: 'x', worktree: join(d, 'bad-ilure-wt'), env })).status, 'refused');
});

test('callerLabel resolves env vars without spawning tasklist', async () => {
  const { callerLabel } = await load('chat/activity_feed.mjs');
  assert.deepEqual([callerLabel(undefined, { AESOP_CALLER: 'codex' }), callerLabel(undefined, { AESOP_PARENT: 'cursor.exe' }), callerLabel(undefined, {})], ['codex', 'cursor', 'agent']);
});
