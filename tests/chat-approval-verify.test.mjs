import assert from 'node:assert/strict';
import { createHash, generateKeyPairSync, sign, webcrypto } from 'node:crypto';
import test from 'node:test';
import { canonicalRequest, challengeBytes } from '../chat/approval/request.mjs';
import { verifyReceipt } from '../chat/approval/verify.mjs';

const request = {
  version: 1, id: '0123456789abcdef0123456789abcdef', issuedAt: 100, expiresAt: 200,
  executor: 'claude', action: 'review', target: 'example/project', revision: 'a'.repeat(40),
  instruction: 'Review the selected revision.', source: 'codex',
};
const canonical = JSON.stringify(request);
const hash = data => createHash('sha256').update(data).digest();
const expectedChallenge = hash('aesop-peer-approval/v1\n' + canonical).toString('base64url');
const pair = generateKeyPairSync('ec', { namedCurve: 'P-256' });
const trust = {
  principal: 'Matt', origin: 'https://approval.example.test', rpId: 'approval.example.test',
  credentialId: Buffer.from('test credential').toString('base64url'),
  publicKeySpki: pair.publicKey.export({ type: 'spki', format: 'der' }).toString('base64url'),
};

// Synthetic authenticator only. Every malformed assertion below has its own valid test-key signature.
function fixture({ client = {}, clientRaw, auth, flags = 5, key = pair.privateKey } = {}) {
  const bytes = Buffer.from(clientRaw ?? JSON.stringify({
    type: 'webauthn.get', origin: trust.origin, challenge: expectedChallenge, crossOrigin: false, ...client,
  }));
  const data = auth ?? Buffer.concat([hash(trust.rpId), Buffer.from([flags, 0, 0, 0, 1])]);
  return {
    request, credentialId: trust.credentialId,
    clientDataJSON: bytes.toString('base64url'), authenticatorData: data.toString('base64url'),
    signature: sign('sha256', Buffer.concat([data, hash(bytes)]), key).toString('base64url'),
  };
}

test('canonical scope and domain-separated browser challenge are stable across key order', async () => {
  const reversed = Object.fromEntries(Object.entries(request).reverse());
  assert.equal(canonicalRequest(reversed), canonical);
  assert.equal(Buffer.from(await challengeBytes(reversed, webcrypto.subtle)).toString('base64url'), expectedChallenge);
});

test('refuse ambiguous, malformed or unbounded scope without invoking a getter', () => {
  const missing = { ...request };
  delete missing.source;
  let called = false;
  const getter = { ...request, get target() { called = true; return 'other'; } };
  for (const bad of [missing, getter, null, { ...request, extra: true }, { ...request, version: 2 },
    { ...request, id: request.id.toUpperCase() }, { ...request, revision: 'a'.repeat(41) },
    { ...request, issuedAt: 100.5 }, { ...request, expiresAt: 100 }, { ...request, expiresAt: 86501 },
    { ...request, executor: '--claude' }, { ...request, action: 'review/all' },
    { ...request, instruction: ' x' }, { ...request, instruction: 'x'.repeat(2049) },
    { ...request, instruction: 'do\nsomething' }, { ...request, instruction: 'do\u202esomething' },
    { ...request, source: 'evil\u200bsource' }, { ...request, target: 'foo\u00a0bar' },
    { ...request, target: 'x'.repeat(513) }, { ...request, source: 'x'.repeat(257) }]) {
    assert.throws(() => canonicalRequest(bad));
  }
  assert.equal(called, false);
});

test('return the independently pinned principal for a fresh ES256 UP+UV assertion', () => {
  assert.equal(verifyReceipt(fixture(), request, trust, 100), 'Matt');
  assert.equal(verifyReceipt(fixture({ flags: 29, client: { browserHint: { message: 'future: {field}' } } }),
    request, trust, 199), 'Matt');
});

