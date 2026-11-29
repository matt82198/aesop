// Ollama context window sizing: native /api/chat with options.num_ctx, and a refusal (no answer) when input exceeds the window.
import assert from 'node:assert/strict';
import http from 'node:http';
import test from 'node:test';
import { harnessSource, loadRegistry, reportedCount, sizeOllamaContext } from '../chat/harness.mjs';

function startFake(handler) {
  const requests = [];
  const server = http.createServer((req, res) => {
    let body = '';
    req.on('data', (c) => { body += c; });
    req.on('end', () => { requests.push({ url: req.url, body: JSON.parse(body || '{}') }); handler(req, res); });
  });
  return new Promise((resolve) => server.listen(0, '127.0.0.1', () => resolve({
    port: server.address().port, requests, close: () => new Promise((r) => { server.closeAllConnections?.(); server.close(r); }),
  })));
}
const frame = (o) => `${JSON.stringify(o)}\n`;
const ndjson = (res) => {
  res.writeHead(200, { 'content-type': 'application/x-ndjson' });
  res.write(frame({ message: { role: 'assistant', content: 'man' }, done: false }));
  res.write(frame({ message: { role: 'assistant', content: 'go' }, done: false }));
  res.end(frame({ message: { role: 'assistant', content: '' }, done: true, prompt_eval_count: 7, eval_count: 2 }));
};
const sse = (res) => {
  res.writeHead(200, { 'content-type': 'text/event-stream' });
  res.write(`data: ${JSON.stringify({ choices: [{ delta: { content: 'ok' } }] })}\n\n`);
  res.end('data: [DONE]\n\n');
};
const registryFor = (id, port, extra = {}) => {
  const r = loadRegistry(undefined);
  r.providers.set(id, { id, refused: null, raw: { type: 'openai', base_url: `http://127.0.0.1:${port}/v1`, models: 'any', is_local: true, ...extra } });
  return r;
};
async function run(registry, id, line, notes = []) {
  const src = harnessSource(registry, () => ({ provider: id, model: 'm' }), {}, { notify: (t) => notes.push(t) });
  let text = '';
  for await (const c of src(line)) text += c;
  return text;
}

test('ollama uses native /api/chat and declares num_ctx sized to the prompt', async () => {
  const fake = await startFake((req, res) => ndjson(res));
  try {
    const text = await run(registryFor('ollama', fake.port), 'ollama', 'x'.repeat(35000));
    assert.equal(text, 'mango');
    assert.equal(fake.requests[0].url, '/api/chat');
    const n = fake.requests[0].body.options.num_ctx;
    assert.ok(n >= 10000 + 1024, `num_ctx ${n} must cover ~10000 prompt tokens plus a reply reserve`);
    assert.ok(n <= 32768);
  } finally { await fake.close(); }
});

test('num_ctx has a floor for short prompts and honors num_ctx_max and model_max_ctx', async () => {
  const fake = await startFake((req, res) => ndjson(res));
  try {
    await run(registryFor('ollama', fake.port), 'ollama', 'hi');
    assert.ok(fake.requests[0].body.options.num_ctx >= 4096);
    await run(registryFor('ollama', fake.port, { num_ctx_max: 8192 }), 'ollama', 'x'.repeat(8000));
    assert.equal(fake.requests[1].body.options.num_ctx, 8192);
    await run(registryFor('ollama', fake.port, { model_max_ctx: 6144 }), 'ollama', 'x'.repeat(8000));
    assert.equal(fake.requests[2].body.options.num_ctx, 6144);
  } finally { await fake.close(); }
});

