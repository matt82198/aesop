import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { canon, CasIntegrityError, inspectPtr, isQualifiedAbs, pinEnvelope, putCas, rawBytes, resolveCasRoot, resolveShortPtr, slicePtr } from '../chat/cas_store.mjs';

const REPO_ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const FIXTURES = JSON.parse(fs.readFileSync(path.join(REPO_ROOT, 'tests/fixtures/cas-envelope-cases.json'), 'utf8'));
const withCas = (fn) => { const d = fs.mkdtempSync(path.join(os.tmpdir(), 'cas-js-')); try { return fn(path.join(d, 'cas')); } finally { fs.rmSync(d, { recursive: true, force: true }); } };

test('resolveCasRoot, fixture vectors, resolveShortPtr, and ACR P1/P2 edge cases', () => withCas((casRoot) => {
  assert.throws(() => resolveCasRoot({ AESOP_CAS_ROOT: 'rel/cas' }));
  if (process.platform === 'win32') {
    assert.throws(() => resolveCasRoot({ AESOP_CAS_ROOT: '\\cas' }));
    assert.throws(() => resolveCasRoot({ AESOP_CAS_ROOT: '/cas' }));
  }
  assert.equal(resolveCasRoot({ AESOP_CAS_ROOT: casRoot }), casRoot);
  assert.equal(resolveCasRoot({ HOME: casRoot }), path.join(casRoot, '.aesop', 'state', 'cas'));
  // ACR P1 (:18): forward-slash UNC paths (including FQDN & IPv4) on Windows must be recognized as qualified absolute roots
  assert.equal(isQualifiedAbs('//server/share/state', 'win32'), true);
  assert.equal(isQualifiedAbs('//files.corp.local/share/cas', 'win32'), true);
  assert.equal(isQualifiedAbs('\\\\192.168.1.10\\share\\cas', 'win32'), true);
  assert.equal(isQualifiedAbs('//./share/cas', 'win32'), false);
  assert.equal(isQualifiedAbs('//server', 'win32'), false);
  assert.equal(isQualifiedAbs('/cas', 'win32'), false);
  assert.equal(resolveCasRoot({ HOME: '/c/posix/home', USERPROFILE: 'C:\\fixture\\home' }, 'win32'), path.win32.join('C:\\fixture\\home', '.aesop', 'state', 'cas'));
  assert.equal(resolveCasRoot({ AESOP_STATE_ROOT: '//server/share/state', HOME: casRoot, USERPROFILE: casRoot }, 'win32'), path.win32.join('//server/share/state', 'cas'));
  assert.equal(resolveCasRoot({ AESOP_CAS_ROOT: '//server/share/cas/' }, 'win32'), '//server/share/cas');
  // ACR P1 (5951a31e :18): explicit invalid/drive-relative AESOP_STATE_ROOT must throw instead of falling back to HOME
  assert.throws(() => resolveCasRoot({ AESOP_STATE_ROOT: 'C:state', HOME: casRoot, USERPROFILE: casRoot }, 'win32'), /AESOP_STATE_ROOT must be absolute/);
  assert.throws(() => resolveCasRoot({ AESOP_STATE_ROOT: 'rel/state', HOME: casRoot }, 'linux'), /AESOP_STATE_ROOT must be absolute/);
  assert.throws(() => resolveCasRoot({ AESOP_STATE_ROOT: '/state', HOME: casRoot, USERPROFILE: casRoot }, 'win32'), /AESOP_STATE_ROOT must be absolute/);
  for (const c of FIXTURES) {
    const res = pinEnvelope(c.input, { casRoot });
    assert.deepEqual([res.payload_sha256, res.ptr_id, inspectPtr(c.ptr_id.slice(0, 10), { casRoot }).ptr_id], [c.payload_sha256, c.ptr_id, c.ptr_id]);
    assert.deepEqual(rawBytes(c.ptr_id, { casRoot }), Buffer.from(c.input.body, 'utf8'));
  }
  const ids = FIXTURES.map((c) => c.ptr_id);
  assert.equal(resolveShortPtr(ids[0].slice(0, 8), ids), ids[0]);
  for (const bad of [['deadbeef', ids], [ids[0].slice(0, 4), [ids[0], `${ids[0].slice(0, 4)}${'f'.repeat(60)}`]]]) assert.throws(() => resolveShortPtr(...bad));
  // ACR P1 (:112): UTF-8 slices starting with BOM (EF BB BF) must preserve all 3 bytes
  const bomBuf = Buffer.from([0xef, 0xbb, 0xbf]);
  const bomEnv = pinEnvelope({ body: bomBuf, created_utc: '2026-12-05T00:00:00Z' }, { casRoot });
  const bomSlice = slicePtr(bomEnv.ptr_id, { offset: 0, limit: 16, casRoot });
  assert.equal(bomSlice.encoding, 'utf-8');
  assert.equal(bomSlice.bytes, 3);
  assert.deepEqual(Buffer.from(bomSlice.data, 'utf8'), bomBuf);
  // ACR P2 (:9): Windows backslash paths are extracted and normalized
  const winEnv = pinEnvelope({ body: 'C:\\src\\main.js and D:\\src\\main.js\n', created_utc: '2026-12-05T00:00:00Z' }, { casRoot });
  assert.deepEqual(winEnv.facts_extract.paths, ['C:/src/main.js', 'D:/src/main.js']);
  // a) Symlink/junction AESOP_STATE_ROOT
  const symBase = path.dirname(casRoot), realTarget = path.join(symBase, 'real-target'), symState = path.join(symBase, 'sym-state');
  fs.mkdirSync(realTarget, { recursive: true });
  fs.symlinkSync(realTarget, symState, process.platform === 'win32' ? 'junction' : 'dir');
  for (const stPath of [symState, `${symState}/`, `${symState}/.`]) {
    assert.throws(() => pinEnvelope({ body: 'x' }, { env: { AESOP_STATE_ROOT: stPath } }), CasIntegrityError);
  }
  assert.deepEqual(fs.readdirSync(realTarget), []);

  // b) Forged chunked envelope with swapped chunks
  const parts = []; for (let i = 0; i < 5; i += 1) parts.push(Buffer.alloc(65536, i + 65));
  const largeBody = Buffer.concat(parts);
  const validEnv = pinEnvelope({ body: largeBody, created_utc: '2026-12-05T00:00:00Z' }, { casRoot });
  const fmeta = validEnv.fields.body;
  const chunksCopy = [...fmeta.chunks];
  const tmpC = chunksCopy[0];
  chunksCopy[0] = chunksCopy[1];
  chunksCopy[1] = tmpC;
  const forgedEnvObj = { ...validEnv, fields: { body: { ...fmeta, chunks: chunksCopy } } };
  delete forgedEnvObj.ptr_id;
  const forgedDigest = putCas(casRoot, 'envelopes', 'json', Buffer.from(JSON.stringify(canon(forgedEnvObj)), 'utf8'));
  assert.throws(() => slicePtr(forgedDigest, { offset: 0, limit: 16, casRoot }), CasIntegrityError);
  // ACR P2 (:82): Finder .DS_Store file inside envelopes/ does not break 1-char prefix lookup
  const oneCharRoot = path.join(path.dirname(casRoot), 'cas-ds');
  const solo = pinEnvelope({ body: 'ds-store-safe', created_utc: '2026-12-05T00:00:00Z' }, { casRoot: oneCharRoot });
  fs.writeFileSync(path.join(oneCharRoot, 'envelopes', '.DS_Store'), 'junk');
  // ACR P2 (d6f69daf :84): regular file with 2-hex name inside envelopes/ does not crash 1-char lookup with ENOTDIR
  fs.writeFileSync(path.join(oneCharRoot, 'envelopes', `${solo.ptr_id[0]}${solo.ptr_id[1] === 'f' ? 'e' : 'f'}`), 'not-a-dir');
  assert.equal(resolveShortPtr(solo.ptr_id.slice(0, 1), null, { casRoot: oneCharRoot }), solo.ptr_id);
  // Blind P1 (:93, :101): directory named <64hex>.json ignored; prototype field name rejected
  const fakeHex = `${solo.ptr_id.slice(0, 4)}${'e'.repeat(60)}`;
  fs.mkdirSync(path.join(oneCharRoot, 'envelopes', fakeHex.slice(0, 2), `${fakeHex}.json`), { recursive: true });
  assert.equal(resolveShortPtr(solo.ptr_id.slice(0, 4), null, { casRoot: oneCharRoot }), solo.ptr_id);
  assert.throws(() => rawBytes(solo.ptr_id, { field: 'toString', casRoot: oneCharRoot }), /unknown field/);
  assert.throws(() => slicePtr(solo.ptr_id, { field: 'toString', casRoot: oneCharRoot }), /unknown field/);
}));

