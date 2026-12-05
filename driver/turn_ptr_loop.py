#!/usr/bin/env python3
"""Sticky-16k CAS pointer turn loop and bounded deterministic tools for Qwen."""
import codecs, hashlib, http.client, importlib, json, math, os, re, secrets, stat, sys, time
from collections import namedtuple
from pathlib import Path
from urllib.parse import urlsplit
DRIVER_DIR = Path(__file__).resolve().parent
if str(DRIVER_DIR) not in sys.path: sys.path.insert(0, str(DRIVER_DIR))
try: from driver import cas_store as _cas_mod  # type: ignore
except ImportError: _cas_mod = importlib.import_module("cas_store") if (DRIVER_DIR / "cas_store.py").is_file() else None
from openai_compatible_driver import is_ollama_base_url  # noqa: E402
from turn_backend import EXIT_OK, EXIT_PROVIDER  # noqa: E402
from turn_context import DENSE_CHARS_PER_TOKEN, is_ollama, refusal_reason, reported_window_refusal  # noqa: E402
from turn_gate import refusal_for  # noqa: E402
from turn_stream import DEFAULT_TIMEOUT_MS, EXIT_CANCELLED, CancelToken, TurnFailure, _connect_failure, _default_connect, _is_timeout, _positive_number, _timeout_failure, exit_code_for, provider_message, status_failure  # noqa: E402
POINTER_STICKY_CTX, PROMPT_CHAR_BUDGET, INLINE_SHORT_MAX, INLINE_INPUT_MAX, MAX_SLICE_BYTES, MAX_TOOL_ROUNDS = 16384, 36000, 2048, 4096, 4096, 6
MAX_SEARCH_HITS, LEDGER_CHAR_BUDGET, MAX_RESPONSE_BYTES = 10, PROMPT_CHAR_BUDGET // 2, 4 * 1024 * 1024  # fixed search result cap; ledger share of prompt budget; response byte cap
_SHA_RE, _SEC_RE = re.compile(r"[0-9a-fA-F]{64}"), re.compile(r"^(?:#{1,4}\s+.+|={3,}.*|-{3,}.*|diff --git .+)$")
PTR_TOOLS = [{"type": "function", "function": {"name": n, "parameters": {"type": "object", "properties": p, "required": r}}} for n, p, r in (("ptr_inspect", {"ptr_id": {"type": "string"}}, ["ptr_id"]), ("ptr_slice", {"ptr_id": {"type": "string"}, "field": {"type": "string"}, "start": {"type": "integer"}, "end": {"type": "integer"}}, ["ptr_id"]), ("ptr_search", {"ptr_id": {"type": "string"}, "query": {"type": "string"}}, ["ptr_id", "query"]), ("dispatch_intent", {"target": {"type": "string"}, "input_ptr": {"type": "string"}}, ["target", "input_ptr"]))]
PointerTurnResult = namedtuple("PointerTurnResult", ("ok", "text", "provider", "model", "exit_code", "elapsed_ms", "error", "cancelled", "usage", "dispatches", "refused", "failure_cls"), defaults=(0, None, False, None, (), False, None))
def _clean_sha(ptr_id) -> str:
    s = str((ptr_id.get("ptr_id") or ptr_id.get("sha256")) if isinstance(ptr_id, dict) else (ptr_id or "")).strip()
    s = s[7:] if s.startswith("sha256:") else s
    if not _SHA_RE.fullmatch(s): raise ValueError(f"invalid ptr_id: {ptr_id!r}")
    return s.lower()
def _pointer_sha(text: str):
    """Return the lowercase digest when text is a supported pointer form (bare 64-hex or sha256:<hex>), else None."""
    s = text.strip(); s = s[7:] if s.startswith("sha256:") else s
    return s.lower() if _SHA_RE.fullmatch(s) else None
def _refuse_symlinks(*paths) -> None:
    """Fail closed when any path component is a symlink or Windows reparse point (mirrors cas_store._no_symlink)."""
    for p in paths:
        try: st = os.lstat(p)
        except FileNotFoundError: continue
        if stat.S_ISLNK(st.st_mode) or getattr(st, "st_reparse_tag", 0) or (getattr(st, "st_file_attributes", 0) & 0x400): raise ValueError(f"symlink refused: {p}")
