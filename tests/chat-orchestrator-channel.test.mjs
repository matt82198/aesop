/**
 * Tests for the chat -> orchestrator channel.
 *   transport "cross-session": UNVERIFIED wire after the auth line; refused unless acknowledged.
 *   transport "channel": loopback HTTP to a channel server (POST /turn, GET /events SSE).
 *   reply path: tailReply over state/chat/<turn_id>.jsonl (tools/chat_reply.mjs writes it).
 * Fake transports and temp dirs only, except one live test gated on AESOP_CHAT_LIVE_PEER.
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import http from 'node:http';
import crypto from 'node:crypto';
import { EventEmitter } from 'node:events';
import { fileURLToPath } from 'node:url';
import { execFileSync } from 'node:child_process';

import {
  resolvePeer,
  send,
  tailReply,
  readChannelReplies,
  generateTurnId,
  isTurnId,
  FIRST_USE_NOTICE,
} from '../chat/backends/orchestrator_channel.mjs';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const REPLY_TOOL = path.join(ROOT, 'tools', 'chat_reply.mjs');

/** Fresh random value per call: test credentials are never literals in this file. */
function rnd() {
  return crypto.randomBytes(12).toString('hex');
}

function tmpDir(label) {
  return fs.mkdtempSync(path.join(os.tmpdir(), `chat-orch-${label}-`));
}

/** Fake socket for cross-session: records every end() payload. */
function fakeConnectFactory(record) {
  return async function fakeConnect(address) {
    record.addresses.push(address);
    const sock = new EventEmitter();
    sock.written = '';
    sock.write = (data) => {
      sock.written += data;
      return true;
    };
    sock.end = (data, cb) => {
      if (typeof data === 'function') {
        cb = data;
        data = undefined;
      }
      if (data !== undefined) sock.written += data;
      record.payloads.push(sock.written);
      if (cb) cb();
    };
    return sock;
  };
}

/** Local fake channel server: records POST /turn bodies, serves a scripted SSE stream on GET /events. */
async function fakeChannelServer({ secret, events = [], postStatus = 200 }) {
  const posts = [];
  const server = http.createServer((req, res) => {
    if (req.headers['x-chat-secret'] !== secret) {
      res.writeHead(403);
      res.end('forbidden');
      return;
    }
    if (req.method === 'POST' && req.url === '/turn') {
      let body = '';
      req.on('data', (c) => (body += c));
      req.on('end', () => {
        posts.push(JSON.parse(body));
        res.writeHead(postStatus);
        res.end('ok');
      });
      return;
    }
    if (req.method === 'GET' && req.url === '/events') {
      res.writeHead(200, { 'content-type': 'text/event-stream' });
      for (const ev of events) res.write(`data: ${ev}\n\n`);
      // keep open until the client goes away (the client decides when it is done)
      req.on('close', () => res.end());
      return;
    }
    res.writeHead(404);
    res.end();
  });
  await new Promise((r) => server.listen(0, '127.0.0.1', r));
  const { port } = server.address();
  return { url: `http://127.0.0.1:${port}`, posts, close: () => new Promise((r) => server.close(r)) };
}

test('resolvePeer with nothing configured reports not connected, no throw', () => {
  const peer = resolvePeer({ env: {}, statusFile: null });
  assert.equal(peer.connected, false);
  assert.match(peer.howToConnect, /AESOP_CHAT_PEER_ADDRESS/);
  assert.match(peer.howToConnect, /AESOP_CHAT_PEER_TOKEN/);
});

test('resolvePeer reads address and token from env', () => {
  const peer = resolvePeer({
    env: { AESOP_CHAT_PEER_ADDRESS: '\\\\.\\pipe\\cc-test', AESOP_CHAT_PEER_TOKEN: 'tok-1' },
    statusFile: null,
  });
  assert.equal(peer.connected, true);
  assert.equal(peer.address, '\\\\.\\pipe\\cc-test');
  assert.equal(peer.token, 'tok-1');
  assert.equal(peer.notice, FIRST_USE_NOTICE);
});

test('resolvePeer strips a uds: prefix from /status Peer address', () => {
  const peer = resolvePeer({
    env: { AESOP_CHAT_PEER_ADDRESS: 'uds:/tmp/cc-socks-1/x.sock', AESOP_CHAT_PEER_TOKEN: 't' },
    statusFile: null,
  });
  assert.equal(peer.address, '/tmp/cc-socks-1/x.sock');
});