test('oversized input is refused before any request, naming the estimate and the window', async () => {
  // Finding f-c850a8af: a cut view must never be answered. 70000 characters at 2 per token is 35000 tokens.
  const fake = await startFake((req, res) => ndjson(res));
  try {
    const notes = [];
    const text = await run(registryFor('ollama', fake.port, { num_ctx_max: 8192 }), 'ollama', 'x'.repeat(70000), notes);
    assert.equal(text, '');
    assert.equal(fake.requests.length, 0);
    assert.equal(notes.length, 1);
    assert.match(notes[0], /^error: ollama: window: input ~35000 tokens \(2 characters per token\) does not fit the model window 8192; /);
    const quiet = [];
    await run(registryFor('ollama', fake.port), 'ollama', 'short', quiet);
    assert.deepEqual(quiet, []);
  } finally { await fake.close(); }
});

test('non-ollama OpenAI-compatible providers are unaffected', async () => {
  const fake = await startFake((req, res) => sse(res));
  try {
    const notes = [];
    const text = await run(registryFor('other', fake.port), 'other', 'x'.repeat(200000), notes);
    assert.equal(text, 'ok');
    assert.equal(fake.requests[0].url, '/v1/chat/completions');
    assert.equal(fake.requests[0].body.options, undefined);
    assert.deepEqual(notes, []);
  } finally { await fake.close(); }
});

// ---- bucketed + sticky num_ctx (stops Ollama reloading the model on every ctx change) ----
const tokMsg = (tokens) => [{ role: 'user', content: 'x'.repeat(Math.round(tokens * 3.5)) }];

test('buckets: smallest of 8192/16384/32768 that fits estimate + reserve, at the edges', () => {
  assert.equal(sizeOllamaContext(tokMsg(10)).numCtx, 8192);
  assert.equal(sizeOllamaContext(tokMsg(8192 - 1024)).numCtx, 8192);
  assert.equal(sizeOllamaContext(tokMsg(8192 - 1024 + 1)).numCtx, 16384);
  assert.equal(sizeOllamaContext(tokMsg(16384 - 1024)).numCtx, 16384);
  assert.equal(sizeOllamaContext(tokMsg(16384 - 1024 + 1)).numCtx, 32768);
  const over = sizeOllamaContext(tokMsg(40000));
  assert.equal(over.numCtx, 32768);
  assert.equal(over.truncates, true);
});

test('buckets are filtered by num_ctx_max and model_max_ctx, and configurable via num_ctx_buckets', () => {
  const hi = [{ role: 'user', content: 'hi' }];
  assert.equal(sizeOllamaContext(hi, { num_ctx_buckets: [12000, 24000] }).numCtx, 12000);
  assert.equal(sizeOllamaContext(hi, { num_ctx_buckets: [32768] }).numCtx, 32768);
  assert.equal(sizeOllamaContext(tokMsg(10000), { num_ctx_buckets: [8192, 16384], num_ctx_max: 12000 }).numCtx, 8192);
  assert.equal(sizeOllamaContext(tokMsg(20000), { model_max_ctx: 16384 }).numCtx, 16384);
});

test('sticky: a long conversation sends a non-decreasing num_ctx and a short turn never shrinks it', async () => {
  const fake = await startFake((req, res) => ndjson(res));
  try {
    const reg = registryFor('ollama', fake.port);
    // Sized at 3.5 chars per token, then raised to the bucket the 2-chars-per-token estimate needs (finding f-c850a8af):
    // 200 chars fit 8192; 20000 chars (10000 conservative tokens + 1024) need 16384; 60000 chars need 32768.
    for (const n of [200, 20000, 5, 60000, 5]) await run(reg, 'ollama', 'x'.repeat(n));
    const seq = fake.requests.map((r) => r.body.options.num_ctx);
    assert.deepEqual(seq, [8192, 16384, 16384, 32768, 32768]);
  } finally { await fake.close(); }
});

test('sticky: growth then a short turn keeps the larger bucket', async () => {
  const fake = await startFake((req, res) => ndjson(res));
  try {
    const reg = registryFor('ollama', fake.port);
    await run(reg, 'ollama', 'x'.repeat(35000)); // 17500 conservative tokens + 1024 -> 32768
    await run(reg, 'ollama', 'tiny');
    assert.deepEqual(fake.requests.map((r) => r.body.options.num_ctx), [32768, 32768]);
  } finally { await fake.close(); }
});