test('utf8 mid-codepoint base64, >256KB chunk paging, tamper, and symlink refusal', (t) => withCas((casRoot) => {
  const u = pinEnvelope(FIXTURES[1].input, { casRoot }), mid = slicePtr(u.ptr_id, { offset: 0, limit: 24, casRoot }), clean = slicePtr(u.ptr_id, { offset: 16, limit: 16, casRoot });
  assert.equal(mid.encoding, 'base64'); assert.deepEqual(Buffer.from(mid.data, 'base64'), Buffer.from(FIXTURES[1].input.body, 'utf8').subarray(0, 24));
  assert.deepEqual([clean.encoding, clean.data], ['utf-8', 'Alpha 🚀漢字']);
  for (const bad of [0, 4097]) assert.throws(() => slicePtr(u.ptr_id, { limit: bad, casRoot }));
  const big = Buffer.alloc(300000); for (let i = 0; i < big.length; i += 1) big[i] = 0x41 + ((Math.floor(i / 65536) * 7 + i) % 26);
  const pb = pinEnvelope({ body: big, created_utc: '2026-11-30T00:00:00Z' }, { casRoot }), parts = [];
  assert.equal(pb.fields.body.chunks.length, 5);
  assert.equal(new Set(pb.fields.body.chunks).size, 5);
  for (let off = 0; off !== null;) { const p = slicePtr(pb.ptr_id, { offset: off, limit: 4096, casRoot }); parts.push(Buffer.from(p.data, 'utf8')); off = p.next_offset; }
  assert.deepEqual(Buffer.concat(parts), big);
  const c2 = pb.fields.body.chunks[2], blk = path.join(casRoot, 'chunks', c2.slice(0, 2), `${c2}.blk`);
  fs.writeFileSync(blk, Buffer.concat([Buffer.from('Z'), fs.readFileSync(blk).subarray(1)]));
  assert.throws(() => slicePtr(pb.ptr_id, { offset: 131072, limit: 16, casRoot }), CasIntegrityError);
  fs.writeFileSync(path.join(casRoot, 'blobs', u.payload_sha256.slice(0, 2), `${u.payload_sha256}.blob`), Buffer.from('bad'));
  assert.throws(() => slicePtr(u.ptr_id, { offset: 0, limit: 8, casRoot }), CasIntegrityError);
  const envFile = path.join(casRoot, 'envelopes', u.ptr_id.slice(0, 2), `${u.ptr_id}.json`), realLstat = fs.lstatSync.bind(fs);
  for (const sym of [casRoot, path.dirname(envFile), envFile]) {
    const m = t.mock.method(fs, 'lstatSync', (p, ...r) => (path.resolve(String(p)) === path.resolve(sym) ? { ...realLstat(p, ...r), isSymbolicLink: () => true } : realLstat(p, ...r)));
    assert.throws(() => inspectPtr(u.ptr_id, { casRoot }), CasIntegrityError);
    if (sym === casRoot) assert.throws(() => inspectPtr(u.ptr_id, { casRoot: `${casRoot}/` }), CasIntegrityError);
    m.mock.restore();
  }
  // ACR P1 (:31): trailing separator on a symlinked casRoot must not bypass symlink refusal
  const symBase = path.dirname(casRoot), realTarget = path.join(symBase, 'real-cas-target'), symLink = path.join(symBase, 'sym-cas-root');
  fs.mkdirSync(realTarget, { recursive: true });
  fs.symlinkSync(realTarget, symLink, process.platform === 'win32' ? 'junction' : 'dir');
  for (const rawRoot of [`${symLink}/`, `${symLink}///`, `${symLink}${path.sep}`]) {
    assert.throws(() => pinEnvelope({ body: 'must-not-write' }, { casRoot: rawRoot }), CasIntegrityError);
  }
  assert.deepEqual(fs.readdirSync(realTarget), []);
}));

