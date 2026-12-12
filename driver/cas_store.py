import base64, hashlib, json, os, re, secrets, stat, time
from datetime import datetime, timezone
from pathlib import Path
SCHEMA, CHUNK_THRESHOLD, CHUNK_BYTES, MAX_SLICE_BYTES = "aesop-pointer-envelope-v1", 262144, 65536, 4096
MAX_REGEX_LEN, DEFAULT_SEARCH_TIMEOUT_S = 256, 1.0
_HEX_RE, _HEX64_RE, _HD_RE = re.compile(r"^[0-9a-f]+$"), re.compile(r"^[0-9a-f]{64}$"), re.compile(r"^[ \t]{0,3}#{1,6}[ \t]+[^ \t]")
_EC_RE = re.compile(r"(?<![A-Za-z0-9_])[Ee][Xx][Ii][Tt](?:ed)?(?:[ \t]+with)?(?:[ \t]+code)?[_=:\t ]+(-?[0-9]{1,3})(?![A-Za-z0-9_])")
_SW_RE = re.compile(r"(?<![A-Za-z0-9_])(PASS|PASSED|FAIL|FAILED|OK|ERROR|GREEN|RED|MERGED|BLOCKED)(?![A-Za-z0-9_])")
_NUM_RE, _SHA_RE = re.compile(r"(?<![A-Za-z0-9_#./-])(-?[0-9]+(?:\.[0-9]+)?)(?![A-Za-z0-9_./])"), re.compile(r"(?<![A-Za-z0-9_])([0-9a-f]{7,64})(?![A-Za-z0-9_])")
_PATH_RE, _PR_RE = re.compile(r"(?<![A-Za-z0-9_.-])((?:[A-Za-z0-9_.-]+/)+[A-Za-z0-9_.-]+\.[A-Za-z0-9]{1,8})(?![A-Za-z0-9_/])"), re.compile(r"(?:(?<![A-Za-z0-9_])PR[ \t]*#?|(?<![A-Za-z0-9_])#)([1-9][0-9]{0,6})(?![A-Za-z0-9_])")
_sha256 = lambda b: hashlib.sha256(b).hexdigest()

class CasIntegrityError(ValueError): pass
def resolve_cas_root(env=None) -> Path:
    env = os.environ if env is None else env
    if env.get("AESOP_CAS_ROOT"):
        p = Path(env["AESOP_CAS_ROOT"])
        if not p.is_absolute(): raise ValueError(f"AESOP_CAS_ROOT must be absolute: {env['AESOP_CAS_ROOT']!r}")
        return p
    return Path(env.get("HOME") or env.get("USERPROFILE") or os.path.expanduser("~")) / ".aesop/state/cas"
def _root_of(cas_root, env) -> Path:
    p = resolve_cas_root(env) if cas_root is None else Path(cas_root)
    if not p.is_absolute(): raise ValueError(f"cas_root must be absolute: {cas_root!r}")
    return p
def _no_symlink(*paths: Path) -> None:
    for p in paths:
        try: st = os.lstat(p)
        except FileNotFoundError: continue
        if stat.S_ISLNK(st.st_mode) or getattr(st, "st_reparse_tag", 0) or (getattr(st, "st_file_attributes", 0) & 0x400): raise CasIntegrityError(f"symlink refused: {p}")
def _verify_file(path: Path, expected: str) -> bytes:
    _no_symlink(path)
    try: raw = path.read_bytes()
    except FileNotFoundError as exc: raise CasIntegrityError(f"missing CAS object: {path}") from exc
    if _sha256(raw) != expected: raise CasIntegrityError(f"sha256 mismatch for {path}")
    return raw
def _write_excl_fsync(path: Path, data: bytes) -> None:
    with open(path, "xb") as fh: fh.write(data); fh.flush(); os.fsync(fh.fileno())
