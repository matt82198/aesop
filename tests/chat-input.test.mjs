import { test } from 'node:test';
import { strict as assert } from 'node:assert';
import { dirname, join } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

// S1 spec for chat/input.mjs (the pure line-editor reducer and the slash-command parser).
// Drives the real module with readline-shaped key objects; no source-text inspection.
//
// Pinned surface (assumptions listed in the S1 hand-back):
//   createInputState() -> {inputBuffer, cursor, history, historyIndex, ...}
//   applyKey(state, key) -> {state, effect}
//       effect: null | {type:'submit', line} | {type:'quit'} | {type:'hint', text}
//   parseSlash(line) -> null for non-commands | {command, arg?} | {error: string}
//
// Key objects follow node:readline keypress shape: {name, ctrl, meta, sequence}. Enter is
// name 'return'; the implementation must also accept name 'enter'.
//
// Run: node --test --test-reporter=tap tests/chat-input.test.mjs

const testDir = dirname(fileURLToPath(import.meta.url));
const inputPath = join(testDir, '..', 'chat', 'input.mjs');

async function loadInput() {
  return import(pathToFileURL(inputPath).href);
}

const ch = (c) => ({ name: c, ctrl: false, meta: false, sequence: c });
const named = (name) => ({ name, ctrl: false, meta: false, sequence: '' });
const ctrl = (name) => ({ name, ctrl: true, meta: false, sequence: '' });
const enter = () => named('return');
const up = () => named('up');
const down = () => named('down');

function typeAll(applyKey, state, text) {
  let s = state;
  for (const c of text) s = applyKey(s, ch(c)).state;
  return s;
}

test('input_printable_key_inserts_at_cursor', async () => {
  const { applyKey, createInputState } = await loadInput();
  const s = { ...createInputState(), inputBuffer: 'ac', cursor: 1 };
  const r = applyKey(s, ch('b'));
  assert.equal(r.state.inputBuffer, 'abc', 'printable key must insert at the cursor');
  assert.equal(r.state.cursor, 2, 'cursor must advance past the inserted character');
});

test('input_backspace_deletes_before_cursor_and_is_noop_at_start', async () => {
  const { applyKey, createInputState } = await loadInput();
  const mid = applyKey({ ...createInputState(), inputBuffer: 'abc', cursor: 2 }, named('backspace'));
  assert.equal(mid.state.inputBuffer, 'ac', 'backspace must delete the character before the cursor');
  assert.equal(mid.state.cursor, 1);
  const start = applyKey({ ...createInputState(), inputBuffer: 'abc', cursor: 0 }, named('backspace'));
  assert.equal(start.state.inputBuffer, 'abc', 'backspace at column 0 must not change the buffer');
  assert.equal(start.state.cursor, 0);
});

test('input_left_and_right_move_cursor_and_clamp_at_bounds', async () => {
  const { applyKey, createInputState } = await loadInput();
  const base = { ...createInputState(), inputBuffer: 'abc', cursor: 1 };
  assert.equal(applyKey(base, named('left')).state.cursor, 0, 'left moves one column back');
  assert.equal(applyKey({ ...base, cursor: 0 }, named('left')).state.cursor, 0, 'left clamps at 0');
  assert.equal(applyKey(base, named('right')).state.cursor, 2, 'right moves one column forward');
  assert.equal(applyKey({ ...base, cursor: 3 }, named('right')).state.cursor, 3, 'right clamps at buffer end');
});

test('input_home_and_end_move_to_line_bounds', async () => {
  const { applyKey, createInputState } = await loadInput();
  const base = { ...createInputState(), inputBuffer: 'hello', cursor: 2 };
  assert.equal(applyKey(base, named('home')).state.cursor, 0, 'home moves to column 0');
  assert.equal(applyKey(base, named('end')).state.cursor, 5, 'end moves to the buffer length');
});

test('input_ctrl_u_clears_the_line', async () => {
  const { applyKey, createInputState } = await loadInput();
  const r = applyKey({ ...createInputState(), inputBuffer: 'hello world', cursor: 3 }, ctrl('u'));
  assert.equal(r.state.inputBuffer, '', 'ctrl-u must clear the whole input line');
  assert.equal(r.state.cursor, 0, 'cursor must return to 0 after clearing');
});

