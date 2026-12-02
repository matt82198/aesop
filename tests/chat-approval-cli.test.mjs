import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import test from 'node:test';

const cli = fileURLToPath(new URL('../bin/cli.js', import.meta.url));
const spec = {executor: 'claude', action: 'deploy', target: 'aesop-93',
  revision: 'a'.repeat(40), instruction: 'Install the reviewed change.', source: 'codex:example/message-1'};

test('real CLI creates a scoped unsigned request; a peer label cannot approve it', (t) => {
  const dir = mkdtempSync(join(tmpdir(), 'aesop-approval-cli-'));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const file = join(dir, 'spec.json');
  writeFileSync(file, JSON.stringify(spec));
  const run = (...args) => spawnSync(process.execPath, [cli, 'auth', 'approval', ...args],
    {cwd: dir, env: {...process.env, HOME: dir, USERPROFILE: dir}, encoding: 'utf8', windowsHide: true});
  const first = run('request', file, '600');
  assert.equal(first.status, 0, first.stderr);
  const request = JSON.parse(first.stdout);
  assert.equal(request.instruction, spec.instruction);
  assert.equal(request.expiresAt - request.issuedAt, 600);
  assert.match(request.id, /^[0-9a-f]{32}$/);
  const next = run('request', file, '600');
  assert.equal(next.status, 0, next.stderr);
  assert.notEqual(JSON.parse(next.stdout).id, request.id);
  writeFileSync(file, first.stdout);
  const assertion = join(dir, 'peer.json');
  writeFileSync(assertion, JSON.stringify({from: 'matt', request}));
  assert.notEqual(run('verify', file, assertion).status, 0);
  assert.notEqual(run('post', 'codex', file, assertion).status, 0);
  assert.notEqual(run('claim', file, assertion).status, 0);
  assert.notEqual(run('request', file, '86401').status, 0);
});
