// Verify a signed assertion against locally pinned trust and an independently supplied request.
import { createHash, createPublicKey, verify } from 'node:crypto';
import { canonicalRequest, CHALLENGE_PREFIX, exactRecord } from './request.mjs';

const receiptFields = ['request', 'credentialId', 'clientDataJSON', 'authenticatorData', 'signature'];
const trustFields = ['principal', 'origin', 'rpId', 'credentialId', 'publicKeySpki'];
const hash = data => createHash('sha256').update(data).digest();

function decode(value, maxBytes) {
  if (typeof value !== 'string' || !value.length || value.length > Math.ceil(maxBytes * 4 / 3) ||
      !/^[A-Za-z0-9_-]+$/.test(value)) throw new Error('Invalid base64url field');
  const bytes = Buffer.from(value, 'base64url');
  if (bytes.toString('base64url') !== value || bytes.length > maxBytes) throw new Error('Noncanonical base64url');
  return bytes;
}

function checkTrust(trust) {
  if (typeof trust.principal !== 'string' || !trust.principal.length || trust.principal.length > 128 ||
      trust.principal.trim() !== trust.principal || /[^\x20-\x7e]/.test(trust.principal)) {
    throw new Error('Invalid pinned principal');
  }
  if (typeof trust.origin !== 'string' || trust.origin.length > 512 ||
      typeof trust.rpId !== 'string' || trust.rpId.length > 253) throw new Error('Invalid trust origin');
  const url = new URL(trust.origin);
  if (url.protocol !== 'https:' || url.origin !== trust.origin || url.hostname !== trust.rpId) {
    throw new Error('Expected a canonical HTTPS origin at the pinned RP hostname');
  }
}

function clientData(raw) {
  const text = new TextDecoder('utf-8', { fatal: true, ignoreBOM: true }).decode(raw);
  const client = JSON.parse(text);
  if (!client || typeof client !== 'object' || Array.isArray(client)) throw new Error('Invalid client data');
  // JSON.parse alone would silently pick the last duplicate. Tokenize the already
  // validated JSON to compare decoded top-level names, allowing future browser fields.
  const tokens = text.match(/"(?:\\.|[^"\\])*"|[{}[\]:]/gu);
  const names = new Set();
  let depth = 0;
  for (let i = 0; i < tokens.length; i++) {
    const token = tokens[i];
    if (token === '{' || token === '[') depth++;
    else if (token === '}' || token === ']') depth--;
    else if (depth === 1 && token.startsWith('"') && tokens[i + 1] === ':') {
      const name = JSON.parse(token);
      if (names.has(name)) throw new Error('Duplicate client-data field');
      names.add(name);
    }
  }
  return client;
}

export function verifyReceipt(receipt, expectedRequest, trust, nowSeconds) {
  const assertion = exactRecord(receipt, receiptFields);
  const pin = exactRecord(trust, trustFields);
  checkTrust(pin);
  const expected = canonicalRequest(expectedRequest);
  if (canonicalRequest(assertion.request) !== expected) throw new Error('Approval scope mismatch');
  // Use the same snapshot for both scope comparison and lifetime checks.
  const { issuedAt, expiresAt } = JSON.parse(expected);
  if (!Number.isSafeInteger(nowSeconds) || nowSeconds < issuedAt || nowSeconds >= expiresAt) {
    throw new Error('Approval outside validity period');
  }
  if (assertion.credentialId !== pin.credentialId) throw new Error('Unknown credential');
  decode(pin.credentialId, 1023);
  const raw = decode(assertion.clientDataJSON, 4096);
  const client = clientData(raw);
  const challenge = hash(CHALLENGE_PREFIX + expected).toString('base64url');
  if (client.type !== 'webauthn.get' || client.origin !== pin.origin || client.challenge !== challenge ||
      (Object.hasOwn(client, 'crossOrigin') && client.crossOrigin !== false) || Object.hasOwn(client, 'topOrigin')) {
    throw new Error('Client data does not match pinned approval');
  }
  const data = decode(assertion.authenticatorData, 37);
  if (data.length !== 37 || !data.subarray(0, 32).equals(hash(pin.rpId))) throw new Error('Invalid authenticator data');
  // This extension-free assertion profile permits only UP, UV, BE and BS. BS implies BE.
  const flags = data[32];
  if ((flags & 0x05) !== 0x05 || (flags & ~0x1d) !== 0 || ((flags & 0x10) && !(flags & 0x08))) {
    throw new Error('Invalid authenticator flags');
  }
  const der = decode(pin.publicKeySpki, 128);
  const publicKey = createPublicKey({ key: der, format: 'der', type: 'spki' });
  if (publicKey.asymmetricKeyType !== 'ec' || publicKey.asymmetricKeyDetails?.namedCurve !== 'prime256v1' ||
      !publicKey.export({ type: 'spki', format: 'der' }).equals(der)) throw new Error('Invalid pinned P-256 SPKI');
  const signature = decode(assertion.signature, 72);
  if (!verify('sha256', Buffer.concat([data, hash(raw)]), { key: publicKey, dsaEncoding: 'der' }, signature)) {
    throw new Error('Invalid approval signature');
  }
  return pin.principal;
}
