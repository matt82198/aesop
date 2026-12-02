// Browser and Node share these bytes for the scope displayed to the operator.
export const CHALLENGE_PREFIX = 'aesop-peer-approval/v1\n';
const fields = ['version', 'id', 'issuedAt', 'expiresAt', 'executor', 'action', 'target',
  'revision', 'instruction', 'source'];
const slug = /^[a-z][a-z0-9]*(?:-[a-z0-9]+)*$/;

// Work with plain JSON data. Snapshot own data properties before validating or serializing.
export function exactRecord(input, keys) {
  if (input === null || typeof input !== 'object' ||
      ![null, Object.prototype].includes(Object.getPrototypeOf(input)) ||
      Reflect.ownKeys(input).length !== keys.length) throw new Error('Invalid record shape');
  const result = Object.create(null);
  for (const key of keys) {
    const descriptor = Object.getOwnPropertyDescriptor(input, key);
    if (!descriptor?.enumerable || !Object.hasOwn(descriptor, 'value')) throw new Error('Invalid field: ' + key);
    result[key] = descriptor.value;
  }
  return result;
}

function printable(text, limit) {
  return typeof text === 'string' && text.length > 0 && text.length <= limit &&
    text.trim() === text && !/[^\x20-\x7e]/u.test(text);
}

function timestamp(value) {
  return Number.isSafeInteger(value) && value >= 0 && !Object.is(value, -0);
}

export function canonicalRequest(request) {
  const scope = exactRecord(request, fields);
  if (scope.version !== 1) throw new Error('Unsupported approval version');
  if (!printable(scope.id, 32) || !/^[0-9a-f]{32}$/.test(scope.id)) throw new Error('Invalid approval id');
  if (!timestamp(scope.issuedAt) || !timestamp(scope.expiresAt) || scope.expiresAt <= scope.issuedAt ||
      scope.expiresAt - scope.issuedAt > 86400) throw new Error('Invalid approval lifetime');
  for (const key of ['executor', 'action']) {
    if (!printable(scope[key], 64) || !slug.test(scope[key])) throw new Error('Invalid ' + key);
  }
  if (!printable(scope.revision, 64) || !/^(?:[0-9a-f]{40}|[0-9a-f]{64})$/.test(scope.revision)) {
    throw new Error('Invalid immutable revision');
  }
  if (!printable(scope.target, 512) || !printable(scope.instruction, 2048) || !printable(scope.source, 256)) {
    throw new Error('Invalid approval text');
  }
  return JSON.stringify(scope);
}

export async function challengeBytes(request, subtle = globalThis.crypto?.subtle) {
  const data = new TextEncoder().encode(CHALLENGE_PREFIX + canonicalRequest(request));
  return new Uint8Array(await subtle.digest('SHA-256', data));
}