def _envelope_from_bytes(raw: bytes, sha: str, role="blob", facts_extract=None) -> dict:
    """Derive the pointer envelope purely from verified bytes; no I/O."""
    secs, pos = [], 0
    for idx, line in enumerate(raw.splitlines(keepends=True)):
        txt = line.decode("utf-8", errors="replace").rstrip("\r\n")
        if _SEC_RE.match(txt) and len(secs) < 16: secs.append({"title": txt[:80], "line": idx + 1, "start": pos, "end": min(len(raw), pos + MAX_SLICE_BYTES)})
        pos += len(line)
    secs = secs or ([{"title": f"page_{i // MAX_SLICE_BYTES}", "start": i, "end": min(len(raw), i + MAX_SLICE_BYTES)} for i in range(0, min(len(raw), MAX_SLICE_BYTES * 16), MAX_SLICE_BYTES)] if len(raw) > INLINE_INPUT_MAX else [])
    head = [ln[:240] for ln in raw[:INLINE_INPUT_MAX].decode("utf-8", errors="replace").splitlines()[:12]]
    return {"ptr_id": f"sha256:{sha}", "sha256": sha, "role": role, "byte_len": len(raw), "line_count": raw.count(b"\n") + (1 if raw and not raw.endswith(b"\n") else 0), "head_lines": head, "sections": secs, "facts_extract": head if facts_extract is None else facts_extract}
def _merge_tool_fragments(acc: dict, frags) -> None:
    """Fold one stream frame's tool_calls deltas into acc, keyed by stream index so fragments join into one call."""
    if not isinstance(frags, list): return
    for f in frags:
        if not isinstance(f, dict): continue
        fn = f.get("function") if isinstance(f.get("function"), dict) else f
        key = ("i", f["index"]) if isinstance(f.get("index"), int) else ("n", len(acc))
        slot = acc.setdefault(key, {"id": None, "name": None, "arguments": None})
        if f.get("id"): slot["id"] = f["id"]
        if fn.get("name"): slot["name"] = fn["name"]
        a = fn.get("arguments")
        if isinstance(a, str): slot["arguments"] = (slot["arguments"] if isinstance(slot["arguments"], str) else "") + a
        elif isinstance(a, dict): slot["arguments"] = a
def _assembled_calls(acc: dict) -> list:
    """Complete calls from merged fragments; empty or missing arguments become {} so the tool reports a structured error."""
    return [{"id": s["id"], "type": "function", "function": {"name": s["name"] or "", "arguments": s["arguments"] if s["arguments"] not in (None, "") else {}}} for s in acc.values()]
class _minimal_cas:
    def __init__(self, root=None, env=None):
        e = os.environ if env is None else env
        self.root = Path(root or e.get("AESOP_CAS_ROOT") or (Path(e.get("HOME") or e.get("USERPROFILE") or os.path.expanduser("~")) / ".aesop" / "state" / "cas"))
    def _atomic_write(self, path: Path, data: bytes) -> None:
        tmp = path.parent / f".{os.getpid()}-{secrets.token_hex(8)}.tmp"
        try:
            with open(tmp, "xb") as fh: fh.write(data); fh.flush(); os.fsync(fh.fileno())
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)
    def put(self, data, *, role="blob", facts_extract=None) -> dict:
        raw = data.encode("utf-8") if isinstance(data, str) else bytes(data); sha = hashlib.sha256(raw).hexdigest()
        bp, ep = self.root / "blobs" / sha[:2] / sha, self.root / "envelopes" / sha[:2] / sha
        _refuse_symlinks(self.root, self.root / "blobs", self.root / "envelopes", bp.parent, ep.parent, bp, ep)
        bp.parent.mkdir(parents=True, exist_ok=True); ep.parent.mkdir(parents=True, exist_ok=True)
        self._atomic_write(bp, raw)
        env_obj = _envelope_from_bytes(raw, sha, role, facts_extract)
        self._atomic_write(ep, json.dumps(env_obj, ensure_ascii=False).encode("utf-8")); return env_obj
    def get_bytes(self, ptr_id) -> bytes:
        sha = _clean_sha(ptr_id); raw = (self.root / "blobs" / sha[:2] / sha).read_bytes()
        if hashlib.sha256(raw).hexdigest() != sha: raise ValueError(f"CAS sha256 mismatch for {ptr_id}")
        return raw
    def get_text(self, ptr_id) -> str: return self.get_bytes(ptr_id).decode("utf-8", errors="replace")
    def get_envelope(self, ptr_id) -> dict:
        # The blob is verified first; a cached envelope is returned only if it matches the envelope derived from those bytes.
        sha = _clean_sha(ptr_id); raw = self.get_bytes(ptr_id); ep = self.root / "envelopes" / sha[:2] / sha
        derived, cached = _envelope_from_bytes(raw, sha), None
        if ep.is_file():
            try: cached = json.loads(ep.read_text(encoding="utf-8"))
            except ValueError: cached = None
        same = lambda o: {k: v for k, v in o.items() if k != "role"} == {k: v for k, v in derived.items() if k != "role"}
        return cached if isinstance(cached, dict) and same(cached) else derived