test('reload notice is emitted exactly when the bucket grows, not on first send or steady state', async () => {
  const fake = await startFake((req, res) => ndjson(res));
  try {
    const reg = registryFor('ollama', fake.port);
    const notes = [];
    await run(reg, 'ollama', 'tiny', notes);
    await run(reg, 'ollama', 'tiny', notes);
    assert.deepEqual(notes, []);
    await run(reg, 'ollama', 'x'.repeat(30720), notes);
    assert.deepEqual(notes, ['growing model window to 16384 (Ollama reloads the model; this can take ~20 s)']);
    await run(reg, 'ollama', 'tiny', notes);
    assert.equal(notes.length, 1);
  } finally { await fake.close(); }
});

// Finding f-c850a8af backstop: the server's own prompt count (prompt_eval_count) decides whether a reply was cut.
const nativeReply = (promptCount) => (req, res) => {
  res.writeHead(200, { 'content-type': 'application/x-ndjson' });
  res.write(frame({ message: { role: 'assistant', content: 'hel' }, done: false }));
  res.write(frame({ message: { role: 'assistant', content: 'lo' }, done: false }));
  const done = { message: { role: 'assistant', content: '' }, done: true, eval_count: 2 };
  if (promptCount !== null) done.prompt_eval_count = promptCount;
  res.end(frame(done));
};

test('a reply whose reported prompt count fills the sent window is refused after its text was printed', async () => {
  const fake = await startFake(nativeReply(8192));
  try {
    const notes = [];
    const text = await run(registryFor('ollama', fake.port, { num_ctx_buckets: [8192] }), 'ollama', 'hi', notes);
    assert.equal(text, 'hello');
    assert.equal(fake.requests[0].body.options.num_ctx, 8192);
    assert.equal(notes.length, 1, notes.join('\n'));
    assert.match(notes[0], /^error: ollama: window: .*server reported a full window/);
  } finally { await fake.close(); }
});

test('a reported prompt count comfortably below the window, or none at all, is unchanged', async () => {
  for (const count of [7, 8191, null]) {
    const fake = await startFake(nativeReply(count));
    try {
      const notes = [];
      const text = await run(registryFor('ollama', fake.port, { num_ctx_buckets: [8192] }), 'ollama', 'hi', notes);
      assert.equal(text, 'hello', `count ${count}`);
      assert.deepEqual(notes, [], `count ${count}`);
    } finally { await fake.close(); }
  }
});

// Parity with driver/turn_stream.py: the done frames' prompt counts are read by the same rules on both sides.
// Each done line is one raw JSON line, so a literal such as NaN is handed to the parser as it is.
const rawDoneReply = (...doneLines) => (req, res) => {
  res.writeHead(200, { 'content-type': 'application/x-ndjson' });
  res.write(frame({ message: { role: 'assistant', content: 'hel' }, done: false }));
  res.write(frame({ message: { role: 'assistant', content: 'lo' }, done: false }));
  for (const line of doneLines) res.write(`${line}\n`);
  res.end();
};
const doneLine = (countLiteral) => `{"done":true,"eval_count":2,"prompt_eval_count":${countLiteral}}`;
async function runRaw(doneLines, notes) {
  const fake = await startFake(rawDoneReply(...doneLines));
  try {
    const text = await run(registryFor('ollama', fake.port, { num_ctx_buckets: [8192] }), 'ollama', 'hi', notes);
    return text;
  } finally { await fake.close(); }
}

test('ruling 1: NaN and Infinity tokens are not JSON, so the stream ends interrupted (exit 4 on the CLI), text kept', async () => {
  for (const literal of ['NaN', 'Infinity', '-Infinity']) {
    const notes = [];
    const text = await runRaw([doneLine(literal)], notes);
    assert.equal(text, 'hello', literal);
    assert.deepEqual(notes, ['stream interrupted from ollama'], literal);
  }
});