test('resolvePeer reads a config file at the injected path', () => {
  const dir = tmpDir('peer');
  const file = path.join(dir, 'peer.json');
  fs.writeFileSync(file, JSON.stringify({ address: '\\\\.\\pipe\\cc-file', token: 'tok-f' }));
  const peer = resolvePeer({ env: {}, statusFile: file });
  assert.equal(peer.connected, true);
  assert.equal(peer.address, '\\\\.\\pipe\\cc-file');
  assert.equal(peer.token, 'tok-f');
});

test('resolvePeer with a malformed config file is not connected and names the file', () => {
  const dir = tmpDir('badpeer');
  const file = path.join(dir, 'peer.json');
  fs.writeFileSync(file, '{not json');
  const peer = resolvePeer({ env: {}, statusFile: file });
  assert.equal(peer.connected, false);
  assert.match(peer.howToConnect, /peer\.json/);
});

test('send with no transport is refused and never connects', async () => {
  const record = { addresses: [], payloads: [] };
  const result = await send('hello', {
    peer: { connected: true, address: '\\\\.\\pipe\\x', token: 't' },
    connect: fakeConnectFactory(record),
  });
  assert.equal(result.sent, false);
  assert.equal(result.reason, 'no-transport');
  assert.equal(record.addresses.length, 0);
});

test('cross-session refuses to send unless the caller acknowledges it is unverified', async () => {
  const record = { addresses: [], payloads: [] };
  const notLogged = rnd();
  const peer = { connected: true, address: '\\\\.\\pipe\\cc-x', token: notLogged };
  const result = await send('hello', {
    transport: 'cross-session',
    peer,
    connect: fakeConnectFactory(record),
  });
  assert.equal(result.sent, false);
  assert.equal(result.reason, 'unverified-not-acknowledged');
  assert.match(result.error, /acknowledgeUnverified/);
  assert.equal(record.addresses.length, 0, 'must not connect without the acknowledgement');
  assert.equal(JSON.stringify(result).includes(notLogged), false);
});

test('cross-session with no peer returns not-connected and never connects', async () => {
  const record = { addresses: [], payloads: [] };
  const result = await send('hello', {
    transport: 'cross-session',
    acknowledgeUnverified: true,
    peer: { connected: false, howToConnect: 'set AESOP_CHAT_PEER_ADDRESS' },
    connect: fakeConnectFactory(record),
  });
  assert.equal(result.sent, false);
  assert.equal(result.reason, 'not-connected');
  assert.equal(record.addresses.length, 0);
});

test('cross-session (acknowledged) writes the auth line then chat(<turn_id>) with the text as data', async () => {
  const record = { addresses: [], payloads: [] };
  const runToken = crypto.randomBytes(12).toString('hex');
  const peer = { connected: true, address: '\\\\.\\pipe\\cc-x', token: runToken };
  const text = 'line one "quoted" $(rm -rf x) `tick` & | > ;\nline two\\back';
  const result = await send(text, {
    transport: 'cross-session',
    acknowledgeUnverified: true,
    peer,
    connect: fakeConnectFactory(record),
  });

  assert.equal(result.sent, true);
  assert.equal(result.transport, 'cross-session');
  assert.ok(isTurnId(result.turn_id), `turn id shape: ${result.turn_id}`);
  assert.deepEqual(record.addresses, ['\\\\.\\pipe\\cc-x']);
  const [wire] = record.payloads;
  const lines = wire.split('\n');
  assert.equal(lines[0], JSON.stringify({ type: 'auth', token: runToken }));
  assert.equal(lines[1], `chat(${result.turn_id}) ${text.split('\n')[0]}`);
  assert.ok(wire.includes(text.slice(text.indexOf('\n') + 1)), 'second text line preserved');
});

test('cross-session reports connect failure without throwing', async () => {
  const peer = { connected: true, address: '\\\\.\\pipe\\gone', token: 't' };
  const connect = async () => {
    throw Object.assign(new Error('ENOENT'), { code: 'ENOENT' });
  };
  const result = await send('hi', { transport: 'cross-session', acknowledgeUnverified: true, peer, connect });
  assert.equal(result.sent, false);
  assert.equal(result.reason, 'connect-failed');
  assert.equal(result.error, 'ENOENT');
});

test('channel: POST /turn carries {turn_id,text} and the secret header, and returns sent', async () => {
  const secret = crypto.randomBytes(16).toString('hex');
  const srv = await fakeChannelServer({ secret });
  try {
    const result = await send('ping "quoted" $(x)', {
      transport: 'channel',
      channel: { url: srv.url, secret },
    });
    assert.equal(result.sent, true);
    assert.equal(result.transport, 'channel');
    assert.ok(isTurnId(result.turn_id));
    assert.equal(srv.posts.length, 1);
    assert.deepEqual(srv.posts[0], { turn_id: result.turn_id, text: 'ping "quoted" $(x)' });
    assert.equal(JSON.stringify(result).includes(secret), false, 'secret never in the result');
  } finally {
    await srv.close();
  }
});