def _put_cas(root: Path, sub: str, ext: str, data: bytes) -> str:
    digest, sub_d, tmp_d = _sha256(data), root / sub, root / "tmp"
    shard, target, tmp = sub_d / digest[:2], sub_d / digest[:2] / f"{digest}.{ext}", tmp_d / f"{os.getpid()}-{secrets.token_hex(8)}.tmp"
    _no_symlink(root, tmp_d, sub_d, shard, target); tmp_d.mkdir(parents=True, exist_ok=True); shard.mkdir(parents=True, exist_ok=True); _no_symlink(root, tmp_d, sub_d, shard, target)
    try:
        _write_excl_fsync(tmp, data); _verify_file(tmp, digest)
        try: os.link(tmp, target)
        except FileExistsError: _verify_file(target, digest)
        except OSError:
            shard_tmp = shard / f".{os.getpid()}-{secrets.token_hex(8)}.tmp"
            try:
                _write_excl_fsync(shard_tmp, data)
                _verify_file(shard_tmp, digest)
                os.replace(shard_tmp, target)
            finally:
                shard_tmp.unlink(missing_ok=True)
            _verify_file(target, digest)
    finally: tmp.unlink(missing_ok=True)
    return digest
def _split_lines(raw: bytes):
    pos, out = 0, []
    while pos < len(raw): nl = raw.find(b"\n", pos); end = len(raw) if nl == -1 else nl + 1; out.append((pos, end, raw[pos:end])); pos = end
    return out
def _extract(raw: bytes, exit_code=None, status_word=None):
    rlines = _split_lines(raw)
    try: text = raw.decode("utf-8", errors="strict")
    except UnicodeDecodeError: return [], {"exit_code": exit_code, "head_lines": [], "numbers": [], "paths": [], "pr_refs": [], "shas": [], "status_word": status_word}, len(rlines)
    clines, in_fence, starts = [b.decode("utf-8").rstrip("\r\n") for _, _, b in rlines], False, []
    for i, s in enumerate(clines):
        if s.lstrip(" \t").startswith("```"): in_fence = not in_fence
        elif not in_fence and (_HD_RE.match(s) or s.startswith("diff --git ")): starts.append((i, "markdown" if _HD_RE.match(s) else "diff", s.strip(" \t")))
    sections = [{"byte_len": rlines[starts[k + 1][0] - 1 if k + 1 < len(starts) else len(rlines) - 1][1] - rlines[li][0], "byte_offset": rlines[li][0], "heading": hd, "index": k, "kind": sk, "line_end": starts[k + 1][0] if k + 1 < len(starts) else len(rlines), "line_start": li + 1, "sha256": _sha256(raw[rlines[li][0] : rlines[starts[k + 1][0] - 1 if k + 1 < len(starts) else len(rlines) - 1][1]])} for k, (li, sk, hd) in enumerate(starts)]
    uniq, ec_m, sw_m = (lambda seq: list(dict.fromkeys(seq))[:16]), _EC_RE.search(text), _SW_RE.search(text)
    return sections, {"exit_code": exit_code if exit_code is not None else (int(ec_m.group(1)) if ec_m else None), "head_lines": [l[:160] for l in clines if l.strip(" \t")][:5], "numbers": uniq(_NUM_RE.findall(text)), "paths": uniq(_PATH_RE.findall(text)), "pr_refs": uniq(["#" + m for m in _PR_RE.findall(text)]), "shas": uniq(_SHA_RE.findall(text)), "status_word": status_word if status_word is not None else (sw_m.group(1) if sw_m else None)}, len(rlines)
