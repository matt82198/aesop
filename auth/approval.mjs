// Scoped operator approvals. The editable peer feed transports references only.
import { createHash, randomBytes } from 'node:crypto';
import { constants, closeSync, fstatSync, linkSync, mkdirSync, openSync, readSync,
  unlinkSync, writeFileSync } from 'node:fs';
import { dirname, isAbsolute, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { feedPath } from '../chat/activity_feed.mjs';
import { postPeerMessage } from '../chat/peer_bus.mjs';
import { canonicalRequest } from '../chat/approval/request.mjs';
import { verifyReceipt } from '../chat/approval/verify.mjs';

const installedPolicy = fileURLToPath(new URL('./approval-install/', import.meta.url));
const usage = 'aesop auth approval request SPEC [TTL_SECONDS] | link REQUEST | verify REQUEST RECEIPT_OR_REF | post PEER REQUEST RECEIPT_OR_REF | claim REQUEST RECEIPT_OR_REF';
const limit = 64 * 1024;
const digest = (bytes) => createHash('sha256').update(bytes).digest('hex');

function readBytes(file) {
  const fd = openSync(file, constants.O_RDONLY | (constants.O_NONBLOCK || 0));
  try {
    const stat = fstatSync(fd);
    if (!stat.isFile() || !stat.size || stat.size > limit) throw Error('expected a bounded JSON file');
    const bytes = Buffer.alloc(stat.size);
    let offset = 0;
    while (offset < bytes.length) {
      const n = readSync(fd, bytes, offset, bytes.length - offset, null);
      if (!n) throw Error('incomplete JSON file');
      offset += n;
    }
    return bytes;
  } finally {
    closeSync(fd);
  }
}

function json(bytes) {
  return JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(bytes));
}

function makeRequest(spec, ttl, now) {
  const fields = ['executor', 'action', 'target', 'revision', 'instruction', 'source'];
  if (!spec || typeof spec !== 'object' || Object.keys(spec).length !== fields.length ||
      !fields.every(k => Object.hasOwn(spec, k))) throw Error('invalid scope fields');
  if (!/^[1-9][0-9]{0,4}$/.test(ttl) || Number(ttl) > 86400) throw Error('invalid lifetime');
  return JSON.parse(canonicalRequest({version: 1, id: randomBytes(16).toString('hex'),
    issuedAt: now, expiresAt: now + Number(ttl), ...spec}));
}

function proofFile(dir, ref) {
  if (!/^sha256:[0-9a-f]{64}$/.test(ref)) throw Error('invalid proof reference');
  return join(dir, ref.slice(7) + '.json');
}

function readReceipt(dir, source) {
  if (!source.startsWith('sha256:')) return json(readBytes(source));
  const bytes = readBytes(proofFile(dir, source));
  if ('sha256:' + digest(bytes) !== source) throw Error('proof content does not match reference');
  return json(bytes);
}

// Never expose a partial proof to a concurrent publisher or verifier. Identical bytes
// are safe to announce again if the original process stopped before posting to the feed.
function saveArtifact(dir, record) {
  const bytes = Buffer.from(JSON.stringify(record));
  const ref = 'sha256:' + digest(bytes);
  const dest = proofFile(dir, ref);
  mkdirSync(dir, { recursive: true, mode: 0o700 });
  const temp = join(dir, '.incoming-' + randomBytes(16).toString('hex'));
  writeFileSync(temp, bytes, { flag: 'wx', mode: 0o600 });
  try {
    try { linkSync(temp, dest); }
    catch (err) {
      if (err.code !== 'EEXIST' || !readBytes(dest).equals(bytes)) throw err;
    }
  } finally {
    unlinkSync(temp);
  }
  return ref;
}