test('input_ctrl_c_once_prints_hint_and_does_not_quit', async () => {
  const { applyKey, createInputState } = await loadInput();
  const r = applyKey(createInputState(), ctrl('c'));
  assert.ok(r.effect !== null, 'the first ctrl-c must produce an effect (the hint)');
  assert.equal(r.effect.type, 'hint', 'the first ctrl-c must print a hint');
  assert.notEqual(r.effect.type, 'quit', 'a single ctrl-c must not quit');
});

test('input_ctrl_c_twice_quits', async () => {
  const { applyKey, createInputState } = await loadInput();
  const first = applyKey(createInputState(), ctrl('c'));
  const second = applyKey(first.state, ctrl('c'));
  assert.equal(second.effect?.type, 'quit', 'a second consecutive ctrl-c must quit');
});

test('input_ctrl_c_counter_resets_after_another_key', async () => {
  const { applyKey, createInputState } = await loadInput();
  const first = applyKey(createInputState(), ctrl('c'));
  const typed = applyKey(first.state, ch('a'));
  const again = applyKey(typed.state, ctrl('c'));
  assert.notEqual(again.effect?.type, 'quit', 'a ctrl-c separated by another key must not quit');
});

test('input_enter_submits_line_and_clears_buffer', async () => {
  const { applyKey, createInputState } = await loadInput();
  const typed = typeAll(applyKey, createInputState(), 'hi');
  const r = applyKey(typed, enter());
  assert.equal(r.effect?.type, 'submit', 'enter must submit the buffer');
  assert.equal(r.effect.line, 'hi', 'the submitted line must be the buffer contents');
  assert.equal(r.state.inputBuffer, '', 'the buffer must be cleared after submit');
  assert.equal(r.state.cursor, 0, 'the cursor must reset after submit');
});

test('input_up_and_down_walk_history_and_restore_draft', async () => {
  const { applyKey, createInputState } = await loadInput();
  let s = createInputState();
  for (const line of ['one', 'two']) {
    s = applyKey(typeAll(applyKey, s, line), enter()).state;
  }
  s = typeAll(applyKey, s, 'dr');

  let r = applyKey(s, up());
  assert.equal(r.state.inputBuffer, 'two', 'up recalls the most recent entry');
  r = applyKey(r.state, up());
  assert.equal(r.state.inputBuffer, 'one', 'a second up recalls the entry before it');
  r = applyKey(r.state, down());
  assert.equal(r.state.inputBuffer, 'two', 'down walks forward through history');
  r = applyKey(r.state, down());
  assert.equal(r.state.inputBuffer, 'dr', 'down past the newest entry restores the unsent draft');
});

// Node readline (v24, verified) reports a bracketed paste as key names 'paste-start' and
// 'paste-end'; the newlines inside the paste arrive as 'enter' keys with sequence '\n'.
const pasteStart = () => named('paste-start');
const pasteEnd = () => named('paste-end');
const newline = () => ({ name: 'enter', ctrl: false, meta: false, sequence: '\n' });

test('input_bracketed_paste_keeps_embedded_newlines_as_literal_text', async () => {
  const { applyKey, createInputState } = await loadInput();
  let s = applyKey(createInputState(), pasteStart()).state;
  s = typeAll(applyKey, s, 'first');
  s = applyKey(s, newline()).state;
  s = typeAll(applyKey, s, 'second');
  const r = applyKey(s, pasteEnd());
  assert.notEqual(r.effect?.type, 'submit', 'an embedded newline inside a bracketed paste must not submit');
  assert.equal(r.state.inputBuffer, 'first\nsecond', 'the whole paste must land in the buffer as literal text, newlines included');
});

