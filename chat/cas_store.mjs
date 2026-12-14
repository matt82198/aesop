// unwired-ok: #1545 S1 standalone Node pointer-envelope CAS store (wired in S2+)
import { createHash, randomBytes } from 'node:crypto';
import fs from 'node:fs';
import { homedir } from 'node:os';
import path from 'node:path';
import { TextDecoder } from 'node:util';
const SCHEMA = 'aesop-pointer-envelope-v1', CHUNK_THRESHOLD = 262144, CHUNK_BYTES = 65536, MAX_SLICE_BYTES = 4096;
const HEX_RE = /^[0-9a-f]+$/, HEX2_RE = /^[0-9a-f]{2}$/, HEX64_RE = /^[0-9a-f]{64}$/, HD_RE = /^[ \t]{0,3}#{1,6}[ \t]+[^ \t]/;
const EC_RE = /(?<![A-Za-z0-9_])[Ee][Xx][Ii][Tt](?:ed)?(?:[ \t]+with)?(?:[ \t]+code)?[_=:\t ]+(-?[0-9]{1,3})(?![A-Za-z0-9_])/, SW_RE = /(?<![A-Za-z0-9_])(PASS|PASSED|FAIL|FAILED|OK|ERROR|GREEN|RED|MERGED|BLOCKED)(?![A-Za-z0-9_])/;
const NUM_RE = /(?<![A-Za-z0-9_#./-])(-?[0-9]+(?:\.[0-9]+)?)(?![A-Za-z0-9_./])/g, PATH_RE = /(?<![A-Za-z0-9_.:\\-])([A-Za-z]:[/\\](?:[A-Za-z0-9_.-]+[/\\])*[A-Za-z0-9_.-]+\.[A-Za-z0-9]{1,8}|(?:[A-Za-z0-9_.-]+[/\\])+[A-Za-z0-9_.-]+\.[A-Za-z0-9]{1,8})(?![A-Za-z0-9_/\\])/g;
const PR_RE = /(?:(?<![A-Za-z0-9_])PR[ \t]*#?|(?<![A-Za-z0-9_])#)([1-9][0-9]{0,6})(?![A-Za-z0-9_])/g, SHA_RE = /(?<![A-Za-z0-9_])([0-9a-f]{7,64})(?![A-Za-z0-9_])/g;
const sha256 = (buf) => createHash('sha256').update(buf).digest('hex'), utf8Strict = new TextDecoder('utf-8', { fatal: true, ignoreBOM: true });
export const canon = (v) => (Array.isArray(v) ? v.map(canon) : (v && typeof v === 'object' ? Object.fromEntries(Object.keys(v).sort().map((k) => [k, canon(v[k])])) : v));
export const isQualifiedAbs = (p, platform = process.platform) => (typeof p === 'string' && (platform === 'win32' ? path.win32.isAbsolute(p) && /^(?:[A-Za-z]:[\\/]|[\\/]{2}(?![.?](?:[\\/]|$))[^\\/]+(?:[\\/][^\\/]+)+|[\\/]{2}[.?][\\/](?:UNC[\\/][^\\/]+[\\/][^\\/]+|[A-Za-z]:[\\/]))/.test(p) : path.posix.isAbsolute(p)));
const trimSep = (p, platform = process.platform) => {
  const root = (platform === 'win32' ? path.win32 : path.posix).parse(p).root;
  let s = p;
  while (s.length > root.length && (s.endsWith('/') || (platform === 'win32' && s.endsWith('\\')))) s = s.slice(0, -1);
  return s;
};
export class CasIntegrityError extends Error { constructor(msg) { super(msg); this.name = 'CasIntegrityError'; } }
export function resolveCasRoot(env = process.env, platform = process.platform) {
  const mod = platform === 'win32' ? path.win32 : path.posix;
  if (env.AESOP_CAS_ROOT) { if (!isQualifiedAbs(env.AESOP_CAS_ROOT, platform)) throw new Error(`AESOP_CAS_ROOT must be absolute: ${env.AESOP_CAS_ROOT}`); return trimSep(env.AESOP_CAS_ROOT, platform); }
  if (env.AESOP_STATE_ROOT) { if (!isQualifiedAbs(env.AESOP_STATE_ROOT, platform)) throw new Error(`AESOP_STATE_ROOT must be absolute: ${env.AESOP_STATE_ROOT}`); return mod.join(trimSep(env.AESOP_STATE_ROOT, platform), 'cas'); }
  const cands = platform === 'win32' ? [env.USERPROFILE, env.HOME, homedir()] : [env.HOME, env.USERPROFILE, homedir()];
  const home = cands.find((c) => isQualifiedAbs(c, platform)) || homedir();
  return mod.join(trimSep(home, platform), '.aesop', 'state', 'cas');
}
const noAncSym = (raw) => {
  let cur = trimSep(path.normalize(String(raw)));
  while (true) {
    noSymlink(cur);
    const par = path.dirname(cur);
    if (par === cur || fs.existsSync(cur)) break;
    cur = par;
  }
};
const rootOf = (o = {}) => {
  const env = o.env ?? process.env;
  let r;
  if (o.casRoot == null) {
    r = resolveCasRoot(env);
    if (!env.AESOP_CAS_ROOT && env.AESOP_STATE_ROOT) {
      noAncSym(env.AESOP_STATE_ROOT);
    } else if (!env.AESOP_CAS_ROOT && !env.AESOP_STATE_ROOT) {
      noAncSym(path.dirname(r));
      noAncSym(path.dirname(path.dirname(r)));
    }
  } else {
    r = o.casRoot;
    if (!isQualifiedAbs(r)) throw new Error(`casRoot must be absolute: ${r}`);
  }
  const norm = trimSep(path.normalize(r));
  noAncSym(norm);
  return norm;
};
const noSymlink = (...ps) => { for (const raw of ps) { const p = trimSep(path.normalize(String(raw))); try { if (fs.lstatSync(p).isSymbolicLink()) throw new CasIntegrityError(`symlink refused: ${p}`); } catch (e) { if (e instanceof CasIntegrityError || e.code !== 'ENOENT') throw e; } } };
function verifyFile(p, expected) {
  noSymlink(p); let raw;
  try { raw = fs.readFileSync(p); } catch (e) { if (e.code === 'ENOENT') throw new CasIntegrityError(`missing CAS object: ${p}`); throw e; }
  if (sha256(raw) !== expected) throw new CasIntegrityError(`sha256 mismatch for ${p}`);
  return raw;
}
export function putCas(root, sub, ext, buf) {
  const digest = sha256(buf), subD = path.join(root, sub), tmpD = path.join(root, 'tmp'), shard = path.join(subD, digest.slice(0, 2)), target = path.join(shard, `${digest}.${ext}`), tmp = path.join(tmpD, `${process.pid}-${randomBytes(8).toString('hex')}.tmp`);
  noSymlink(root, tmpD, subD, shard, target); fs.mkdirSync(tmpD, { recursive: true }); fs.mkdirSync(shard, { recursive: true }); noSymlink(root, tmpD, subD, shard, target);
  try {
    const fd = fs.openSync(tmp, 'wx', 0o644); try { fs.writeFileSync(fd, buf); fs.fsyncSync(fd); } finally { fs.closeSync(fd); }
    verifyFile(tmp, digest);
    try {
      fs.linkSync(tmp, target);
    } catch (e) {
      if (e.code === 'EXDEV' || e.code === 'EPERM' || e.code === 'ENOTSUP' || e.code === 'ENOSYS') {
        const shardTmp = path.join(shard, `.${process.pid}-${randomBytes(8).toString('hex')}.tmp`);
        try {
          fs.copyFileSync(tmp, shardTmp, fs.constants.COPYFILE_EXCL);
          const sfd = fs.openSync(shardTmp, 'r+');
          try { fs.fsyncSync(sfd); } finally { fs.closeSync(sfd); }
          verifyFile(shardTmp, digest);
          try {
            fs.linkSync(shardTmp, target);
          } catch (e2) {
            if (e2.code === 'EXDEV' || e2.code === 'EPERM' || e2.code === 'ENOTSUP' || e2.code === 'ENOSYS') {
              let exists = false;
              try { fs.lstatSync(target); exists = true; } catch (e3) { if (e3.code !== 'ENOENT') throw e3; }
              if (!exists) { try { fs.renameSync(shardTmp, target); } catch (e4) { if (e4.code !== 'EEXIST') throw e4; } }
            } else if (e2.code !== 'EEXIST') throw e2;
          }
        } finally {
          fs.rmSync(shardTmp, { force: true });
        }
      } else if (e.code !== 'EEXIST') throw e;
      verifyFile(target, digest);
    }
  } finally { fs.rmSync(tmp, { force: true }); }
  return digest;
}
const splitLines = (buf) => { const out = []; for (let p = 0; p < buf.length;) { const nl = buf.indexOf(0x0a, p), e = nl === -1 ? buf.length : nl + 1; out.push([p, e, buf.subarray(p, e)]); p = e; } return out; };
function extract(raw, exitCode = null, statusWord = null) {
  const rlines = splitLines(raw); let text;
  try { text = utf8Strict.decode(raw); } catch { return [[], { exit_code: exitCode, head_lines: [], numbers: [], paths: [], pr_refs: [], shas: [], status_word: statusWord }, rlines.length]; }
  const clines = rlines.map(([, , b]) => b.toString('utf8').replace(/[\r\n]+$/, '')), starts = []; let inFence = false;
  clines.forEach((s, i) => { if (s.replace(/^[ \t]+/, '').startsWith('```')) inFence = !inFence; else if (!inFence && (HD_RE.test(s) || s.startsWith('diff --git '))) starts.push([i, HD_RE.test(s) ? 'markdown' : 'diff', s.replace(/^[ \t]+|[ \t]+$/g, '')]); });
  const sections = starts.map(([li, sk, hd], idx) => { const eli = idx + 1 < starts.length ? starts[idx + 1][0] - 1 : rlines.length - 1, bo = rlines[li][0], be = rlines[eli][1]; return { byte_len: be - bo, byte_offset: bo, heading: hd, index: idx, kind: sk, line_end: eli + 1, line_start: li + 1, sha256: sha256(raw.subarray(bo, be)) }; });
  const uniq = (a) => [...new Set(a)].slice(0, 16), all = (re, fn = (m) => m[1]) => Array.from(text.matchAll(re), fn), ecM = EC_RE.exec(text), swM = SW_RE.exec(text);
  return [sections, { exit_code: exitCode ?? (ecM ? Number.parseInt(ecM[1], 10) : null), head_lines: clines.filter((l) => l.replace(/^[ \t]+|[ \t]+$/g, '') !== '').slice(0, 5).map((l) => Array.from(l).slice(0, 160).join('')), numbers: uniq(all(NUM_RE)), paths: uniq(all(PATH_RE, (m) => m[1].replace(/\\/g, '/'))), pr_refs: uniq(all(PR_RE, (m) => `#${m[1]}`)), shas: uniq(all(SHA_RE)), status_word: statusWord ?? (swM ? swM[1] : null) }, rlines.length];
}
export function pinEnvelope(input = {}, opts = {}) {
  const root = rootOf(opts), spec = Buffer.isBuffer(input) || typeof input === 'string' ? { body: input } : input, toBuf = (v) => (Buffer.isBuffer(v) ? Buffer.from(v) : Buffer.from(String(v ?? ''), 'utf8')), rawFields = Object.assign(Object.create(null), { body: toBuf(spec.body ?? '') }), fieldsMeta = Object.create(null);
  for (const [k, v] of Object.entries(spec.fields ?? {})) rawFields[k] = toBuf(v);
  for (const fname of Object.keys(rawFields).sort()) {
    const fdata = rawFields[fname], chunks = [];
    if (fdata.length > CHUNK_THRESHOLD) for (let i = 0; i < fdata.length; i += CHUNK_BYTES) chunks.push(putCas(root, 'chunks', 'blk', fdata.subarray(i, i + CHUNK_BYTES)));
    fieldsMeta[fname] = { blob_sha256: putCas(root, 'blobs', 'blob', fdata), byte_len: fdata.length, chunks, line_count: splitLines(fdata).length };
  }
  const [sections, facts, bodyLines] = extract(rawFields.body, spec.exit_code ?? null, spec.status_word ?? null);
  const envObj = { byte_len: rawFields.body.length, content_type: spec.content_type || 'text/plain; charset=utf-8', created_utc: spec.created_utc || new Date().toISOString().replace(/\.\d{3}Z$/, 'Z'), facts_extract: facts, fields: fieldsMeta, from: spec.from || { actor: 'system', id: 'local' }, in_reply_to_ptr: spec.in_reply_to_ptr ?? null, kind: spec.kind || 'artifact', line_count: bodyLines, payload_sha256: fieldsMeta.body.blob_sha256, schema: SCHEMA, sections, thread_id: spec.thread_id || '', to: spec.to || { actor: 'system', id: 'local' } };
  return { ptr_id: putCas(root, 'envelopes', 'json', Buffer.from(JSON.stringify(canon(envObj)), 'utf8')), ...envObj };
}
export function resolveShortPtr(prefix, ids, opts = {}) {
  if (typeof prefix !== 'string' || !prefix || prefix.length > 64 || !HEX_RE.test(prefix)) throw new Error(`invalid ptr prefix: ${prefix}`);
  let pool = ids;
  if (!pool) {
    const root = rootOf(opts), envD = path.join(root, 'envelopes'); noSymlink(root, envD);
    if (HEX64_RE.test(prefix)) { const sh = path.join(envD, prefix.slice(0, 2)), f = path.join(sh, `${prefix}.json`); noSymlink(sh, f); let st; try { st = fs.lstatSync(f); } catch (e) { if (e.code === 'ENOENT') throw new Error(`ptr not found: ${prefix}`); throw e; } if (!st.isFile()) throw new Error(`ptr not found: ${prefix}`); return prefix; }
    const shards = prefix.length >= 2 ? [path.join(envD, prefix.slice(0, 2))] : (fs.existsSync(envD) ? fs.readdirSync(envD).filter((n) => HEX2_RE.test(n) && n.startsWith(prefix)).map((n) => path.join(envD, n)) : []);
    pool = [];
    for (const sh of shards) {
      let shSt;
      try { shSt = fs.lstatSync(sh); } catch (e) { if (e.code === 'ENOENT') continue; throw e; }
      if (shSt.isSymbolicLink()) throw new CasIntegrityError(`symlink refused: ${sh}`);
      if (!shSt.isDirectory()) continue;
      let names;
      try { names = fs.readdirSync(sh); } catch (e) { if (e.code === 'ENOENT') continue; throw e; }
      const shardHex = path.basename(sh);
      for (const n of names) {
        if (!n.endsWith('.json')) continue;
        const full = n.slice(0, -5);
        if (!HEX64_RE.test(full) || !full.startsWith(shardHex)) continue;
        const ep = path.join(sh, n);
        let eSt;
        try { eSt = fs.lstatSync(ep); } catch (e) { if (e.code === 'ENOENT') continue; throw e; }
        if (eSt.isSymbolicLink()) throw new CasIntegrityError(`symlink refused: ${ep}`);
        if (eSt.isFile()) pool.push(full);
      }
    }
  }
  const hits = [...new Set([...pool].filter((c) => c.startsWith(prefix)))].sort();
  if (hits.length !== 1) throw new Error(hits.length === 0 ? `ptr not found: ${prefix}` : `ambiguous ptr prefix: ${prefix}`);
  return hits[0];
}
export function inspectPtr(ptrId, opts = {}) {
  const root = rootOf(opts), full = resolveShortPtr(ptrId, null, { casRoot: root }), sh = path.join(root, 'envelopes', full.slice(0, 2)); noSymlink(root, path.join(root, 'envelopes'), sh);
  let obj;
  try { obj = JSON.parse(utf8Strict.decode(verifyFile(path.join(sh, `${full}.json`), full))); } catch (e) { if (e instanceof CasIntegrityError) throw e; throw new CasIntegrityError(`invalid envelope json for ${full}`); }
  if (!obj || typeof obj !== 'object' || Array.isArray(obj) || obj.schema !== SCHEMA) throw new CasIntegrityError(`invalid envelope schema for ${full}`);
  return { ...obj, ptr_id: full };
}
export function rawBytes(ptrId, { field = 'body', casRoot, env } = {}) {
  const root = rootOf({ casRoot, env }), envObj = inspectPtr(ptrId, { casRoot: root }), fields = envObj.fields;
  const fmeta = fields && typeof fields === 'object' && Object.hasOwn(fields, field) ? fields[field] : null; if (!fmeta) throw new Error(`unknown field: ${field}`);
  const bsha = String(fmeta.blob_sha256); if (!HEX64_RE.test(bsha) || (field === 'body' && envObj.payload_sha256 !== bsha)) throw new CasIntegrityError('invalid blob sha');
  const total = fmeta.byte_len, chunks = fmeta.chunks ?? [];
  const sh = path.join(root, 'blobs', bsha.slice(0, 2)); noSymlink(root, path.join(root, 'blobs'), sh);
  const blob = verifyFile(path.join(sh, `${bsha}.blob`), bsha); if (blob.length !== total) throw new CasIntegrityError('blob byte_len mismatch');
  if (chunks.length > 0) {
    if (chunks.length !== Math.ceil(total / CHUNK_BYTES)) throw new CasIntegrityError('chunk table length mismatch');
    const h = createHash('sha256');
    for (let i = 0; i < chunks.length; i += 1) {
      const csha = String(chunks[i]); if (!HEX64_RE.test(csha)) throw new CasIntegrityError('invalid chunk sha');
      const csh = path.join(root, 'chunks', csha.slice(0, 2)); noSymlink(root, path.join(root, 'chunks'), csh);
      const blk = verifyFile(path.join(csh, `${csha}.blk`), csha);
      const expLen = i === chunks.length - 1 ? total - i * CHUNK_BYTES : CHUNK_BYTES;
      if (blk.length !== expLen) throw new CasIntegrityError('chunk byte_len mismatch');
      h.update(blk);
    }
    if (h.digest('hex') !== bsha) throw new CasIntegrityError('chunk stream sha256 mismatch');
  }
  return blob;
}
export function slicePtr(ptrId, { field = 'body', offset = 0, limit = MAX_SLICE_BYTES, casRoot, env } = {}) {
  if (!Number.isInteger(limit) || limit < 1 || limit > MAX_SLICE_BYTES || !Number.isInteger(offset) || offset < 0) throw new RangeError('invalid offset or limit');
  const root = rootOf({ casRoot, env }), envObj = inspectPtr(ptrId, { casRoot: root }), fields = envObj.fields;
  const fmeta = fields && typeof fields === 'object' && Object.hasOwn(fields, field) ? fields[field] : null; if (!fmeta) throw new Error(`unknown field: ${field}`);
  const total = fmeta.byte_len, chunks = fmeta.chunks ?? [];
  if (!Number.isSafeInteger(total) || total < 0 || !Array.isArray(chunks)) throw new CasIntegrityError('invalid field metadata');
  const end = Math.min(total, offset + limit); if (offset > total) throw new RangeError(`offset ${offset} > byte_len ${total}`);
  let part;
  if (chunks.length > 0) {
    const bsha = String(fmeta.blob_sha256);
    if (!HEX64_RE.test(bsha) || (field === 'body' && envObj.payload_sha256 !== bsha)) throw new CasIntegrityError('invalid blob sha');
    const bsh = path.join(root, 'blobs', bsha.slice(0, 2));
    noSymlink(root, path.join(root, 'blobs'), bsh);
    if (verifyFile(path.join(bsh, `${bsha}.blob`), bsha).length !== total) throw new CasIntegrityError('blob byte_len mismatch');
    if (chunks.length !== Math.ceil(total / CHUNK_BYTES)) throw new CasIntegrityError('chunk table length mismatch');
    const c0 = offset === end ? Math.floor((total - 1) / CHUNK_BYTES) : Math.floor(offset / CHUNK_BYTES), c1 = offset === end ? c0 : Math.floor((end - 1) / CHUNK_BYTES), blks = [];
    const h = createHash('sha256');
    for (let i = 0; i < chunks.length; i += 1) {
      const csha = String(chunks[i]);
      if (!HEX64_RE.test(csha)) throw new CasIntegrityError('invalid chunk sha');
      const sh = path.join(root, 'chunks', csha.slice(0, 2));
      noSymlink(root, path.join(root, 'chunks'), sh);
      const blk = verifyFile(path.join(sh, `${csha}.blk`), csha);
      const expLen = i === chunks.length - 1 ? total - i * CHUNK_BYTES : CHUNK_BYTES;
      if (blk.length !== expLen) throw new CasIntegrityError('chunk byte_len mismatch');
      h.update(blk);
      if (i >= c0 && i <= c1) blks.push(blk);
    }
    if (h.digest('hex') !== bsha) throw new CasIntegrityError('chunk stream sha256 mismatch');
    part = offset === end ? Buffer.alloc(0) : Buffer.concat(blks).subarray(offset - c0 * CHUNK_BYTES, end - c0 * CHUNK_BYTES);
  } else { part = rawBytes(envObj.ptr_id, { field, casRoot: root }).subarray(offset, end); }
  let encoding = 'utf-8', data; try { data = utf8Strict.decode(part); } catch { encoding = 'base64'; data = part.toString('base64'); }
  return { ptr_id: envObj.ptr_id, field, offset, next_offset: end < total ? end : null, bytes: part.length, sha256: sha256(part), encoding, data };
}