function claim(request, principal, policyDir, now) {
  const policy = json(readBytes(join(policyDir, 'executor.json')));
  if (policy.executor !== request.executor || typeof policy.journal !== 'string' ||
      !isAbsolute(policy.journal)) throw Error('executor policy mismatch');
  if (now < request.issuedAt || now >= request.expiresAt) throw Error('request outside validity window');
  // Only the executor service may create files here. The administrator provisions the
  // shared journal; an unavailable or unwritable journal must never create a new one.
  const path = join(policy.journal, request.id + '.json');
  const entry = {id: request.id, principal, executor: request.executor, claimedAt: now,
    scopeSha256: digest(canonicalRequest(request))};
  writeFileSync(path, JSON.stringify(entry), { flag: 'wx', mode: 0o600 });
  return entry;
}

// The installation pin is independent of the peer feed, arguments, and environment.
export function runApproval(argv, io) {
  const policyDir = installedPolicy;
  try {
    const [verb, ...args] = argv;
    if (verb === '--help' && args.length === 0) {
      io.out(usage + '\n');
      return 0;
    }
    const now = () => Math.floor(Date.now() / 1000);
    if (verb === 'request' && (args.length === 1 || args.length === 2)) {
      const request = makeRequest(json(readBytes(args[0])), args[1] ?? '900', now());
      io.out(JSON.stringify(request) + '\n');
      return 0;
    }
    if (verb === 'link' && args.length === 1) {
      const request = json(readBytes(args[0]));
      const canonical = canonicalRequest(request);
      const time = now();
      if (time < request.issuedAt || time >= request.expiresAt) throw Error('stale request');
      const pin = json(readBytes(join(policyDir, 'operator.json')));
      const url = new URL(pin.origin);
      if (url.protocol !== 'https:' || url.origin !== pin.origin || url.hostname !== pin.rpId) {
        throw Error('invalid operator origin');
      }
      url.hash = 'request=' + Buffer.from(canonical).toString('base64url');
      io.out(url.href + '\n');
      return 0;
    }
    const post = verb === 'post';
    if (!(post && args.length === 3 || ['verify', 'claim'].includes(verb) && args.length === 2)) {
      io.err(usage + '\n');
      return 2;
    }
    const peer = post ? args.shift() : null;
    if (post && !/^[A-Za-z0-9_-]{1,64}$/.test(peer)) throw Error('invalid carrier label');
    const dir = join(dirname(feedPath(io.env)), 'approval-proofs');
    if (verb === 'claim' && args[0].startsWith('request:')) throw Error('claim needs the pending request');
    const request = args[0].startsWith('request:')
      ? readReceipt(dir, 'sha256:' + args[0].slice('request:'.length)) : json(readBytes(args[0]));
    const receipt = readReceipt(dir, args[1]);
    const trust = json(readBytes(join(policyDir, 'operator.json')));
    const principal = verifyReceipt(receipt, request, trust, now());
    let result = {principal, request};
    if (post) {
      const ref = saveArtifact(dir, receipt);
      const scopeRef = 'request:' + saveArtifact(dir, JSON.parse(canonicalRequest(request))).slice(7);
      const job = postPeerMessage({from: peer, env: io.env,
        text: 'Operator approval ' + request.id + ' for ' + request.executor +
          '. Inspect with aesop auth approval verify ' + scopeRef + ' ' + ref +
          '. Match the verified scope to your pending task before claiming.'});
      if (!job) throw Error('peerbus did not accept the reference');
      result = {job, ref, scopeRef, id: request.id};
    }
    if (verb === 'claim') result = claim(request, principal, policyDir, now());
    io.out(JSON.stringify(result) + '\n');
    return 0;
  } catch (err) {
    // Never echo parser input, paths, assertion material or local credentials.
    const reason = err?.code === 'EEXIST' ? 'request already claimed or storage conflict'
      : err?.code === 'ENOENT' ? 'missing request, proof, installed policy or claim journal'
      : 'scope, signature, validity window, executor or storage check failed';
    io.err('Approval refused: ' + reason + '\n');
    return 2;
  }
}