test('reject scope substitution, time mismatch, or receipt-supplied trust', () => {
  const receipt = fixture();
  for (const expected of [{ ...request, executor: 'other' }, { ...request, action: 'ship' },
    { ...request, target: 'another' }, { ...request, revision: 'b'.repeat(64) },
    { ...request, id: 'c'.repeat(32) }, { ...request, source: 'other' },
    { ...request, issuedAt: 101 }, { ...request, expiresAt: 199 }, { ...request, instruction: 'Change scope.' }]) {
    assert.throws(() => verifyReceipt(receipt, expected, trust, 150));
    assert.throws(() => verifyReceipt({ ...receipt, request: expected }, expected, trust, 150));
  }
  for (const now of [99, 200, NaN, Infinity, 150.1]) assert.throws(() => verifyReceipt(receipt, request, trust, now));
  assert.throws(() => verifyReceipt({ ...receipt, trust }, request, trust, 150));
  assert.throws(() => verifyReceipt(receipt, request, undefined, 150));
});

test('reject wrong origin, challenge, operation, and cross-origin client data', () => {
  for (const client of [{ origin: 'https://other.example.test' }, { origin: trust.origin + '/' },
    { challenge: expectedChallenge + '=' }, { type: 'webauthn.create' }, { crossOrigin: true },
    { crossOrigin: 'false' }, { topOrigin: trust.origin }]) {
    assert.throws(() => verifyReceipt(fixture({ client }), request, trust, 150));
  }
  const base = JSON.stringify({ type: 'webauthn.get', origin: trust.origin, challenge: expectedChallenge });
  const duplicate = '{"or\\u0069gin":"https://other.example.test",' + base.slice(1);
  assert.throws(() => verifyReceipt(fixture({ clientRaw: duplicate }), request, trust, 150));
  const malformed = Buffer.concat([Buffer.from('{"x":"'), Buffer.from([0xff]), Buffer.from('",' + base.slice(1))]);
  assert.throws(() => verifyReceipt(fixture({ clientRaw: malformed }), request, trust, 150));
});

test('require exact RP hash, UP+UV, valid backup flags and extension-free assertion data', () => {
  const auth = Buffer.from(fixture().authenticatorData, 'base64url');
  for (const flags of [0, 1, 4, 7, 21, 37, 69, 133]) {
    assert.throws(() => verifyReceipt(fixture({ flags }), request, trust, 150));
  }
  for (const bad of [Buffer.concat([hash('evil.example.test'), auth.subarray(32)]), auth.subarray(0, 36),
    Buffer.concat([auth, Buffer.from([0])])]) {
    assert.throws(() => verifyReceipt(fixture({ auth: bad }), request, trust, 150));
  }
});

test('require exact credential, strict base64url, canonical HTTPS origin and P-256 verification key', () => {
  const receipt = fixture();
  for (const field of ['credentialId', 'clientDataJSON', 'authenticatorData', 'signature']) {
    assert.throws(() => verifyReceipt({ ...receipt, [field]: receipt[field] + '=' }, request, trust, 150));
  }
  for (const changed of [{ ...trust, origin: 'http://approval.example.test' },
    { ...trust, origin: trust.origin + '/path' }, { ...trust, rpId: 'example.test' },
    { ...trust, principal: '' }, { ...trust, credentialId: 'AA' }]) {
    assert.throws(() => verifyReceipt(receipt, request, changed, 150));
  }
  for (const namedCurve of ['P-256', 'P-384']) {
    const other = generateKeyPairSync('ec', { namedCurve });
    const spki = other.publicKey.export({ type: 'spki', format: 'der' }).toString('base64url');
    assert.throws(() => verifyReceipt(receipt, request, { ...trust, publicKeySpki: spki }, 150));
    if (namedCurve === 'P-384') assert.throws(() => verifyReceipt(fixture({ key: other.privateKey }),
      request, { ...trust, publicKeySpki: spki }, 150));
  }
  assert.throws(() => verifyReceipt({ ...receipt, signature: 'AA' }, request, trust, 150));
});