def pin_envelope(payload=b"", *, cas_root=None, env=None, **kw) -> dict:
    root, spec, to_b = _root_of(cas_root, env), ({**payload, **kw} if isinstance(payload, dict) else {"body": payload, **kw}), (lambda v: bytes(v) if isinstance(v, (bytes, bytearray)) else str(v).encode("utf-8"))
    raw_fields, fields_meta = {"body": to_b(spec.get("body", b"")), **{str(k): to_b(v) for k, v in (spec.get("fields") or {}).items()}}, {}
    for fname in sorted(raw_fields):
        fdata = raw_fields[fname]
        chunks = [_put_cas(root, "chunks", "blk", fdata[i : i + CHUNK_BYTES]) for i in range(0, len(fdata), CHUNK_BYTES)] if len(fdata) > CHUNK_THRESHOLD else []
        fields_meta[fname] = {"blob_sha256": _put_cas(root, "blobs", "blob", fdata), "byte_len": len(fdata), "chunks": chunks, "line_count": len(_split_lines(fdata))}
    sections, facts, body_lines = _extract(raw_fields["body"], spec.get("exit_code"), spec.get("status_word"))
    env_obj = {"byte_len": len(raw_fields["body"]), "content_type": spec.get("content_type") or "text/plain; charset=utf-8", "created_utc": spec.get("created_utc") or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "facts_extract": facts, "fields": fields_meta, "from": spec.get("from") or {"actor": "system", "id": "local"}, "in_reply_to_ptr": spec.get("in_reply_to_ptr"), "kind": spec.get("kind") or "artifact", "line_count": body_lines, "payload_sha256": fields_meta["body"]["blob_sha256"], "schema": SCHEMA, "sections": sections, "thread_id": spec.get("thread_id") or "", "to": spec.get("to") or {"actor": "system", "id": "local"}}
    return {"ptr_id": _put_cas(root, "envelopes", "json", json.dumps(env_obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")), **env_obj}
def resolve_short_ptr(prefix: str, ids=None, *, cas_root=None, env=None) -> str:
    if not isinstance(prefix, str) or not prefix or len(prefix) > 64 or not _HEX_RE.match(prefix): raise ValueError(f"invalid ptr prefix: {prefix!r}")
    if ids is None:
        root = _root_of(cas_root, env); env_d = root / "envelopes"; _no_symlink(root, env_d)
        if _HEX64_RE.match(prefix):
            shard, tgt = env_d / prefix[:2], env_d / prefix[:2] / f"{prefix}.json"; _no_symlink(shard, tgt)
            if not tgt.exists(): raise KeyError(f"ptr not found: {prefix}")
            return prefix
        shards = [env_d / prefix[:2]] if len(prefix) >= 2 else (list(env_d.iterdir()) if env_d.exists() else [])
        ids = [p.stem for sh in shards if (_no_symlink(sh) or sh.exists()) for p in sh.glob("*.json") if _HEX64_RE.match(p.stem)]
    hits = sorted({c for c in ids if c.startswith(prefix)})
    if len(hits) != 1: raise (KeyError(f"ptr not found: {prefix}") if not hits else ValueError(f"ambiguous ptr prefix: {prefix}"))
    return hits[0]
def inspect_ptr(ptr_id: str, *, cas_root=None, env=None) -> dict:
    root = _root_of(cas_root, env); full = resolve_short_ptr(ptr_id, cas_root=root); shard = root / "envelopes" / full[:2]; _no_symlink(root, root / "envelopes", shard)
    obj = json.loads(_verify_file(shard / f"{full}.json", full).decode("utf-8"))
    if not isinstance(obj, dict) or obj.get("schema") != SCHEMA: raise CasIntegrityError(f"invalid envelope schema for {full}")
    return {**obj, "ptr_id": full}  # the verified digest is assigned last; embedded metadata cannot replace it
def raw_bytes(ptr_id: str, field: str = "body", *, cas_root=None, env=None) -> bytes:
    root = _root_of(cas_root, env); fmeta = inspect_ptr(ptr_id, cas_root=root)["fields"].get(field)
    if not fmeta: raise KeyError(f"unknown field: {field!r}")
    bsha = str(fmeta["blob_sha256"])
    if not _HEX64_RE.match(bsha): raise CasIntegrityError("invalid blob sha")
    bshard = root / "blobs" / bsha[:2]; _no_symlink(root / "blobs", bshard); blob = _verify_file(bshard / f"{bsha}.blob", bsha)
    if len(blob) != int(fmeta["byte_len"]): raise CasIntegrityError("blob byte_len mismatch")
    return blob
def slice_ptr(ptr_id: str, field: str = "body", offset: int = 0, limit: int = MAX_SLICE_BYTES, *, cas_root=None, env=None) -> dict:
    if isinstance(limit, bool) or not isinstance(limit, int) or not (1 <= limit <= MAX_SLICE_BYTES) or isinstance(offset, bool) or not isinstance(offset, int) or offset < 0: raise ValueError("invalid offset or limit")
    root = _root_of(cas_root, env); env_obj = inspect_ptr(ptr_id, cas_root=root); fmeta = env_obj["fields"].get(field)
    if not fmeta: raise KeyError(f"unknown field: {field!r}")
    total, chunks, end = int(fmeta["byte_len"]), fmeta.get("chunks") or [], min(int(fmeta["byte_len"]), offset + limit)
    if offset > total: raise ValueError(f"offset {offset} > byte_len {total}")
    if chunks:
        if len(chunks) != (total + CHUNK_BYTES - 1) // CHUNK_BYTES: raise CasIntegrityError("chunk table length mismatch")
        bsha = str(fmeta.get("blob_sha256") or "")
        if not _HEX64_RE.match(bsha): raise CasIntegrityError("invalid blob sha")
        c0 = (total - 1) // CHUNK_BYTES if offset == end else offset // CHUNK_BYTES
        c1, blks, blob_h, seen_bytes = (c0 if offset == end else (end - 1) // CHUNK_BYTES), [], hashlib.sha256(), 0
        chunks_dir = root / "chunks"
        for idx, raw_sha in enumerate(chunks):
            csha = str(raw_sha)
            if not _HEX64_RE.match(csha): raise CasIntegrityError("invalid chunk sha")
            cshard = chunks_dir / csha[:2]; _no_symlink(chunks_dir, cshard); blk = _verify_file(cshard / f"{csha}.blk", csha)
            if len(blk) != min(CHUNK_BYTES, total - idx * CHUNK_BYTES): raise CasIntegrityError(f"chunk {idx} byte_len {len(blk)} does not match its position")  # digest-valid but misplaced
            blob_h.update(blk); seen_bytes += len(blk)
            if c0 <= idx <= c1: blks.append(blk)
        if seen_bytes != total or blob_h.hexdigest() != bsha: raise CasIntegrityError("chunk manifest does not match blob_sha256")
        part = b"" if offset == end else b"".join(blks)[offset - c0 * CHUNK_BYTES : end - c0 * CHUNK_BYTES]
    else: part = raw_bytes(env_obj["ptr_id"], field=field, cas_root=root)[offset:end]
    try: data, encoding = part.decode("utf-8", errors="strict"), "utf-8"
    except UnicodeDecodeError: data, encoding = base64.b64encode(part).decode("ascii"), "base64"
    return {"ptr_id": env_obj["ptr_id"], "field": field, "offset": offset, "next_offset": end if end < total else None, "bytes": len(part), "sha256": _sha256(part), "encoding": encoding, "data": data}
def _validate_regex(query: str) -> None:
    if len(query) > MAX_REGEX_LEN: raise ValueError(f"regex query exceeds {MAX_REGEX_LEN} chars")
    parser = getattr(re, "_parser", None)
    if parser is None:
        import sre_parse as parser  # type: ignore
    parsed = parser.parse(query)
    def _walk(nodes, in_repeat: bool) -> None:
        for op, av in nodes:
            op_name = str(op)
            if "REPEAT" in op_name:
                _, hi, sub = av
                repeatable = str(hi) == "MAXREPEAT" or (isinstance(hi, int) and hi > 1)
                if in_repeat and repeatable: raise ValueError("unsafe backtracking regex: nested quantifier")
                _walk(sub, in_repeat or repeatable)
            elif op_name.endswith("BRANCH"):
                if in_repeat and len(av[1]) > 1: raise ValueError("unsafe backtracking regex: alternation inside quantifier")
                for branch in av[1]: _walk(branch, in_repeat)
            elif op_name.endswith("SUBPATTERN"):
                _walk(av[-1], in_repeat)
    _walk(parsed, False)
def search_ptr(ptr_id: str, query: str, *, field: str = "body", max_hits: int = 20, regex: bool = False, timeout_s: float = DEFAULT_SEARCH_TIMEOUT_S, cas_root=None, env=None) -> dict:
    if not query: raise ValueError("query must be non-empty")
    if regex: _validate_regex(query)
    root = _root_of(cas_root, env); full = inspect_ptr(ptr_id, cas_root=root)["ptr_id"]
    raw, pat, matches, truncated = raw_bytes(full, field=field, cas_root=root), (re.compile(query) if regex else None), [], False
    deadline = time.monotonic() + float(timeout_s)
    for idx, (bo, _, lbytes) in enumerate(_split_lines(raw), 1):
        if time.monotonic() > deadline: raise TimeoutError("search_ptr timed out")
        s = lbytes.decode("utf-8", errors="replace").rstrip("\r\n")
        if (pat.search(s) if pat else (query in s)):
            if len(matches) >= max_hits: truncated = True; break
            matches.append({"line": idx, "byte_offset": bo, "snippet": s[:200]})
    return {"ptr_id": full, "field": field, "query": query, "matches": matches, "truncated": truncated}