def get_cas(cas=None, env=None):
    if cas is not None and all(hasattr(cas, m) for m in ("put", "get_bytes", "get_envelope")): return cas
    local, t = _minimal_cas(cas if isinstance(cas, (str, Path)) else None, env=env), (cas if (cas is not None and not isinstance(cas, (str, Path))) else _cas_mod)
    t = t.CasStore(local.root) if hasattr(t, "CasStore") else t
    return t if (t is not None and all(hasattr(t, m) for m in ("put", "get_bytes", "get_envelope"))) else local
def build_pointer_messages(ptr_ledger, current_ptr, env=None) -> list:
    cas = get_cas(env=env)
    if isinstance(current_ptr, dict) and "ptr_id" in current_ptr: cur = cas.get_envelope(current_ptr["ptr_id"])
    elif isinstance(current_ptr, str) and (current_ptr.startswith("sha256:") or _pointer_sha(current_ptr)): cur = cas.get_envelope(current_ptr)
    else: cur = cas.put(str(current_ptr), role="user")
    graph = [f"T{i}: in={t.get('input_ptr') or t.get('ptr_id')}({t.get('input_bytes') or t.get('byte_len', 0)}B) out={t.get('output_ptr', '')}({t.get('output_bytes', 0)}B)" for i, t in enumerate(ptr_ledger or ())]
    kept, used = [], 0
    for line in reversed(graph):  # newest turns survive; the ledger gets a bounded share of the prompt budget
        if used + len(line) + 1 > LEDGER_CHAR_BUDGET: break
        kept.append(line); used += len(line) + 1
    kept.reverse(); omitted = len(graph) - len(kept)
    ledger_txt = (f"({omitted} earlier turns omitted)\n" if omitted else "") + ("\n".join(kept) or "(none)")
    msgs = [{"role": "system", "content": "Pointer mode (16k ctx). Page >4096B inputs via ptr_inspect/ptr_slice/ptr_search/dispatch_intent; cite only read slices.\nLedger:\n" + ledger_txt}]
    for t in list(ptr_ledger or ())[-4:]:
        ib, ob = int(t.get("input_bytes") or t.get("byte_len") or 0), int(t.get("output_bytes") or 0)
        if ib + ob <= INLINE_SHORT_MAX and (ut := t.get("user_text") or (cas.get_text(t["input_ptr"]) if t.get("input_ptr") and ib <= INLINE_SHORT_MAX else "")):
            at = t.get("assistant_text") or (cas.get_text(t["output_ptr"]) if t.get("output_ptr") and ob <= INLINE_SHORT_MAX else "")
            msgs.extend([{"role": "user", "content": ut}] + ([{"role": "assistant", "content": at}] if at else []))
    u_body = cas.get_text(cur["ptr_id"]) if int(cur.get("byte_len", 0)) <= INLINE_INPUT_MAX else ("INPUT_ENVELOPE:\n" + json.dumps({"ptr_id": cur["ptr_id"], "byte_len": cur["byte_len"], "line_count": cur.get("line_count", 0), "sections": cur.get("sections", [])[:12], "head_lines": cur.get("head_lines", [])[:12]}, ensure_ascii=False))
    msgs.append({"role": "user", "content": u_body})
    while sum(len(m["content"]) for m in msgs) > PROMPT_CHAR_BUDGET and len(msgs) > 2: msgs.pop(1)
    return msgs