test('putCas EXDEV fallback writes via shard-local temp + rename instead of direct target copy', (t) => withCas((casRoot) => {
  const realLink = fs.linkSync.bind(fs);
  const realCopy = fs.copyFileSync.bind(fs);
  const realRename = fs.renameSync.bind(fs);
  const directCopies = [];
  const tempRenames = [];
  t.mock.method(fs, 'linkSync', () => {
    const err = new Error('cross-device link');
    err.code = 'EXDEV';
    throw err;
  });
  t.mock.method(fs, 'copyFileSync', (src, dst, mode) => {
    if (!String(dst).endsWith('.tmp')) directCopies.push(String(dst));
    return realCopy(src, dst, mode);
  });
  t.mock.method(fs, 'renameSync', (src, dst) => {
    if (String(src).endsWith('.tmp') && !String(dst).endsWith('.tmp')) tempRenames.push([String(src), String(dst)]);
    return realRename(src, dst);
  });
  const res = pinEnvelope({ body: 'exdev-atomic-fallback-payload', created_utc: '2026-12-05T00:00:00Z' }, { casRoot });
  t.mock.restoreAll();
  assert.deepEqual(directCopies, []);
  assert.ok(tempRenames.length >= 2);
  assert.deepEqual(rawBytes(res.ptr_id, { casRoot }), Buffer.from('exdev-atomic-fallback-payload', 'utf8'));
  // ACR P2 (5951a31e :45): EXDEV fallback must verify existing target instead of silently overwriting corruption
  const blobPath = path.join(casRoot, 'blobs', res.payload_sha256.slice(0, 2), `${res.payload_sha256}.blob`);
  fs.writeFileSync(blobPath, Buffer.from('corrupt-existing-blob'));
  t.mock.method(fs, 'linkSync', () => { const err = new Error('cross-device link'); err.code = 'EXDEV'; throw err; });
  assert.throws(() => pinEnvelope({ body: 'exdev-atomic-fallback-payload', created_utc: '2026-12-05T00:00:00Z' }, { casRoot }), CasIntegrityError);
  t.mock.restoreAll();
  // Blind P1 (:45): non-EXDEV link errors (EACCES) must rethrow instead of entering fallback
  t.mock.method(fs, 'linkSync', () => { const err = new Error('denied'); err.code = 'EACCES'; throw err; });
  assert.throws(() => pinEnvelope({ body: 'eacces-must-not-fallback', created_utc: '2026-12-05T00:00:00Z' }, { casRoot }), /denied/);
  t.mock.restoreAll();
  // Blind P1 (:120): chunk whose valid sha256 blob has wrong byte length must fail closed with CasIntegrityError
  const big2 = Buffer.alloc(300000); for (let i = 0; i < big2.length; i += 1) big2[i] = 0x42 + (i % 20);
  const pb2 = pinEnvelope({ body: big2, created_utc: '2026-12-05T00:00:00Z' }, { casRoot });
  const shortChunk = pinEnvelope({ body: 'tiny', created_utc: '2026-12-05T00:00:00Z' }, { casRoot });
  const tinyBuf = Buffer.from('tiny'), tinySha = shortChunk.payload_sha256;
  fs.mkdirSync(path.join(casRoot, 'chunks', tinySha.slice(0, 2)), { recursive: true });
  fs.writeFileSync(path.join(casRoot, 'chunks', tinySha.slice(0, 2), `${tinySha}.blk`), tinyBuf);
  const forged = { ...pb2 }; delete forged.ptr_id;
  forged.fields = { ...pb2.fields, body: { ...pb2.fields.body, chunks: [tinySha, ...pb2.fields.body.chunks.slice(1)] } };
  const forgedRaw = Buffer.from(JSON.stringify(forged), 'utf8');
  const badEnv = pinEnvelope({ body: forgedRaw, created_utc: '2026-12-05T00:00:00Z' }, { casRoot });
  fs.mkdirSync(path.join(casRoot, 'envelopes', badEnv.payload_sha256.slice(0, 2)), { recursive: true });
  fs.writeFileSync(path.join(casRoot, 'envelopes', badEnv.payload_sha256.slice(0, 2), `${badEnv.payload_sha256}.json`), forgedRaw);
  assert.throws(() => slicePtr(badEnv.payload_sha256, { offset: 0, limit: 16, casRoot }), CasIntegrityError);
  void realLink;
}));

