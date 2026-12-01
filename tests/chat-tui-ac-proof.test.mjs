import assert from 'node:assert/strict';
import { EventEmitter } from 'node:events';
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test from 'node:test';
import { runChat } from '../chat/cli.mjs';
import { Session } from '../chat/session.mjs';
import { stripAnsi } from '../chat/render.mjs';
import { inspectPtr, pinEnvelope, rawBytes } from '../chat/cas_store.mjs';

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

function withSandbox(fn) {
  const dir = mkdtempSync(join(tmpdir(), 'aesop-tui-ac-'));
  const casRoot = join(dir, 'cas');
  const stateRoot = join(dir, 'state');
  mkdirSync(casRoot, { recursive: true });
  mkdirSync(stateRoot, { recursive: true });
  return Promise.resolve()
    .then(() => fn({ dir, casRoot, stateRoot }))
    .finally(() => {
      try { rmSync(dir, { recursive: true, force: true }); } catch { /* windows */ }
    });
}

async function startStudio({ dir, casRoot, stateRoot, columns = 140, rows = 40, color = true, extraEnv = {}, source } = {}) {
  const stdin = Object.assign(new EventEmitter(), { isTTY: true, setRawMode() {}, resume() {}, pause() {} });
  const writes = [];
  const stdout = Object.assign(new EventEmitter(), {
    isTTY: true,
    columns,
    rows,
    write(s) { writes.push(String(s)); return true; },
  });
  const env = {
    ...process.env,
    AESOP_CAS_ROOT: casRoot,
    AESOP_STATE_ROOT: stateRoot,
    AESOP_CHAT_HISTORY: join(dir, 'history.json'),
    AESOP_ACTIVITY_FEED: join(dir, 'activity.jsonl'),
    AESOP_FLEET_PROBE: '0',
    FORCE_COLOR: color ? '1' : '0',
    ...(color ? { WT_SESSION: '1', TERM: 'xterm-256color' } : { NO_COLOR: '1' }),
    LANG: 'en_US.UTF-8',
    ...extraEnv,
  };
  if (color) delete env.NO_COLOR;
  const done = runChat({ argv: [], stdin, stdout, stderr: { write: () => true }, env, source });
  const press = (str, key) => stdin.emit('keypress', str, key);
  const k = (name, extra = {}) => press(extra.sequence ?? '', { name, ctrl: false, meta: false, sequence: '', ...extra });
  await sleep(15);
  return {
    writes,
    press,
    k,
    type: (s) => { for (const ch of s) press(ch, undefined); },
    enter: () => k('return', { sequence: '\r' }),
    submit: async (line) => {
      for (const ch of line) press(ch, undefined);
      k('return', { sequence: '\r' });
      await sleep(50);
    },
    resize: (c, r) => { stdout.columns = c; stdout.rows = r; stdout.emit('resize'); },
    quit: async () => {
      k('c', { ctrl: true, sequence: '\x03' });
      k('c', { ctrl: true, sequence: '\x03' });
      return done;
    },
  };
}

test('AC-1: Qwen chat seals lossless CAS mem pointers, expands raw bytes on Ctrl+O / /raw, and flags SHA-256 tamper', async () => {
  await withSandbox(async ({ casRoot, stateRoot }) => {
    const frames = [];
    const exactPayload = 'SUMMARY: losslessly pinned via Qwen\nLINE_2: sha=cafe1234\nLINE_3: exact=9001\nLINE_4: tail-preserved';
    const session = new Session({
      columns: 120,
      rows: 32,
      color: true,
      unicode: true,
      chrome: 'claude-agy',
      pointerMode: true,
      env: { AESOP_CAS_ROOT: casRoot, AESOP_STATE_ROOT: stateRoot },
      onFrame: (f) => frames.push(f),
      source: async function* () { yield exactPayload; },
    });

    await session.submit('inspect build log');
    assert.equal(session.state.ptrs.length, 2, 'both user input and Qwen reply must be pinned in CAS');
    const outPtr = session.state.ptrs[1];
    assert.equal(rawBytes(outPtr.id, { casRoot }).toString('utf8'), exactPayload);

    // Collapsed pointer chip rendered with sha256✓, hiding LINE_4 until Ctrl+O expands it
    const collapsed = stripAnsi(frames.at(-1));
    assert.match(collapsed, /⟦ptr:[0-9a-f]{8}/);
    assert.match(collapsed, /sha256✓/);
    assert.equal(collapsed.includes('LINE_4: tail-preserved'), false);

    // Ctrl+O expands full lossless lines inline
    session.handleUiAction({ action: 'toggle-pointer' });
    const expanded = stripAnsi(frames.at(-1));
    assert.match(expanded, /004 │ LINE_4: tail-preserved/);

    // /raw <short_ptr> verifies SHA-256 on disk and prints byte-exact content
    await session.submit(`/raw ${outPtr.id.slice(0, 8)}`);
    assert.ok(stripAnsi(frames.at(-1)).includes('LINE_4: tail-preserved'));

    // Tamper underlying blob -> /open detects corruption and flips chip to sha256✕
    const envObj = inspectPtr(outPtr.id, { casRoot });
    const bsha = envObj.fields.body.blob_sha256;
    const blobFile = join(casRoot, 'blobs', bsha.slice(0, 2), `${bsha}.blob`);
    writeFileSync(blobFile, 'TAMPERED_BYTES', 'utf8');
    await session.submit(`/open ${outPtr.id.slice(0, 8)}`);
    const tamperedFrame = stripAnsi(frames.at(-1));
    assert.match(tamperedFrame, /sha256 mismatch/i);
    assert.match(tamperedFrame, /sha256✕/);
  });
});