def execute_ptr_tool(call: dict, cas, read_provenance, env=None) -> dict:
    store, fn = get_cas(cas, env=env), (call.get("function") if isinstance(call.get("function"), dict) else call)
    name, raw_args = str(fn.get("name") or call.get("tool") or ""), fn.get("arguments", call.get("args", {}))
    args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args or {})
    pid = str(args.get("ptr_id") or args.get("input_ptr") or args.get("ptr") or "")
    if name == "ptr_inspect":
        e = store.get_envelope(pid); return {"ok": True, "ptr_id": pid or e["ptr_id"], "sha256": e["sha256"], "byte_len": e["byte_len"], "line_count": e.get("line_count", 0), "sections": e.get("sections", []), "head_lines": e.get("head_lines", [])}
    if name == "ptr_slice":
        field = str(args.get("field") or "blob")
        raw = store.get_bytes(pid) if field in ("blob", "body", "content", "raw", "text") else json.dumps(store.get_envelope(pid).get(field, ""), ensure_ascii=False).encode("utf-8")
        s = max(0, min(int(args.get("start") or 0), len(raw)))
        e_pos = max(s, min(int(args["end"]) if args.get("end") is not None else s + int(args.get("length") or MAX_SLICE_BYTES), s + MAX_SLICE_BYTES, len(raw)))
        read_provenance.append((pid, field, s, e_pos)) if isinstance(read_provenance, list) else read_provenance.add((pid, field, s, e_pos))
        return {"ok": True, "ptr_id": pid, "field": field, "start": s, "end": e_pos, "byte_len": len(raw), "has_more": e_pos < len(raw), "text": raw[s:e_pos].decode("utf-8", errors="replace")}
    if name == "ptr_search":
        q, raw = str(args.get("query") or args.get("pattern") or ""), store.get_bytes(pid); qb, hits, pos = q.encode("utf-8"), [], 0
        cap, used = min(max(1, int(args.get("max_hits") or MAX_SEARCH_HITS)), MAX_SEARCH_HITS), len(qb)  # caller cannot raise the fixed cap
        while qb and len(hits) < cap and (at := raw.find(qb, pos)) >= 0:
            pv = raw[max(0, at - 32):min(len(raw), at + len(qb) + 64)].decode("utf-8", errors="replace")
            if used + len(pv.encode("utf-8")) > MAX_SLICE_BYTES: break  # serialized result stays under one slice
            used += len(pv.encode("utf-8")); hits.append({"start": at, "end": at + len(qb), "preview": pv}); pos = at + max(1, len(qb))
        return {"ok": True, "ptr_id": pid, "query": q, "matches": hits}
    if name == "dispatch_intent":
        store.get_bytes(pid); return {"intent": "dispatch", "target": str(args.get("target") or "worker"), "input_ptr": pid}
    return {"ok": False, "error": f"unknown tool: {name}"}
def _call_args(av) -> dict:
    """Tool arguments as a dict; malformed or non-object arguments become {} so the tool reports a structured error."""
    if isinstance(av, str):
        try: av = json.loads(av) if av.strip() else {}
        except ValueError: return {}
    return dict(av) if isinstance(av, dict) else {}
def _run_tool(call: dict, store, prov, env) -> dict:
    """Run one pointer tool; a failed lookup becomes a structured tool result the model sees, not an aborted turn."""
    try: return execute_ptr_tool(call, store, prov, env=env)
    except (OSError, ValueError, KeyError, TypeError) as exc: return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
def _extract_calls(tool_calls: list, content: str) -> list:
    if tool_calls: return tool_calls
    if not (txt := (re.sub(r"^```[a-zA-Z]*\s*|\s*```$", "", content.strip()).strip() if content.strip().startswith("```") else content.strip())).startswith("{"): return []
    try: obj = json.loads(txt)
    except ValueError: return []
    return obj["tool_calls"] if isinstance(obj.get("tool_calls"), list) else ([{"function": {"name": obj["name"], "arguments": obj.get("arguments", obj.get("args", {}))}}] if obj.get("name") in {"ptr_inspect", "ptr_slice", "ptr_search", "dispatch_intent"} else [])
def _is_local_endpoint(entry: dict, base: str) -> bool:
    raw = entry.get("raw") or {}
    if raw.get("is_local") is True or is_ollama(entry) or is_ollama_base_url(base): return True
    host = (urlsplit(base).hostname or "").strip().lower().rstrip(".")
    return host in {"127.0.0.1", "localhost", "::1", "0.0.0.0"} or host.startswith("127.")
