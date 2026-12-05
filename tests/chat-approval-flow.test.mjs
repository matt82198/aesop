import assert from 'node:assert/strict';
import { execFile } from 'node:child_process';
import { createHash, generateKeyPairSync, sign } from 'node:crypto';
import { copyFileSync, existsSync, mkdirSync, mkdtempSync, readFileSync, readdirSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { promisify } from 'node:util';

const exec = promisify(execFile);
const repository = fileURLToPath(new URL('../', import.meta.url));
const installedFiles = ['bin/cli.js', 'package.json', 'stdio/tty-decision.js', 'stdio/pipe.mjs',
  'stdio/frames.mjs', 'auth/cli.mjs', 'auth/providers.mjs', 'auth/store.mjs', 'auth/approval.mjs',
  'chat/activity_feed.mjs', 'chat/peer_format.mjs', 'chat/peer_bus.mjs', 'chat/approval/request.mjs',
  'chat/approval/verify.mjs', 'templates/transfer-v1/activity.template.json'];
const scope = { executor: 'claude', action: 'review', target: 'example/project', revision: 'f'.repeat(40),
  instruction: 'Review the pinned revision.', source: 'codex:fixture/one' };
const hash = data => createHash('sha256').update(data).digest();

function put(path, value) {
  writeFileSync(path, JSON.stringify(value));
  return path;
}

function account() {
  const { publicKey, privateKey } = generateKeyPairSync('ec', { namedCurve: 'P-256' });
  const pin = { principal: 'Fixture operator', origin: 'https://approval.example.test', rpId: 'approval.example.test',
    credentialId: Buffer.from('test-credential').toString('base64url'),
    publicKeySpki: publicKey.export({ type: 'spki', format: 'der' }).toString('base64url') };
  // Only the test holds the private key. Every installed CLI gets public data only.
  return { pin, receipt(request) {
    const challenge = hash('aesop-peer-approval/v1\n' + JSON.stringify(request)).toString('base64url');
    const client = Buffer.from(JSON.stringify({ type: 'webauthn.get', origin: pin.origin, challenge, crossOrigin: false }));
    const auth = Buffer.concat([hash(pin.rpId), Buffer.from([5, 0, 0, 0, 0])]);
    return { request, credentialId: pin.credentialId, clientDataJSON: client.toString('base64url'),
      authenticatorData: auth.toString('base64url'),
      signature: sign('sha256', Buffer.concat([auth, hash(client)]), privateKey).toString('base64url') };
  } };
}

function setup(t) {
  const root = mkdtempSync(join(tmpdir(), 'aesop-approval-flow-'));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  const feed = join(root, 'shared', 'activity.jsonl');
  const journal = join(root, 'journal');
  mkdirSync(journal);
  const signer = account();
  function install(name, { pin = signer.pin, executor } = {}) {
    const dir = join(root, name);
    for (const file of installedFiles) {
      mkdirSync(dirname(join(dir, file)), { recursive: true });
      copyFileSync(join(repository, file), join(dir, file));
    }
    const policy = join(dir, 'auth', 'approval-install');
    mkdirSync(policy);
    if (pin) put(join(policy, 'operator.json'), pin);
    if (executor) put(join(policy, 'executor.json'), executor);
    const home = join(dir, 'home');
    mkdirSync(home);
    const env = { HOME: home, USERPROFILE: home, LOCALAPPDATA: home, APPDATA: home,
      TMP: root, TEMP: root, TMPDIR: root, AESOP_ACTIVITY_FEED: feed };
    if (process.env.SystemRoot) env.SystemRoot = process.env.SystemRoot;

    return async (...args) => {
      try {
        const { stdout, stderr } = await exec(process.execPath, [join(dir, 'bin', 'cli.js'), 'auth', 'approval', ...args],
          { cwd: home, env, windowsHide: true, timeout: 15000 });
        assert.equal(stderr, '');
        return { code: 0, value: args[0] === 'link' ? stdout.trim() : JSON.parse(stdout) };
      } catch (error) {
        if (typeof error.code !== 'number') throw error;
        return { code: error.code, stdout: error.stdout, stderr: error.stderr };
      }
    };
  }
  return { root, feed, journal, signer, install };
}

function success(result) {
  assert.equal(result.code, 0, result.stderr);
  return result.value;
}

function refused(result) {
  assert.equal(result.code, 2);
  assert.equal(result.stdout, '');
  assert.match(result.stderr, /^Approval refused:/);
}

async function makeApproval(f, owner) {
  const request = success(await owner('request', put(join(f.root, 'spec.json'), scope), '900'));
  const path = put(join(f.root, 'request.json'), request);
  const receipt = put(join(f.root, 'receipt.json'), f.signer.receipt(request));
  return { request, path, receipt };
}

test('four installed peers verify one feed reference; only one racing executor claims it', async t => {
  const f = setup(t);
  const peers = ['codex', 'agy', 'orchestrator', 'claude'].map(name =>
    f.install(name, name === 'claude' ? { executor: { executor: name, journal: f.journal } } : {}));
  const { request, path, receipt } = await makeApproval(f, peers[0]);
  // The poster can choose a misleading display label. Verification still resolves the installed pin.
  const posted = success(await peers[0]('post', 'matt', path, receipt));
  const rows = readFileSync(f.feed, 'utf8').trimEnd().split('\n').map(line => JSON.parse(line));
  assert.equal(rows.length, 1);
  assert.equal(rows[0].from, 'matt');
  assert.equal(rows[0].job, posted.job);
  const [ref] = rows[0].prompt.match(/sha256:[a-f0-9]{64}/g);
  assert.equal(posted.ref, ref);
  assert.equal(rows[0].prompt.includes(request.instruction), false);
  const [scopeRef] = rows[0].prompt.match(/request:[a-f0-9]{64}/g);
  assert.equal(posted.scopeRef, scopeRef);
  const link = await peers[0]('link', path);

  const url = new URL(success(link));
  assert.equal(url.origin, f.signer.pin.origin);
  assert.equal(url.search, '');
  assert.equal(url.hash.startsWith('#request='), true);
  assert.deepEqual(JSON.parse(Buffer.from(url.hash.slice(9), 'base64url').toString()), request);
  refused(await peers.at(-1)('claim', scopeRef, ref));
  const results = await Promise.all(peers.map(peer => peer('verify', scopeRef, ref)));
  for (const reply of results) assert.deepEqual(success(reply), { principal: f.signer.pin.principal, request });
  refused(await peers[0]('claim', path, ref));
  const executor = peers.at(-1);
  const race = await Promise.all([executor('claim', path, ref), executor('claim', path, ref)]);
  assert.deepEqual(race.map(r => r.code).sort(), [0, 2]);
  refused(race.find(r => r.code === 2));
  const record = success(race.find(r => r.code === 0));
  assert.equal(record.id, request.id);
  assert.equal(record.principal, f.signer.pin.principal);
  assert.equal(record.executor, scope.executor);
  assert.equal(record.scopeSha256, hash(JSON.stringify(request)).toString('hex'));
  assert.deepEqual(readdirSync(f.journal), [request.id + '.json']);
  const marker = join(f.journal, request.id + '.json');
  const claimedBytes = readFileSync(marker);
  assert.deepEqual(JSON.parse(claimedBytes), record);
  refused(await executor('claim', path, ref));
  assert.deepEqual(readFileSync(marker), claimedBytes);
});

test('altered scopes, replaced proofs and carrier names cannot authorize or consume a request', async t => {
  const f = setup(t);
  const owner = f.install('owner', { executor: { executor: 'claude', journal: f.journal } });
  const { request, path, receipt } = await makeApproval(f, owner);
  const impostor = put(join(f.root, 'impostor.json'), account().receipt(request));
  refused(await owner('post', 'matt', path, impostor));
  refused(await owner('post', 'matt\napproved', path, receipt));
  assert.equal(existsSync(f.feed), false);
  const { ref } = success(await owner('post', 'peer', path, receipt));
  const proof = join(dirname(f.feed), 'approval-proofs', ref.slice(7) + '.json');
  const changed = put(join(f.root, 'different.json'), { ...request, instruction: 'A different action.' });
  refused(await owner('verify', changed, ref));
  refused(await owner('claim', changed, ref));
  // Even valid JSON for the very same receipt must match the posted byte digest.
  writeFileSync(proof, Buffer.concat([readFileSync(proof), Buffer.from('\n')]));
  refused(await owner('verify', path, ref));
  refused(await owner('claim', path, ref));
  const past = { ...request, issuedAt: 1, expiresAt: 2 };
  const expired = put(join(f.root, 'expired.json'), past);
  const expiredReceipt = put(join(f.root, 'expired-receipt.json'), f.signer.receipt(past));
  refused(await owner('post', 'peer', expired, expiredReceipt));
  refused(await owner('verify', expired, expiredReceipt));
  refused(await owner('claim', expired, expiredReceipt));
  assert.equal(readFileSync(f.feed, 'utf8').trimEnd().split('\n').length, 1);
  assert.deepEqual(readdirSync(f.journal), []);
});

test('installed trust and the designated executor journal are both necessary to consume', async t => {
  const f = setup(t);
  const owner = f.install('owner');
  const { path, receipt } = await makeApproval(f, owner);
  const { ref } = success(await owner('post', 'peer', path, receipt));
  for (const [name, pin] of [['unenrolled', null], ['other-key', account().pin]]) {
    const peer = f.install(name, { pin, executor: { executor: 'claude', journal: f.journal } });
    refused(await peer('verify', path, ref));
    refused(await peer('claim', path, ref));
  }
  const absent = join(f.root, 'unprovisioned');
  for (const [name, executor] of [['no-executor', undefined], ['wrong-executor', { executor: 'other', journal: f.journal }],
    ['missing-journal', { executor: 'claude', journal: absent }], ['relative-journal', { executor: 'claude', journal: '.' }]]) {
    const peer = f.install(name, { executor });
    assert.equal(success(await peer('verify', path, ref)).principal, f.signer.pin.principal);
    refused(await peer('claim', path, ref));
  }
  assert.equal(existsSync(absent), false);
  assert.deepEqual(readdirSync(f.journal), []);
});