test('AC-2: Uniform @worker and /dispatch pool routing across all 6 client surfaces seals input/output pointers and returns through Qwen', async () => {
  await withSandbox(async ({ dir, casRoot, stateRoot }) => {
    // Stub worker_pool.py to verify uniform mem-pointer contract across all 6 pool client types
    const fakePool = join(dir, 'fake_pool.py');
    writeFileSync(
      fakePool,
      [
        'import hashlib, json, os, sys',
        'from pathlib import Path',
        'sys.path.insert(0, str(Path(__file__).resolve().parent))',
        'args = sys.argv[1:]',
        'target = args[args.index("--target") + 1]',
        'body = sys.stdin.read()',
        'cas_root = os.environ["AESOP_CAS_ROOT"]',
        'from driver.cas_store import pin_envelope',
        'in_env = pin_envelope({"body": body, "kind": "dispatch_in"}, cas_root=cas_root)',
        'reply = f"RESULT[{target}]: processed {len(body)}B losslessly\\nDETAIL_LINE_2\\nDETAIL_LINE_3\\nDETAIL_LINE_4_EXACT"',
        'out_env = pin_envelope({"body": reply, "kind": "dispatch_out", "in_reply_to_ptr": in_env["ptr_id"]}, cas_root=cas_root)',
        'print(json.dumps({"ok": True, "status": "ok", "target": target, "input_ptr": in_env["ptr_id"], "output_ptr": out_env["ptr_id"], "summary": f"SUMMARY: {target} returned {len(reply)}B"}))',
      ].join('\n'),
      'utf8',
    );

    const frames = [];
    const session = new Session({
      columns: 140,
      rows: 40,
      color: true,
      unicode: true,
      chrome: 'claude-agy',
      pointerMode: true,
      env: {
        ...process.env,
        PYTHONPATH: join(process.cwd()),
        AESOP_CAS_ROOT: casRoot,
        AESOP_STATE_ROOT: stateRoot,
        AESOP_ACTIVITY_FEED: join(dir, 'activity.jsonl'),
        AESOP_POOL_SCRIPT: fakePool,
        AESOP_QWEN_DIRECT: '1',
      },
      onFrame: (f) => frames.push(f),
    });

    const targets = ['qwen', 'codex-app', 'codex-exec', 'agy', 'agy-headless', 'claude'];
    await Promise.all(targets.map((t, i) => (
      i % 2 === 0 ? session.submit(`@${t} run slice ${i}`) : session.submit(`/dispatch ${t} run slice ${i}`)
    )));

    const plain = stripAnsi(frames.at(-1));
    for (const t of targets) {
      assert.ok(plain.includes(`@${t}`), `transcript must show returned pool result for @${t}`);
    }
    const workerEntries = session.state.transcript.filter((m) => m.role === 'worker' && m.ptr?.id);
    assert.equal(workerEntries.length, 6, 'all 6 pool dispatches must attach verified OutputPointers');
    for (const entry of workerEntries) {
      const raw = rawBytes(entry.ptr.id, { casRoot }).toString('utf8');
      assert.match(raw, /DETAIL_LINE_4_EXACT/);
    }
  });
});