def _read_response_bounded(resp, conn, deadline: float, max_bytes: int, cancel: CancelToken) -> bytes:
    chunks, total = [], 0
    while True:
        if cancel.cancelled: return b""
        rem = deadline - time.monotonic()
        if rem <= 0:
            conn.close()
            raise TimeoutError("response deadline exceeded")
        sock = getattr(conn, "sock", None)
        if sock is not None:
            try: sock.settimeout(max(0.01, rem))
            except OSError: pass
        try:
            chunk = resp.read(8192)
            legacy = False
        except TypeError:
            chunk = resp.read()
            legacy = True
        if not chunk: break
        total += len(chunk)
        if total > max_bytes:
            conn.close()
            raise TurnFailure("bad-response", f"response exceeded {max_bytes} bytes")
        chunks.append(chunk)
        if legacy: break
    return b"".join(chunks)
def run_pointer_turn(entry: dict, model: str, messages: list, *, cas=None, env=None, cancel=None, on_delta=None, notify=None, connect=None, read_provenance=None) -> PointerTurnResult:
    env, notify, cancel = (os.environ if env is None else env), (notify or (lambda t: None)), (cancel or CancelToken())
    prov, store, pid_name, raw, started = (read_provenance if read_provenance is not None else []), get_cas(cas, env=env), entry["id"], entry["raw"], time.monotonic()
    if (reason := refusal_for(entry, model)):
        line = f"error: {pid_name}: refused: {reason}"; notify(line); return PointerTurnResult(False, "", pid_name, model, exit_code_for("refused"), 0, line, False, None, (), True, "refused")
    base = str(raw.get("base_url") or "").rstrip("/"); native = is_ollama(entry) or is_ollama_base_url(base)
    endpoint = (re.sub(r"/v1$", "", base) + "/api/chat") if native else (base + "/chat/completions")
    key_env = raw.get("api_key_env")
    send_key = (not _is_local_endpoint(entry, base)) and isinstance(key_env, str) and bool(env.get(key_env))
    headers = {"content-type": "application/json", "accept": "application/x-ndjson" if native else "application/json", **({"authorization": f"Bearer {env[key_env]}"} if send_key else {})}
    convo, dispatches, last_usage, timeout_ms, parts = list(messages), [], None, (_positive_number(raw.get("timeout_ms")) or DEFAULT_TIMEOUT_MS), urlsplit(endpoint)
    for rnd in range(MAX_TOOL_ROUNDS + 1):
        tools_part = PTR_TOOLS if rnd < MAX_TOOL_ROUNDS else None
        est_tokens = math.ceil((sum(len(json.dumps(m, ensure_ascii=False)) for m in convo) + (len(json.dumps(tools_part, ensure_ascii=False)) if tools_part else 0)) / DENSE_CHARS_PER_TOKEN)
        if native and est_tokens > POINTER_STICKY_CTX:
            line = f"error: {pid_name}: window: {refusal_reason(est_tokens, POINTER_STICKY_CTX)}"; notify(line)
            return PointerTurnResult(False, "", pid_name, model, EXIT_PROVIDER, int((time.monotonic() - started) * 1000), line, False, last_usage, tuple(dispatches), True, "window")
        payload = {"model": model, "stream": True, "messages": convo, **({"options": {"num_ctx": POINTER_STICKY_CTX}} if native else {}), **({"tools": PTR_TOOLS} if rnd < MAX_TOOL_ROUNDS else {})}
        deadline = time.monotonic() + float(timeout_ms) / 1000.0
        body, conn, failure, refused_here, content, acc = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"), (connect or _default_connect)(parts.scheme, parts.hostname, parts.port, float(timeout_ms) / 1000.0), None, False, "", {}
        try:
            conn.connect(); (cancel.bind(conn.sock) if getattr(conn, "sock", None) is not None else None); conn.putrequest("POST", parts.path or "/", skip_accept_encoding=True)
            for k, v in {**headers, "content-length": str(len(body))}.items(): conn.putheader(k, v)
            conn.endheaders(body); resp = conn.getresponse(); raw_resp = _read_response_bounded(resp, conn, deadline, MAX_RESPONSE_BYTES, cancel)
            if resp.status < 200 or resp.status >= 300: failure = status_failure(resp.status, "" if 300 <= resp.status < 400 else provider_message(raw_resp.decode("utf-8", errors="replace")))
            else:
                stream_failure, completed = None, False
                for ln in codecs.decode(raw_resp, "utf-8", errors="replace").splitlines():
                    if not (s := (ln.strip()[5:].strip() if ln.strip().startswith("data:") else ln.strip())).startswith("{"): continue
                    obj = json.loads(s)
                    if obj.get("error") is not None: stream_failure = TurnFailure("provider", f"stream error: {str(obj['error'])[:240]}"); break
                    msg = obj.get("message") or ((obj.get("choices") or [{}])[0].get("delta") or (obj.get("choices") or [{}])[0].get("message") or {})
                    content += msg["content"] if isinstance(msg.get("content"), str) else ""; _merge_tool_fragments(acc, msg.get("tool_calls"))
                    pcount = obj.get("prompt_eval_count")
                    if pcount is None and isinstance(obj.get("usage"), dict): pcount = obj["usage"].get("prompt_tokens")
                    if isinstance(obj.get("usage"), dict): last_usage = obj["usage"]
                    elif obj.get("done") is True and isinstance(obj.get("prompt_eval_count"), int): last_usage = {"prompt_tokens": obj["prompt_eval_count"], "completion_tokens": int(obj.get("eval_count") or 0)}
                    if (native or obj.get("prompt_eval_count") is not None) and (wr := reported_window_refusal(pcount, POINTER_STICKY_CTX)):
                        stream_failure, refused_here = TurnFailure("window", wr), True; break
                    completed = completed or obj.get("done") is True or any(isinstance(ch, dict) and ch.get("finish_reason") for ch in (obj.get("choices") or []))
                failure = stream_failure or (None if completed else TurnFailure("provider", "stream ended before a completion frame"))
        except TurnFailure as exc: failure = exc
        except (OSError, http.client.HTTPException, ValueError) as exc: failure = _timeout_failure(timeout_ms) if _is_timeout(exc) else _connect_failure(pid_name, base, exc)
        finally:
            cancel.unbind(); conn.close()
        if cancel.cancelled or failure is not None:
            line = f"cancelled: {pid_name} request aborted" if cancel.cancelled else f"error: {pid_name}: {failure.cls}: {failure.reason}"; notify(line)
            return PointerTurnResult(False, "", pid_name, model, EXIT_CANCELLED if cancel.cancelled else exit_code_for(failure.cls), int((time.monotonic() - started) * 1000), line, cancel.cancelled, last_usage, tuple(dispatches), refused_here, "cancelled" if cancel.cancelled else failure.cls)
        raw_calls = _assembled_calls(acc)
        if not (calls := _extract_calls(raw_calls, content)):
            if content and on_delta: on_delta(content)
            return PointerTurnResult(True, content, pid_name, model, EXIT_OK, int((time.monotonic() - started) * 1000), None, False, last_usage, tuple(dispatches), False, None)
        if rnd >= MAX_TOOL_ROUNDS:  # the model still asked for a tool on the no-tools round: never report that as a final answer
            return PointerTurnResult(False, "", pid_name, model, EXIT_PROVIDER, int((time.monotonic() - started) * 1000), "max tool rounds exceeded", False, last_usage, tuple(dispatches), False, "provider")
        parsed = []
        for i, c in enumerate(calls):
            if not isinstance(c, dict): continue
            fn = c.get("function") if isinstance(c.get("function"), dict) else c
            parsed.append((c.get("id") or f"call_{rnd}_{i}", str(fn.get("name") or "ptr_slice"), _call_args(fn.get("arguments", {}))))
        norm = [{"id": cid, "type": "function", "function": {"name": name, "arguments": ao if native else json.dumps(ao, ensure_ascii=False)}} for cid, name, ao in parsed]
        convo.append({"role": "assistant", "content": content if raw_calls else "", "tool_calls": norm})
        for cid, name, ao in parsed:
            out = _run_tool({"function": {"name": name, "arguments": ao}}, store, prov, env); (dispatches.append(out) if out.get("intent") == "dispatch" else None)
            convo.append({"role": "tool", "name": name, "tool_call_id": cid, "content": json.dumps(out, ensure_ascii=False)})
    return PointerTurnResult(False, "", pid_name, model, EXIT_PROVIDER, int((time.monotonic() - started) * 1000), "max tool rounds exceeded")