test('channel: a wrong secret is refused by the server and reported as refused', async () => {
  const srv = await fakeChannelServer({ secret: rnd() });
  try {
    const result = await send('ping', { transport: 'channel', channel: { url: srv.url, secret: rnd() } });
    assert.equal(result.sent, false);
    assert.equal(result.reason, 'refused');
    assert.equal(result.status, 403);
    assert.equal(srv.posts.length, 0);
  } finally {
    await srv.close();
  }
});

test('channel: a non-loopback url is refused before any request', async () => {
  const result = await send('ping', {
    transport: 'channel',
    channel: { url: 'http://192.0.2.10:8080', secret: rnd() },
  });
  assert.equal(result.sent, false);
  assert.equal(result.reason, 'non-loopback-channel');
});

test('readChannelReplies returns only this turn, reports malformed, and is done on final', async () => {
  const secret = rnd();
  const id = generateTurnId();
  const other = generateTurnId();
  const events = [
    JSON.stringify({ turn_id: id, ts: 'x', text: 'part', final: false }),
    JSON.stringify({ turn_id: other, ts: 'x', text: 'not mine', final: true }),
    '{broken',
    JSON.stringify({ turn_id: id, ts: 'x', text: 'end', final: true }),
  ];
  const srv = await fakeChannelServer({ secret, events });
  try {
    const r = await readChannelReplies(id, { url: srv.url, secret, timeoutMs: 5000 });
    assert.equal(r.status, 'ok');
    assert.equal(r.done, true);
    assert.deepEqual(r.lines.map((l) => l.text), ['part', 'end']);
    assert.equal(r.malformed.length, 1);
    assert.equal(r.malformed[0].raw, '{broken');
  } finally {
    await srv.close();
  }
});

test('readChannelReplies times out with done=false when no final arrives', async () => {
  const secret = rnd();
  const id = generateTurnId();
  const srv = await fakeChannelServer({
    secret,
    events: [JSON.stringify({ turn_id: id, ts: 'x', text: 'partial', final: false })],
  });
  try {
    const r = await readChannelReplies(id, { url: srv.url, secret, timeoutMs: 300 });
    assert.equal(r.status, 'timeout');
    assert.equal(r.done, false);
    assert.equal(r.lines.length, 1);
  } finally {
    await srv.close();
  }
});

test('readChannelReplies with a wrong secret is refused', async () => {
  const srv = await fakeChannelServer({ secret: rnd() });
  try {
    const r = await readChannelReplies(generateTurnId(), { url: srv.url, secret: rnd(), timeoutMs: 2000 });
    assert.equal(r.status, 'refused');
    assert.equal(r.done, false);
  } finally {
    await srv.close();
  }
});

test('generateTurnId produces a shape isTurnId accepts, and isTurnId rejects paths', () => {
  const id = generateTurnId();
  assert.ok(isTurnId(id));
  assert.notEqual(generateTurnId(), id);
  for (const bad of ['../x', 'a/b', 'a\\b', 't-.', 'x.y', '', 't-zz', 't-0123456789abcdef/..']) {
    assert.equal(isTurnId(bad), false, `must refuse ${JSON.stringify(bad)}`);
  }
});

test('tailReply: missing file is no reply yet', () => {
  const dir = tmpDir('tail-missing');
  const r = tailReply(generateTurnId(), { dir, from: 0 });
  assert.equal(r.status, 'no-reply-yet');
  assert.deepEqual(r.lines, []);
  assert.equal(r.next, 0);
  assert.equal(r.done, false);
});

test('tailReply returns lines, next offset, and done on final', () => {
  const dir = tmpDir('tail-final');
  const id = generateTurnId();
  const a = JSON.stringify({ turn_id: id, ts: 'x', text: 'part', final: false }) + '\n';
  const b = JSON.stringify({ turn_id: id, ts: 'x', text: 'end', final: true }) + '\n';
  fs.writeFileSync(path.join(dir, `${id}.jsonl`), a + b);
  const r = tailReply(id, { dir, from: 0 });
  assert.equal(r.lines.length, 2);
  assert.equal(r.done, true);
  assert.equal(r.next, Buffer.byteLength(a + b));
  assert.equal(r.malformed.length, 0);
});