test('input_bracketed_paste_submits_once_on_plain_enter_after_paste_end', async () => {
  const { applyKey, createInputState } = await loadInput();
  let s = applyKey(createInputState(), pasteStart()).state;
  s = typeAll(applyKey, s, 'first');
  s = applyKey(s, newline()).state;
  s = typeAll(applyKey, s, 'second');
  s = applyKey(s, pasteEnd()).state;
  const r = applyKey(s, enter());
  assert.equal(r.effect?.type, 'submit', 'a plain Enter after the paste end must submit');
  assert.equal(r.effect.line, 'first\nsecond', 'that one submit must carry the whole multi-line paste');
});

test('input_mid_line_backslash_passes_through_unchanged', async () => {
  const { applyKey, createInputState } = await loadInput();
  const typed = typeAll(applyKey, createInputState(), 'a\\b');
  const r = applyKey(typed, enter());
  assert.equal(r.effect?.type, 'submit', 'a backslash that is not the last character must not continue the line');
  assert.equal(r.effect.line, 'a\\b', 'a mid-line backslash must be submitted unchanged (typing a\\b submits as a\\b)');
});

test('input_backslash_enter_continues_instead_of_submitting', async () => {
  const { applyKey, createInputState } = await loadInput();
  const typed = typeAll(applyKey, createInputState(), 'foo\\');
  const r = applyKey(typed, enter());
  assert.notEqual(r.effect?.type, 'submit', 'a line ending in a backslash must not submit on enter');
  assert.ok(r.state.inputBuffer.includes('\n'), 'the continuation must start a new line inside the buffer');
});

test('input_multiline_continuation_submits_joined_lines', async () => {
  const { applyKey, createInputState } = await loadInput();
  let s = applyKey(typeAll(applyKey, createInputState(), 'foo\\'), enter()).state;
  s = typeAll(applyKey, s, 'bar');
  const r = applyKey(s, enter());
  assert.equal(r.effect?.type, 'submit', 'enter on a non-continued line must submit the whole block');
  assert.equal(r.effect.line, 'foo\nbar', 'the continuation backslash is dropped and the lines are joined with newline');
});

test('parse_slash_recognises_each_documented_command', async () => {
  const { parseSlash } = await loadInput();
  assert.equal(parseSlash('/help').command, 'help', '/help must parse to command help');
  assert.equal(parseSlash('/auth').command, 'auth', '/auth must parse to command auth');
  assert.equal(parseSlash('/clear').command, 'clear', '/clear must parse to command clear');
  assert.equal(parseSlash('/exit').command, 'exit', '/exit must parse to command exit');
  assert.equal(parseSlash('/quit').command, 'quit', '/quit must parse to command quit');
});

test('parse_slash_model_carries_provider_slash_model', async () => {
  const { parseSlash } = await loadInput();
  const parsed = parseSlash('/model anthropic/claude-opus-5');
  assert.equal(parsed.command, 'model', '/model must parse to command model');
  assert.equal(parsed.arg, 'anthropic/claude-opus-5', 'the provider/model argument must be carried verbatim');
});

test('parseSlash accepts /status and /status all', async () => {
  const { parseSlash } = await loadInput();
  assert.deepEqual(parseSlash('/status'), { command: 'status' });
  assert.deepEqual(parseSlash('/status all'), { command: 'status', arg: 'all' });
});

test('parse_slash_unknown_command_returns_error_object_without_throwing', async () => {
  const { parseSlash } = await loadInput();
  let result;
  assert.doesNotThrow(() => {
    result = parseSlash('/nosuchcommand');
  }, 'an unknown slash command must never throw');
  assert.ok(result && typeof result === 'object', 'an unknown slash command must return an object');
  assert.ok(
    typeof result.error === 'string' && result.error.length > 0,
    `an unknown slash command must return {error: non-empty string}; got ${JSON.stringify(result)}`,
  );
});

test('parse_slash_plain_text_is_not_a_command', async () => {
  const { parseSlash } = await loadInput();
  assert.equal(parseSlash('hello there'), null, 'a line without a leading slash is not a slash command');
});

// ---------------------------------------------------------------------------
// chat/session.mjs: streaming and /model (kept in this file: the lane's file list allows four test files)
// ---------------------------------------------------------------------------

