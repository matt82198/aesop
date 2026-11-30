import assert from 'node:assert/strict';
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { orchestratorSource } from '../chat/backends/orchestrator_source.mjs';

const REPO_ROOT = join(dirname(fileURLToPath(import.meta.url)), '..');

function withTmp(fn) {
  const dir = mkdtempSync(join(tmpdir(), 'aesop-orch-src-'));
  return Promise.resolve()
    .then(() => fn(dir))
    .finally(() => {
      try { rmSync(dir, { recursive: true, force: true }); } catch { /* windows */ }
    });
}

test('F1-R1, R3, R4, R6, R7: orchestratorSource appends ui-inbox line, isolates turn_id, and streams chunks in order', async () => {
  await withTmp(async (dir) => {
    const stateRoot = join(dir, 'state');
    const inboxPath = join(stateRoot, 'ui-inbox.md');
    mkdirSync(join(stateRoot, 'chat'), { recursive: true });
    let capturedTurnId = null;

    const src = orchestratorSource({
      stateRoot,
      inboxPath,
      timeoutMs: 2000,
      pollIntervalMs: 25,
      sessionId: 'unit1',
      onSubmitted: ({ turnId }) => {
        capturedTurnId = turnId;
        // Write interleaved foreign turn + two chunks + final for capturedTurnId
        const chatFile = join(stateRoot, 'chat', `${turnId}.jsonl`);
        const otherFile = join(stateRoot, 'chat', 'turn-other.jsonl');
        writeFileSync(otherFile, `${JSON.stringify({ turn_id: 'turn-other', chunk: 'WRONG_TURN', final: true })}\n`, 'utf8');
        writeFileSync(chatFile, `${JSON.stringify({ turn_id: 'turn-other', chunk: 'FOREIGN_LINE', final: false })}\n`, 'utf8');
        setTimeout(() => {
          writeFileSync(
            chatFile,
            [
              JSON.stringify({ turn_id: 'turn-other', chunk: 'FOREIGN_LINE', final: false }),
              JSON.stringify({ turn_id: turnId, chunk: 'hello ', final: false }),
              JSON.stringify({ turn_id: turnId, chunk: 'orchestrator', final: true }),
            ].join('\n') + '\n',
            'utf8',
          );
        }, 40);
      },
    });

    const chunks = [];
    for await (const c of src('check status please')) chunks.push(c);
    assert.deepEqual(chunks, ['hello ', 'orchestrator']);
    assert.ok(capturedTurnId, 'turn_id must be generated');

    const inbox = readFileSync(inboxPath, 'utf8');
    assert.match(inbox, new RegExp(`^- \\[[^\\]]+\\] chat\\(${capturedTurnId}\\): check status please$`, 'm'));
  });
});

test('F1-R5, R10: orchestratorSource times out cleanly with "no orchestrator listening" when unseated', async () => {
  await withTmp(async (dir) => {
    const stateRoot = join(dir, 'state');
    const inboxPath = join(stateRoot, 'ui-inbox.md');
    const notices = [];
    const src = orchestratorSource({
      stateRoot,
      inboxPath,
      timeoutMs: 180,
      pollIntervalMs: 30,
      notify: (msg) => notices.push(msg),
    });
    const chunks = [];
    for await (const c of src('anyone home?')) chunks.push(c);
    assert.deepEqual(chunks, []);
    assert.deepEqual(notices, ['no orchestrator listening']);
    assert.ok(existsSync(inboxPath), 'inbox file must still record the submitted turn');
  });
});

test('F1-R10, R11: zero package.json in chat/ and no shell while-true or claude -p in chat/backends/', () => {
  assert.equal(existsSync(join(REPO_ROOT, 'chat', 'package.json')), false);
  const src = readFileSync(join(REPO_ROOT, 'chat', 'backends', 'orchestrator_source.mjs'), 'utf8');
  assert.doesNotMatch(src, /while\s*\(\s*true\s*\)\s*\{[^}]*execSync/i);
  assert.equal(src.includes('claude' + ' -p'), false);
});