test('tailReply from an offset returns only new lines', () => {
  const dir = tmpDir('tail-offset');
  const id = generateTurnId();
  const a = JSON.stringify({ turn_id: id, ts: 'x', text: 'one', final: false }) + '\n';
  const b = JSON.stringify({ turn_id: id, ts: 'x', text: 'two', final: false }) + '\n';
  fs.writeFileSync(path.join(dir, `${id}.jsonl`), a + b);
  const r = tailReply(id, { dir, from: Buffer.byteLength(a) });
  assert.equal(r.lines.length, 1);
  assert.equal(r.lines[0].text, 'two');
  assert.equal(r.done, false);
});

test('tailReply reports a malformed line instead of skipping it silently', () => {
  const dir = tmpDir('tail-bad');
  const id = generateTurnId();
  const good = JSON.stringify({ turn_id: id, ts: 'x', text: 'ok', final: true }) + '\n';
  fs.writeFileSync(path.join(dir, `${id}.jsonl`), '{broken\n' + good);
  const r = tailReply(id, { dir, from: 0 });
  assert.equal(r.malformed.length, 1);
  assert.equal(r.malformed[0].line, 1);
  assert.equal(r.lines.length, 1);
  assert.equal(r.done, true);
});

test('tailReply does not consume a partial trailing line', () => {
  const dir = tmpDir('tail-partial');
  const id = generateTurnId();
  const full = JSON.stringify({ turn_id: id, ts: 'x', text: 'a', final: false }) + '\n';
  const partial = '{"turn_id":"' + id + '","ts":"x"';
  fs.writeFileSync(path.join(dir, `${id}.jsonl`), full + partial);
  const r = tailReply(id, { dir, from: 0 });
  assert.equal(r.lines.length, 1);
  assert.equal(r.next, Buffer.byteLength(full));
});

test('tailReply refuses a turn id outside the shape', () => {
  assert.throws(() => tailReply('../escape', { dir: tmpDir('tail-guard'), from: 0 }));
});

test('chat_reply appends one JSON line with the text read from a file', () => {
  const stateRoot = tmpDir('reply-ok');
  const id = generateTurnId();
  const textFile = path.join(stateRoot, 'reply.txt');
  const text = 'say "hi" $HOME `x` & ; done';
  fs.writeFileSync(textFile, text);
  execFileSync(process.execPath, [REPLY_TOOL, id, '--text-file', textFile, '--final'], {
    env: { ...process.env, AESOP_STATE_ROOT: stateRoot },
    encoding: 'utf8',
  });
  const out = fs.readFileSync(path.join(stateRoot, 'chat', `${id}.jsonl`), 'utf8');
  const lines = out.trimEnd().split('\n');
  assert.equal(lines.length, 1);
  const rec = JSON.parse(lines[0]);
  assert.equal(rec.turn_id, id);
  assert.equal(rec.text, text);
  assert.equal(rec.final, true);
  assert.equal(typeof rec.ts, 'string');
});

test('chat_reply refuses a turn id with path separators or dots and writes nothing', () => {
  const stateRoot = tmpDir('reply-guard');
  const textFile = path.join(stateRoot, 'reply.txt');
  fs.writeFileSync(textFile, 'x');
  for (const bad of ['../escape', 'a/b', 't-.evil']) {
    assert.throws(() =>
      execFileSync(process.execPath, [REPLY_TOOL, bad, '--text-file', textFile], {
        env: { ...process.env, AESOP_STATE_ROOT: stateRoot },
        encoding: 'utf8',
        stdio: 'pipe',
      }),
    );
  }
  assert.equal(fs.existsSync(path.join(stateRoot, 'escape.jsonl')), false);
  assert.equal(fs.existsSync(path.join(stateRoot, 'chat')), false);
});

test(
  'LIVE (cross-session, UNVERIFIED wire): sends a ping and waits up to 60 s for a reply file',
  { skip: process.env.AESOP_CHAT_LIVE_PEER ? false : 'AESOP_CHAT_LIVE_PEER not set' },
  async () => {
    const peer = resolvePeer({ env: process.env, statusFile: process.env.AESOP_CHAT_PEER_CONFIG || null });
    assert.equal(peer.connected, true, peer.howToConnect);
    const sent = await send('ping from the test, reply with chat_reply', {
      transport: 'cross-session',
      acknowledgeUnverified: true,
      peer,
    });
    assert.equal(sent.sent, true, JSON.stringify(sent));
    const dir = path.join(process.env.AESOP_STATE_ROOT || path.join(ROOT, 'state'), 'chat');
    const deadline = Date.now() + 60_000;
    let r = tailReply(sent.turn_id, { dir, from: 0 });
    while (!r.done && Date.now() < deadline) {
      await new Promise((res) => setTimeout(res, 1000));
      r = tailReply(sent.turn_id, { dir, from: r.next });
    }
    assert.equal(r.done, true, 'no final reply within 60 s');
  },
);