test('ruling 1: a numeric +Infinity (1e400) is a refusal, as in the driver', async () => {
  const notes = [];
  const text = await runRaw([doneLine('1e400')], notes);
  assert.equal(text, 'hello');
  assert.equal(notes.length, 1, notes.join('\n'));
  assert.match(notes[0], /^error: ollama: window: server reported a full window/);
});

test('ruling 2: a count sent as a numeric string is that number; any other string is no usable count', async () => {
  for (const literal of ['"8192"', '"9000"', '8192.5', '"+Infinity"', '"Infinity"', '"inf"', '"1e400"']) {
    const notes = [];
    await runRaw([doneLine(literal)], notes);
    assert.match(notes[0] ?? '', /^error: ollama: window: /, literal);
  }
  for (const literal of ['"8191"', '" 8191 "', '"abc"', '"NaN"', '"-Infinity"', '"-1e400"', '""']) {
    const notes = [];
    const text = await runRaw([doneLine(literal)], notes);
    assert.equal(text, 'hello', literal);
    assert.deepEqual(notes, [], literal);
  }
});

test('ruling 3: booleans, lists and objects are no usable count and nothing throws', async () => {
  for (const literal of ['true', 'false', '[8192]', '{"n":8192}', '-5']) {
    const notes = [];
    const text = await runRaw([doneLine(literal)], notes);
    assert.equal(text, 'hello', literal);
    assert.deepEqual(notes, [], literal);
  }
});

test('ruling 4: any done frame at or above the window refuses the turn, in either order', async () => {
  const refusedA = [];
  await runRaw([doneLine('8192'), doneLine('100')], refusedA);
  assert.equal(refusedA.length, 1, refusedA.join('\n'));
  assert.match(refusedA[0], /^error: ollama: window: /);
  const refusedB = [];
  await runRaw([doneLine('100'), doneLine('8192')], refusedB);
  assert.equal(refusedB.length, 1, refusedB.join('\n'));
  const kept = [];
  const text = await runRaw([doneLine('100'), doneLine('200')], kept);
  assert.equal(text, 'hello');
  assert.deepEqual(kept, []);
});

// PR 1512 round 3, ruling 1: a window refusal is final on the node chat path exactly as on the Python path.
// Two providers on one route with fallback_on "any": provider B must receive nothing after A refuses for window.
function routeOf(idA, portA, idB, portB, extraA = {}) {
  const r = loadRegistry(undefined);
  r.providers.set(idA, { id: idA, refused: null, raw: { type: 'openai', base_url: `http://127.0.0.1:${portA}/v1`, models: 'any', is_local: true, ...extraA } });
  r.providers.set(idB, { id: idB, refused: null, raw: { type: 'openai', base_url: `http://127.0.0.1:${portB}/v1`, models: 'any', is_local: true } });
  r.routes.set('chat', { target: null, candidates: [{ provider: idA, model: 'm' }, { provider: idB, model: 'm' }], fallback: [], fallbackOn: 'any', strategy: null });
  return r;
}
const status500 = (code, body) => (req, res) => { res.writeHead(code, { 'content-type': 'application/json' }); res.end(JSON.stringify(body)); };

test('ruling 1: a pre-request window refusal on A is final; B receives zero requests and the line keeps its ollama: window: text', async () => {
  const a = await startFake((req, res) => ndjson(res));
  const b = await startFake((req, res) => sse(res));
  try {
    const notes = [];
    const text = await run(routeOf('ollama', a.port, 'b', b.port, { num_ctx_max: 8192 }), 'ollama', 'x'.repeat(70000), notes);
    assert.equal(text, '');
    assert.equal(a.requests.length, 0);
    assert.equal(b.requests.length, 0, 'provider B must never be sent a turn A refused for window');
    assert.equal(notes.length, 1, notes.join('\n'));
    assert.match(notes[0], /^error: ollama: window: input ~35000 tokens/);
    assert.ok(!notes.some((n) => n.startsWith('falling back')), notes.join('\n'));
  } finally { await a.close(); await b.close(); }
});