test('ACR 612a3878 [P1]: trailing dot symlinked casRoot refuses writes', (t) => withCas((casRoot) => {
  const symBase = path.dirname(casRoot), realTarget = path.join(symBase, 'real-cas-dot-target'), symLink = path.join(symBase, 'sym-cas-dot-root');
  fs.mkdirSync(realTarget, { recursive: true });
  fs.symlinkSync(realTarget, symLink, process.platform === 'win32' ? 'junction' : 'dir');
  for (const rawRoot of [`${symLink}/.`, `${symLink}/./`, `${symLink}${path.sep}.`, `${symLink}${path.sep}.${path.sep}`]) {
    assert.throws(() => pinEnvelope({ body: 'must-not-write-dot' }, { casRoot: rawRoot }), CasIntegrityError);
  }
  assert.deepEqual(fs.readdirSync(realTarget), []);
  // Also simulate POSIX lstat('/path/link/.') returning target stats when trailing '/.' is not normalized away
  fs.mkdirSync(casRoot, { recursive: true });
  const realLstat = fs.lstatSync.bind(fs), normRoot = path.resolve(casRoot);
  const m = t.mock.method(fs, 'lstatSync', (p, ...r) => (String(p) === normRoot ? { ...realLstat(p, ...r), isSymbolicLink: () => true } : realLstat(p, ...r)));
  try {
    for (const rawRoot of [`${casRoot}/.`, `${casRoot}/./`, `${casRoot}${path.sep}.`]) {
      assert.throws(() => pinEnvelope({ body: 'must-normalize-dot' }, { casRoot: rawRoot }), CasIntegrityError);
    }
  } finally { m.mock.restore(); }
}));