const sessionPath = join(testDir, '..', 'chat', 'session.mjs');
const ANSI = /\x1b\[[0-9;?]*[A-Za-z]/g;
const stripAnsi = (s) => s.replace(ANSI, '');
const TIMEOUT_MS = 3000;

async function loadSession() {
  return import(pathToFileURL(sessionPath).href);
}

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

/** Rejects if the awaited promise does not settle within TIMEOUT_MS, so a hang becomes a failure. */
function withTimeout(promise, label) {
  let timer;
  const guard = new Promise((_, reject) => {
    timer = setTimeout(() => reject(new Error(`timed out waiting for ${label}`)), TIMEOUT_MS);
  });
  return Promise.race([promise, guard]).finally(() => clearTimeout(timer));
}

async function* chunksOf(parts) {
  for (const p of parts) yield p;
}

const BASE_STATUS = {
  model: 'claude-haiku-5-5',
  provider: 'anthropic',
  cwd: '/work',
  tokens: 0,
  elapsedMs: 0,
  spinnerTick: 0,
};

test('session_first_chunk_is_framed_before_stream_ends', async () => {
  const { Session } = await loadSession();
  const frames = [];
  const firstSeen = deferred();
  let streamEnded = false;
  let endedWhenFirstFrameSeen = null;
  let releaseRest;
  const rest = new Promise((res) => {
    releaseRest = res;
  });

  async function* backend() {
    yield 'Hel';
    await rest;
    yield 'lo';
    streamEnded = true;
  }

  const session = new Session({
    columns: 80,
    rows: 24,
    color: false,
    status: { ...BASE_STATUS },
    onFrame: (frame) => {
      frames.push(frame);
      if (stripAnsi(frame).includes('Hel') && endedWhenFirstFrameSeen === null) {
        endedWhenFirstFrameSeen = streamEnded;
        firstSeen.resolve();
      }
    },
  });

  const turn = session.submit('hi', backend());
  await withTimeout(firstSeen.promise, 'a frame containing the first chunk "Hel"');
  assert.equal(
    endedWhenFirstFrameSeen,
    false,
    'the frame with the first chunk must be emitted while the backend stream is still open (true streaming)',
  );
  releaseRest();
  await withTimeout(turn, 'the turn to complete');

  const last = stripAnsi(frames[frames.length - 1]);
  assert.ok(last.includes('Hello'), `the final frame must contain the full streamed reply; got:\n${last}`);
});

test('session_model_command_switches_status_without_touching_transcript', async () => {
  const { Session } = await loadSession();
  const session = new Session({
    columns: 80,
    rows: 24,
    color: false,
    status: { ...BASE_STATUS },
    onFrame: () => {},
  });

  await withTimeout(session.submit('hi', chunksOf(['hello back'])), 'the first turn');
  const transcriptBefore = JSON.stringify(session.state.transcript);
  assert.ok(session.state.transcript.length > 0, 'control: the first turn must leave transcript entries');

  await withTimeout(session.submit('/model anthropic/claude-opus-5'), 'the /model command');

  assert.equal(session.state.status.model, 'claude-opus-5', '/model must set status.model to the model part');
  assert.equal(session.state.status.provider, 'anthropic', '/model must set status.provider to the provider part');
  assert.equal(
    JSON.stringify(session.state.transcript),
    transcriptBefore,
    '/model must not add to, remove from, or edit the transcript',
  );
});

test('input_ctrl_d_on_empty_buffer_quits', async () => {
  const { applyKey, createInputState } = await loadInput();
  const r = applyKey(createInputState(), ctrl('d'));
  assert.equal(r.effect?.type, 'quit', 'ctrl-d on an empty buffer must yield the quit effect (EOF convention)');
});

test('input_ctrl_d_on_non_empty_buffer_forward_deletes_and_does_not_quit', async () => {
  const { applyKey, createInputState } = await loadInput();
  const base = { ...createInputState(), inputBuffer: 'abc', cursor: 1 };
  const r = applyKey(base, ctrl('d'));
  assert.notEqual(r.effect?.type, 'quit', 'ctrl-d on a non-empty buffer must not quit');
  assert.equal(r.state.inputBuffer, 'ac', 'ctrl-d must forward-delete the character at the cursor');
  assert.equal(r.state.cursor, 1, 'the cursor must stay in place after a forward delete');
});

const chatCliPath = join(testDir, '..', 'chat', 'cli.mjs');

async function loadChatCli() {
  return import(pathToFileURL(chatCliPath).href);
}

test('session_slash_command_never_invokes_source', async () => {
  // Drives runChat in-process with TTY-shaped fake streams (detectMode only reads isTTY).
  // Current chat/cli.mjs calls source(line) before Session.submit sees the slash command.
  const { EventEmitter } = await import('node:events');
  const { runChat } = await loadChatCli();
  const stdin = Object.assign(new EventEmitter(), { isTTY: true, setRawMode() {}, resume() {}, pause() {} });
  const stdout = {
    isTTY: true,
    columns: 80,
    rows: 24,
    write() {
      return true;
    },
  };
  const stderr = { write: () => true };
  const calls = [];
  const source = (line) => {
    calls.push(line);
    return chunksOf([]);
  };
  const done = runChat({ argv: [], stdin, stdout, stderr, env: {}, source });
  const press = (str, key) => stdin.emit('keypress', str, key);
  for (const c of '/help') press(c, undefined);
  press('\r', { name: 'return', ctrl: false, meta: false, sequence: '\r' });
  await new Promise((resolve) => setTimeout(resolve, 20));
  press('\x03', { name: 'c', ctrl: true, meta: false, sequence: '\x03' });
  press('\x03', { name: 'c', ctrl: true, meta: false, sequence: '\x03' });
  const code = await withTimeout(done, 'runChat to exit after ctrl-c twice');
  assert.equal(code, 0, 'runChat must exit 0 after ctrl-c twice');
  assert.deepEqual(calls, [], `a slash command must never invoke the source; source was called with ${JSON.stringify(calls)}`);
});

test('session_resize_updates_width_used_by_next_frame', async () => {
  const { Session } = await loadSession();
  const frames = [];
  const session = new Session({
    columns: 80,
    rows: 24,
    color: false,
    status: { ...BASE_STATUS },
    onFrame: (frame) => frames.push(frame),
  });
  session.resize(5, 3);
  session.setInput({ inputBuffer: 'ab', cursor: 2 });
  assert.ok(frames.length > 0, 'a frame must be emitted after resize');
  const last = stripAnsi(frames[frames.length - 1]);
  const widest = Math.max(...last.split('\n').map((l) => l.length));
  assert.ok(widest <= 5, `after session.resize(5, 3) the next frame must be at most 5 columns wide; widest line is ${widest}:\n${last}`);
});

// ---------------------------------------------------------------------------
// Stuck paste mode: a paste-start with no paste-end must not capture every later Enter.
// Time is injected through key.now (milliseconds); the idle window is PASTE_IDLE_MS in chat/input.mjs.
// ---------------------------------------------------------------------------

const at = (key, now) => ({ ...key, now });
const STUCK_IDLE_GAP_MS = 1000; // well past any sane idle window (300-500ms)

test('paste_stuck_enter_submits_after_idle_timeout', async () => {
  const { applyKey, createInputState } = await loadInput();
  let s = applyKey(createInputState(), at(pasteStart(), 0)).state;
  s = applyKey(s, at(ch('f'), 1)).state;
  s = applyKey(s, at(newline(), 2)).state;
  s = applyKey(s, at(ch('s'), 3)).state;
  const r = applyKey(s, at(enter(), 3 + STUCK_IDLE_GAP_MS));
  assert.equal(r.effect?.type, 'submit', 'an Enter after the paste has been idle past the timeout must submit even with no paste-end');
  assert.equal(r.effect.line, 'f\ns', 'the submitted line must be the buffer text received before the idle timeout');
  assert.equal(r.state.pasting, false, 'the idle timeout must clear paste mode');
});

test('paste_stuck_enter_inside_idle_window_stays_newline', async () => {
  const { applyKey, createInputState } = await loadInput();
  let s = applyKey(createInputState(), at(pasteStart(), 0)).state;
  s = applyKey(s, at(ch('a'), 10)).state;
  const r = applyKey(s, at(enter(), 20));
  assert.notEqual(r.effect?.type, 'submit', 'an Enter that arrives within the idle window of a paste must stay a literal newline');
  assert.equal(r.state.inputBuffer, 'a\n', 'the in-window Enter must insert a newline into the buffer');
});

test('paste_stuck_escape_clears_paste_mode', async () => {
  const { applyKey, createInputState } = await loadInput();
  let s = applyKey(createInputState(), at(pasteStart(), 0)).state;
  s = applyKey(s, at(ch('a'), 1)).state;
  s = applyKey(s, at(named('escape'), 2)).state;
  assert.equal(s.pasting, false, 'escape must clear paste mode');
  const r = applyKey(s, at(enter(), 3));
  assert.equal(r.effect?.type, 'submit', 'after escape clears paste mode, Enter must submit');
  assert.equal(r.effect.line, 'a', 'the submitted line must be the text typed before escape');
});

test('paste_stuck_ctrl_c_clears_paste_mode_and_only_hints', async () => {
  const { applyKey, createInputState } = await loadInput();
  let s = applyKey(createInputState(), at(pasteStart(), 0)).state;
  s = applyKey(s, at(ch('x'), 1)).state;
  const c = applyKey(s, at(ctrl('c'), 2));
  assert.equal(c.effect?.type, 'hint', 'a single ctrl-c must still only print the hint');
  assert.equal(c.state.pasting, false, 'ctrl-c must clear paste mode');
  const r = applyKey(c.state, at(enter(), 3));
  assert.equal(r.effect?.type, 'submit', 'after ctrl-c clears paste mode, Enter must submit');
  assert.equal(r.effect.line, 'x', 'the submitted line must be the text typed before ctrl-c');
});

test('paste_timed_paste_end_keeps_newlines_and_submits_on_later_enter', async () => {
  const { applyKey, createInputState } = await loadInput();
  let s = applyKey(createInputState(), at(pasteStart(), 0)).state;
  s = applyKey(s, at(ch('p'), 1)).state;
  s = applyKey(s, at(newline(), 2)).state;
  s = applyKey(s, at(ch('q'), 3)).state;
  const inside = applyKey(s, at(enter(), 4));
  assert.notEqual(inside.effect?.type, 'submit', 'an Enter inside a normal timed paste must not submit');
  assert.equal(inside.state.inputBuffer, 'p\nq\n', 'an Enter inside a normal timed paste must add a newline');
  s = applyKey(inside.state, at(pasteEnd(), 5)).state;
  const r = applyKey(s, at(enter(), 6));
  assert.equal(r.effect?.type, 'submit', 'a plain Enter after a proper paste-end must submit');
  assert.equal(r.effect.line, 'p\nq\n', 'the submitted line must keep the paste text and its newlines');
});

test('editing crosses and deletes whole Unicode graphemes', async (t) => {
  const { applyKey, createInputState } = await loadInput();
  for (const glyph of ['😀', 'e\u0301', '👩🏽‍💻', '🇨🇦']) {
    await t.test(glyph, () => {
      const after = typeAll(applyKey, createInputState(), 'x' + glyph);
      const before = applyKey(after, named('left')).state;
      assert.equal(before.cursor, 1);
      assert.equal(applyKey(before, named('right')).state.cursor, after.cursor);
      assert.equal(applyKey(before, ch('!')).state.inputBuffer, 'x!' + glyph);
      assert.equal(applyKey(after, named('backspace')).state.inputBuffer, 'x');
      for (const key of [named('delete'), ctrl('d')]) {
        assert.equal(applyKey(before, key).state.inputBuffer, 'x');
      }
    });
  }
});

test('inserting a base before a combining mark leaves the cursor after the joined glyph', async () => {
  const { applyKey, createInputState } = await loadInput();
  const mark = typeAll(applyKey, createInputState(), '\u0301z');
  const start = applyKey(mark, named('home')).state;
  const joined = applyKey(start, ch('e')).state;
  assert.equal(joined.cursor, 2);
  assert.equal(applyKey(joined, named('backspace')).state.inputBuffer, 'z');
});
