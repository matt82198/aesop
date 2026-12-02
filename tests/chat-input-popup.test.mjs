import { test } from 'node:test';
import { strict as assert } from 'node:assert';
import { SLASH_COMMANDS, applyKey, createInputState, parseSlash } from '../chat/input.mjs';

const k = (name, extra = {}) => ({ name, ctrl: false, meta: false, sequence: '', ...extra });

test('extended_slash_commands_and_r14_tab_completion_preserved', () => {
  for (const cmd of ['feed', 'workers', 'roster', 'pool', 'bus', 'filter', 'ptr', 'open', 'raw', 'ptrs', 'dispatch', 'approve', 'deny']) {
    assert.ok(SLASH_COMMANDS.includes(cmd) && parseSlash(`/${cmd} arg`)?.command === cmd);
  }
  const tab = k('tab', { sequence: '\t' });
  assert.equal(applyKey({ ...createInputState(), inputBuffer: '/he', cursor: 3 }, tab).state.inputBuffer, '/help');
  assert.equal(applyKey({ ...createInputState(), inputBuffer: '/q', cursor: 2 }, tab).state.inputBuffer, '/quit');
});

test('at_mention_tab_completion_at_cursor_with_worker_ids', () => {
  const tab = k('tab', { sequence: '\t', workerIds: ['qwen-coder', 'codex-app', 'codex-cli', 'agy-1'] });
  const endHit = applyKey({ ...createInputState(), inputBuffer: '@qw', cursor: 3 }, tab);
  assert.equal(endHit.state.inputBuffer, '@qwen-coder');
  assert.equal(endHit.state.cursor, 11);
  const midHit = applyKey({ ...createInputState(), inputBuffer: 'ask @ag now', cursor: 7 }, tab);
  assert.equal(midHit.state.inputBuffer, 'ask @agy-1 now');
  assert.equal(midHit.state.cursor, 10);
  const ambig = applyKey({ ...createInputState(), inputBuffer: '@cod', cursor: 4 }, tab);
  assert.ok(ambig.state.inputBuffer === '@codex-' && ambig.state.popup?.items?.length === 2);
});

test('pure_ui_key_chords_and_r3_clockless_invariant', () => {
  const realNow = Date.now;
  Date.now = () => { throw new Error('R3 clock read forbidden'); };
  try {
    const s = createInputState();
    assert.deepEqual(applyKey(s, k('tab', { shift: true, sequence: '\x1b[Z' })).effect, { type: 'ui', action: 'cycle-drawer' });
    assert.deepEqual(applyKey(s, k('tab', { sequence: '\x1b[Z' })).effect, { type: 'ui', action: 'cycle-drawer' });
    assert.deepEqual(applyKey(s, k('w', { meta: true })).effect, { type: 'ui', action: 'cycle-drawer' });
    assert.deepEqual(applyKey(s, k('o', { ctrl: true })).effect, { type: 'ui', action: 'toggle-pointer' });
    assert.deepEqual(applyKey(s, k('[', { meta: true, sequence: '\x1b[' })).effect, { type: 'ui', action: 'focus-pointer', delta: -1 });
    assert.deepEqual(applyKey(s, k(']', { meta: true, sequence: '\x1b]' })).effect, { type: 'ui', action: 'focus-pointer', delta: 1 });
    assert.deepEqual(applyKey(s, k('y', { meta: true })).effect, { type: 'ui', action: 'cite-pointer' });
    ['all', 'chat', 'bus', 'workers', 'ptrs'].forEach((value, idx) => {
      assert.deepEqual(applyKey(s, k(String(idx + 1), { meta: true })).effect, { type: 'ui', action: 'filter', value });
    });
    assert.deepEqual(applyKey(s, k('pageup')).effect, { type: 'ui', action: 'scroll', delta: 5 });
    assert.deepEqual(applyKey(s, k('pagedown')).effect, { type: 'ui', action: 'scroll', delta: -5 });
  } finally {
    Date.now = realNow;
  }
});