test('ACR 612a3878 [P2]: pinEnvelope with JSON-parsed __proto__ field stores and round-trips', () => withCas((casRoot) => {
  const parsedFields = JSON.parse('{"__proto__":"proto-val","extra":"ok"}');
  const protoEnv = pinEnvelope({ body: 'proto-body', fields: parsedFields, created_utc: '2026-12-05T00:00:00Z' }, { casRoot });
  assert.ok(Object.hasOwn(protoEnv.fields, '__proto__'));
  assert.deepEqual(rawBytes(protoEnv.ptr_id, { field: '__proto__', casRoot }), Buffer.from('proto-val', 'utf8'));
  assert.deepEqual(rawBytes(protoEnv.ptr_id, { field: 'extra', casRoot }), Buffer.from('ok', 'utf8'));
  assert.equal(slicePtr(protoEnv.ptr_id, { field: '__proto__', offset: 0, limit: 16, casRoot }).data, 'proto-val');
  assert.ok(Object.hasOwn(inspectPtr(protoEnv.ptr_id, { casRoot }).fields, '__proto__'));
}));

test('ACR 612a3878 [P2]: resolveShortPtr ignores shard-mismatched envelope filenames', () => withCas((casRoot) => {
  const shardRoot = path.join(path.dirname(casRoot), 'cas-shard-mismatch');
  const misplacedId = `ab${'0'.repeat(62)}`;
  fs.mkdirSync(path.join(shardRoot, 'envelopes', 'ac'), { recursive: true });
  fs.writeFileSync(path.join(shardRoot, 'envelopes', 'ac', `${misplacedId}.json`), '{}');
  assert.throws(() => resolveShortPtr('a', null, { casRoot: shardRoot }), /ptr not found: a/);
  let aEnv;
  for (let i = 0; i < 256; i += 1) {
    const cand = pinEnvelope({ body: `a-prefix-seed-${i}`, created_utc: '2026-12-05T00:00:00Z' }, { casRoot: shardRoot });
    if (cand.ptr_id.startsWith('a')) { aEnv = cand; break; }
  }
  assert.ok(aEnv, 'expected an envelope ptr_id starting with a');
  assert.equal(resolveShortPtr('a', null, { casRoot: shardRoot }), aEnv.ptr_id);
}));