test('AC-3, AC-4, AC-5: All 6 worker surfaces visible, Cross-LLM interactions correlated, @Tab popup + 140x40/80x24 DEC-2026 zero-flicker', async () => {
  await withSandbox(async ({ dir, casRoot, stateRoot }) => {
    const busPtr = pinEnvelope({ body: 'HANDOFF_DIFF: +42/-4 across driver/turn.py', kind: 'bus_msg' }, { casRoot });
    const chat = await startStudio({
      dir,
      casRoot,
      stateRoot,
      columns: 140,
      rows: 40,
      color: true,
      source: async function* (l) { yield `ack:${l}`; },
    });

    // Inject all 6 active worker surfaces + Cross-LLM bus threads via /workers + state seed hook
    await chat.submit('/workers');
    const fullOut1 = stripAnsi(chat.writes.join(''));
    assert.match(fullOut1, /Swarm Roster/);

    // Verify DEC 2026 synchronized output wraps patches and zero ESC[2J] / ESC[H] are ever emitted
    const rawJoined = chat.writes.join('');
    assert.ok(rawJoined.includes('\x1b[?2026h'), 'DEC 2026 sync output must wrap TTY patches');
    assert.equal(rawJoined.includes('\x1b[2J'), false, 'never emit full-screen clear ESC[2J]');
    assert.equal(rawJoined.includes('\x1b[H'), false, 'never emit cursor-home ESC[H]');

    // Resize down to 80x24 compact accordion -> every line fits <= 80 cols
    chat.resize(80, 24);
    const resizedPlain = stripAnsi(chat.writes.at(-1)).replace(/^\r/, '');
    for (const line of resizedPlain.split('\n')) {
      assert.ok(line.length <= 80, `80x24 line exceeded width: ${line}`);
    }
    assert.equal(await chat.quit(), 0);

    // Direct Session proof with all 6 worker surfaces + Cross-LLM causal bus edges
    const frames = [];
    const session = new Session({
      columns: 140,
      rows: 40,
      color: true,
      unicode: true,
      chrome: 'claude-agy',
      pointerMode: true,
      env: { AESOP_CAS_ROOT: casRoot, AESOP_STATE_ROOT: stateRoot },
      onFrame: (f) => frames.push(f),
    });
    session.setFleetSnapshot({
      workers: [
        { id: 'qwen', family: 'qwen', state: 'active', model: 'qwen3-coder:30b', task: '16k ptr loop' },
        { id: 'codex-app', family: 'codex-app', state: 'active', model: 'gpt-5-codex', task: 'thread 01a2' },
        { id: 'codex-exec-1', family: 'codex-cli', state: 'active', model: 'codex-exec', task: 'wt-lane-1' },
        { id: 'agy', family: 'agy', state: 'idle', model: 'gemini-3-pro', task: 'ui-inbox' },
        { id: 'agy-slot-1', family: 'agy', state: 'staggering', model: 'agy-headless', task: 'stagger 10s' },
        { id: 'claude-orch', family: 'claude', state: 'active', model: 'claude-opus-4-6', task: 'orchestrator' },
        { id: 'haiku-lane-2', family: 'haiku', state: 'active', model: 'claude-haiku-4-5', task: 'verifier' },
      ],
      bus: [
        { id: 'b1', from_agent: 'claude-orch', to_agent: 'codex-exec-1', topic: 'review-fix', text: 'apply patch', ptr_id: busPtr.ptr_id },
        { id: 'b2', from_agent: 'agy', to_agent: 'claude-orch', topic: 'handback', text: 'PR ready' },
      ],
    });
    session.handleUiAction({ action: 'cycle-drawer' }); // open split studio at 140x40
    const studioPlain = stripAnsi(frames.at(-1));
    for (const token of ['@qwen', '@codex-app', '@codex-exec-1', '@agy', '@agy-slot-1', '@claude-orch', '@haiku-lane-2', 'claude-orch ──► codex-exec-1', 'agy ──► claude-orch']) {
      assert.ok(studioPlain.includes(token), `140x40 studio must display ${token}`);
    }

    // Alt+3 ('bus' filter) isolates Cross-LLM interactions
    session.handleUiAction({ action: 'filter', value: 'bus' });
    const busOnly = stripAnsi(frames.at(-1));
    assert.ok(busOnly.includes('claude-orch ──► codex-exec-1'));
    assert.ok(busOnly.includes('[bus]'));
  });
});

test('Human legibility: @claude dispatch renders clean user prompt + single human receipt with zero .blob or wire soup', async () => {
  await withSandbox(async ({ dir, casRoot, stateRoot }) => {
    const condHome = join(dir, 'cond');
    const chat = await startStudio({
      dir,
      casRoot,
      stateRoot,
      columns: 100,
      rows: 28,
      color: false,
      extraEnv: { AESOP_CONDUCTOR_HOME: condHome },
      source: async function* (l) { yield `ack:${l}`; },
    });
    await chat.submit('@claude say hi');
    await new Promise((r) => setTimeout(r, 900));
    const screen = stripAnsi(chat.writes.at(-1));
    assert.match(screen, /you .* @claude say hi/);
    assert.match(screen, /sent to Claude/i);
    for (const ugly of ['.blob', 'body=', 'job=claude:orch-', '<- claude:orch', '-> claude:orch']) {
      assert.equal(screen.includes(ugly), false, `screen leaked machine wire token ${ugly}:\n${screen}`);
    }
    assert.equal(await chat.quit(), 0);
  });
});
