import test from 'node:test';
import assert from 'node:assert/strict';
import { enroll, prepare, approve, requestFromFragment } from '../chat/approval/operator.mjs';
import { canonicalRequest, challengeBytes } from '../chat/approval/request.mjs';

const origin = 'https://operator.test:8443';
const time = 1800000000;
const request = { version: 1, id: 'a'.repeat(32), issuedAt: time, expiresAt: time + 90,
  executor: 'claude', action: 'review', target: 'project', revision: 'b'.repeat(40),
  instruction: 'Review <script> exactly as shown.', source: 'terminal-1' };

async function fixture() {
  const key = await crypto.subtle.generateKey({ name: 'ECDSA', namedCurve: 'P-256' }, true, ['sign', 'verify']);
  const spki = await crypto.subtle.exportKey('spki', key.publicKey);
  const rawId = new Uint8Array([255, 254, 128]);
  const env = { origin, now: () => time, credentials: {
    create: async ({ publicKey }) => {
      assert.equal(publicKey.authenticatorSelection.userVerification, 'required');
      assert.deepEqual(publicKey.pubKeyCredParams, [{ type: 'public-key', alg: -7 }]);
      assert.equal(publicKey.rp.id, 'operator.test');
      assert.equal(publicKey.user.id.length, 32);
      return { type: 'public-key', rawId, response: { getPublicKeyAlgorithm: () => -7, getPublicKey: () => spki } };
    },
    get: async ({ publicKey }) => {
      assert.equal(publicKey.rpId, 'operator.test');
      assert.equal(publicKey.userVerification, 'required');
      assert.deepEqual(publicKey.allowCredentials, [{ type: 'public-key', id: rawId }]);
      assert.deepEqual(publicKey.challenge, await challengeBytes(request));
      return { type: 'public-key', rawId, response: { authenticatorData: rawId, signature: rawId, clientDataJSON: rawId } };
    },
  }};
  return { env, pin: await enroll('operator', env) };
}

test('enroll exports only the public pin; assertion commits to the immutable displayed request', async () => {
  const { pin, env } = await fixture();
  assert.deepEqual(Object.keys(pin).sort(), ['credentialId', 'origin', 'principal', 'publicKeySpki', 'rpId']);
  assert.equal(pin.credentialId, '__6A');
  const input = { ...request };
  const review = await prepare(pin, input, env);
  input.target = 'elsewhere';
  assert.equal(review.request.target, 'project');
  assert.ok(Object.isFrozen(review.request));
  const receipt = await approve(review, env);
  assert.deepEqual(receipt, { request, credentialId: '__6A', authenticatorData: '__6A', signature: '__6A', clientDataJSON: '__6A' });
});

test('untrusted origin, RP, algorithm and malformed pin are refused', async () => {
  const { pin, env } = await fixture();
  for (const change of [{ origin: 'https://other.test' }, { rpId: 'test' }, { publicKeySpki: 'AAAA' },
    { credentialId: 'YQ==' }, { extra: 'unknown' }, { principal: ' Operator' }]) await assert.rejects(prepare({ ...pin, ...change }, request, env));
  assert.equal((await prepare({ ...pin, principal: 'Release operator' }, request, env)).pin.principal, 'Release operator');
  await assert.rejects(prepare(pin, request, { ...env, origin: 'http://operator.test:8443' }));
  const wrongAlg = { create: async () => ({ type: 'public-key', rawId: new Uint8Array([1]),
    response: { getPublicKeyAlgorithm: () => -257 } }) };
  await assert.rejects(enroll('operator', { ...env, credentials: wrongAlg }));
});

test('requires a current request when reviewing and again before and after user verification', async () => {
  const { pin, env } = await fixture();
  const review = await prepare(pin, request, env);
  for (const seconds of [request.issuedAt - 1, request.expiresAt]) {
    const stale = { ...env, now: () => seconds, credentials: { get: () => assert.fail('authenticator invoked') } };
    await assert.rejects(prepare(pin, request, stale), /current|expired/i);
    await assert.rejects(approve(review, stale), /current|expired/i);
  }
  let checked = 0;
  await assert.rejects(approve(review, { ...env, now: () => checked++ ? request.expiresAt : time }), /current|expired/i);
});


test('a request link accepts only bounded canonical UTF-8 request bytes as untrusted preview input', () => {
  const encode = text => '#request=' + Buffer.from(text).toString('base64url');
  const fragment = encode(canonicalRequest(request));
  assert.deepEqual(requestFromFragment(fragment), request);
  assert.ok(Object.isFrozen(requestFromFragment(fragment)));
  assert.equal(requestFromFragment(''), null);
  for (const invalid of ['#pin=e30', fragment + '&pin=e30', fragment + '=', '#request=' + 'A'.repeat(12289),
    encode(JSON.stringify(request, null, 2)), encode(JSON.stringify({ ...request, pin: {} })), '#request=_w']) {
    assert.throws(() => requestFromFragment(invalid), /request link/);
  }
});