test('ruling 1: a post-response window refusal on A (streamed text already printed) is final; B receives zero requests', async () => {
  const a = await startFake(nativeReply(8192));
  const b = await startFake((req, res) => sse(res));
  try {
    const notes = [];
    const text = await run(routeOf('ollama', a.port, 'b', b.port, { num_ctx_buckets: [8192] }), 'ollama', 'hi', notes);
    assert.equal(text, 'hello');
    assert.equal(b.requests.length, 0, 'provider B must never be sent a turn A refused for window');
    assert.equal(notes.length, 1, notes.join('\n'));
    assert.match(notes[0], /^error: ollama: window: server reported a full window/);
  } finally { await a.close(); await b.close(); }
});

test('ruling 1: a non-window failure on A still falls back to B under fallback_on "any" (pinned)', async () => {
  const a = await startFake(status500(401, { error: 'nope' }));
  const b = await startFake((req, res) => sse(res));
  try {
    const notes = [];
    const text = await run(routeOf('ollama', a.port, 'b', b.port), 'ollama', 'hi', notes);
    assert.equal(text, 'ok');
    assert.equal(b.requests.length, 1);
    assert.deepEqual(notes, ['error: ollama: auth: HTTP 401: nope', 'falling back: ollama -> b (auth)']);
  } finally { await a.close(); await b.close(); }
});

// PR 1512 round 3, ruling 2 on the node path: the declared provider is case-folded, so "Ollama" is the native guarded route.
test('ruling 2: a provider named "Ollama" is the native /api/chat route and its window is guarded', async () => {
  const fake = await startFake((req, res) => ndjson(res));
  try {
    const text = await run(registryFor('Ollama', fake.port), 'Ollama', 'x'.repeat(35000));
    assert.equal(text, 'mango');
    assert.equal(fake.requests[0].url, '/api/chat');
    const refused = await startFake((req, res) => ndjson(res));
    try {
      const notes = [];
      await run(registryFor('Ollama', refused.port, { num_ctx_max: 8192 }), 'Ollama', 'x'.repeat(70000), notes);
      assert.equal(refused.requests.length, 0);
      assert.match(notes[0], /^error: Ollama: window: input ~/);
    } finally { await refused.close(); }
  } finally { await fake.close(); }
});

// PR 1512 round 3, ruling 3: reportedCount treats a numeric string exactly like the number it denotes.
test('ruling 3: reportedCount: infinite spellings are +Infinity, negatives and non-numeric values are no usable count', () => {
  for (const v of ['+Infinity', 'Infinity', 'inf', '+inf', '1e400', ' 1e400 ', Infinity]) assert.equal(reportedCount(v), Infinity, String(v));
  for (const v of ['-Infinity', '-inf', '-1e400', 'NaN', 'abc', '', '1e', -5, -0.5, -Infinity, NaN, true, null, [], {}]) assert.equal(reportedCount(v), null, String(v));
  assert.equal(reportedCount('4096'), 4096);
  assert.equal(reportedCount(0), 0);
});

test('only ASCII text denotes a count', () => {
  for (const value of ['\u0131nf', '+\u0130nFiNiTy', '\u00a0inf', '4096\u2003']) {
    assert.equal(reportedCount(value), null, value);
  }
  assert.equal(reportedCount(' \t+InFiNiTy '), Infinity);
});

test('negative zero is no usable count', () => {
  for (const value of [-0, '-0', ' -0.0 ', '-1e-400']) assert.equal(reportedCount(value), null);
  for (const value of [0, '+0', '1e-400']) assert.equal(reportedCount(value), 0);
});

test('num_ctx_buckets from provider config is honored on the wire', async () => {
  const fake = await startFake((req, res) => ndjson(res));
  try {
    await run(registryFor('ollama', fake.port, { num_ctx_buckets: [12288] }), 'ollama', 'hi');
    assert.equal(fake.requests[0].body.options.num_ctx, 12288);
  } finally { await fake.close(); }
});
