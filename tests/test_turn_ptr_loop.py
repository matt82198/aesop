#!/usr/bin/env python3
"""Tests for driver/turn_ptr_loop.py and pointer-mode serve wiring."""
import io, json, os, socket, sys, tempfile, threading, unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
REPO = Path(__file__).resolve().parent.parent
for _p in (REPO, REPO / "driver", REPO / "tests"):
    if str(_p) not in sys.path: sys.path.insert(0, str(_p))
import turn as turn_cli  # noqa: E402
import turn_backend, turn_frames, turn_ptr_loop  # noqa: E402
def _symlinks_supported() -> bool:
    """True when this platform lets the test process create symlinks (Windows often does not)."""
    with tempfile.TemporaryDirectory() as d:
        try: os.symlink(d, os.path.join(d, "probe_link")); return True
        except (OSError, NotImplementedError): return False
class _LoopbackOllama:
    def __init__(self, post_fn, ps_models=()):
        self.posts, self._post_fn, self._ps, self.connect = [], post_fn, list(ps_models), None
        srv = self
        class H(BaseHTTPRequestHandler):
            def log_message(self, *a): pass
            def _s(self, m, b): c, ct, raw = srv.dispatch(m, self.path, b, {k.lower(): v for k, v in self.headers.items()}); self.send_response(c); self.send_header("content-type", ct); self.send_header("content-length", str(len(raw))); self.end_headers(); self.wfile.write(raw)
            def do_GET(self): self._s("GET", b"")
            def do_POST(self): self._s("POST", self.rfile.read(int(self.headers.get("content-length") or 0)))
        self._h = ThreadingHTTPServer(("127.0.0.1", 0), H); self.origin, self._t = f"http://127.0.0.1:{self._h.server_address[1]}", threading.Thread(target=self._h.serve_forever, daemon=True)
    def dispatch(self, method, path, raw, headers=None):
        if method == "GET" and path == "/api/ps": return 200, "application/json", json.dumps({"models": self._ps}).encode("utf-8")
        body = json.loads(raw.decode("utf-8")) if raw else {}; self.posts.append({"url": path, "headers": dict(headers or {}), "body": body}); res = self._post_fn(body, len(self.posts))
        return (200, "application/x-ndjson", "".join(json.dumps(f) + "\n" for f in res).encode("utf-8")) if isinstance(res, list) else (200, "application/json", json.dumps(res).encode("utf-8"))
    def __enter__(self):
        self._t.start()
        try:
            with socket.create_connection(("127.0.0.1", self._h.server_address[1]), 0.2): pass
        except PermissionError:
            srv = self
            class _C:
                sock = None
                connect = close = lambda self, *a, **kw: None
                def putrequest(self, m, p, **kw): self._m, self._p, self._h = m, p, {}
                def putheader(self, k, v): self._h[str(k).lower()] = str(v)
                def endheaders(self, b=b""): self._b = b or b""
                def request(self, m, p, body=None, headers=None): self._m, self._p, self._b, self._h = m, p, body or b"", {str(k).lower(): str(v) for k, v in (headers or {}).items()}
                def getresponse(self):
                    c, _, out = srv.dispatch(self._m, self._p, self._b, getattr(self, "_h", {}))
                    pos = [0]
                    def _read(n=-1):
                        if n is None or n < 0: data = out[pos[0]:]; pos[0] = len(out); return data
                        data = out[pos[0]:pos[0] + n]; pos[0] += len(data); return data
                    return type("R", (), {"status": c, "read": _read})()
            self.connect = lambda *a: _C()
        return self
    def __exit__(self, *exc): self._h.shutdown(); self._h.server_close(); self._t.join(5)
class TurnPtrLoopTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(); self.addCleanup(self._tmp.cleanup)
        self.env = {"AESOP_CAS_ROOT": str(Path(self._tmp.name) / "cas"), "AESOP_ACTIVITY_FEED": str(Path(self._tmp.name) / "feed.jsonl")}
        orig = {k: os.environ.get(k) for k in self.env}; os.environ.update(self.env)
        self.addCleanup(lambda: [os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v) for k, v in orig.items()])
    def test_cas_integrity_and_50_turn_pointer_budget_zero_drops(self):
        cas, ledger = turn_ptr_loop.get_cas(env=self.env), []
        for i in range(50):
            txt = f"short turn {i}" if i >= 46 else (f"turn-{i} " + ("x" * 6000)); in_e, out_e = cas.put(txt, role="user"), cas.put(f"reply {i}", role="assistant")
            ledger.append({"turn": i, "input_ptr": in_e["ptr_id"], "output_ptr": out_e["ptr_id"], "input_bytes": in_e["byte_len"], "output_bytes": out_e["byte_len"], "user_text": txt if i >= 46 else "", "assistant_text": f"reply {i}"})
        cur = cas.put("HEAD_MARKER\n## Section A\n" + ("y" * 50000), role="user"); msgs = turn_ptr_loop.build_pointer_messages(ledger, cur, env=self.env)
        self.assertLess(sum(len(m["content"]) for m in msgs), 36000); [self.assertIn(item["input_ptr"], msgs[0]["content"]) for item in ledger]
        self.assertIn("short turn 49", "\n".join(m["content"] for m in msgs)); self.assertLess(len(msgs[-1]["content"]), 4096); self.assertIn(cur["ptr_id"], msgs[-1]["content"])
        bad = cas.put("tamper-me"); (Path(self.env["AESOP_CAS_ROOT"]) / "blobs" / bad["sha256"][:2] / bad["sha256"]).write_bytes(b"corrupted")
        with self.assertRaises(ValueError): cas.get_bytes(bad["ptr_id"])
    def test_multi_round_ptr_slice_over_50kb_and_dispatch_intent(self):
        cas = turn_ptr_loop.get_cas(env=self.env); log = ("header line\n" * 800) + ("z" * 32000) + "CRITICAL_TOKEN=778899 commit=a1b2c3d4\n" + ("w" * 10000); cur = cas.put(log, role="user"); pid = cur["ptr_id"]
        def steps(b, n):
            if n == 1: return [{"message": {"role": "assistant", "content": "", "tool_calls": [{"function": {"name": "ptr_search", "arguments": {"ptr_id": pid, "query": "CRITICAL_TOKEN"}}}]}, "done": True}]
            if n == 2: return [{"message": {"role": "assistant", "content": json.dumps({"name": "ptr_slice", "arguments": {"ptr_id": pid, "field": "blob", "start": json.loads(b["messages"][-1]["content"])["matches"][0]["start"], "end": 99999}})}, "done": True}]
            if n == 3: return [{"message": {"role": "assistant", "content": "", "tool_calls": [{"function": {"name": "dispatch_intent", "arguments": {"target": "codex", "input_ptr": pid}}}]}, "done": True}]
            return [{"message": {"role": "assistant", "content": "SUMMARY: 778899 in a1b2c3d4"}, "done": True, "prompt_eval_count": 50, "eval_count": 8}]
        with _LoopbackOllama(steps) as srv:
            prov, entry = [], {"id": "ollama", "raw": {"type": "ollama", "base_url": srv.origin, "models": "any", "is_local": True}}
            res = turn_ptr_loop.run_pointer_turn(entry, "qwen3-coder:30b", turn_ptr_loop.build_pointer_messages([], cur, env=self.env), cas=cas, env=self.env, connect=srv.connect, read_provenance=prov)
            self.assertTrue(res.ok); self.assertEqual([p["body"]["options"]["num_ctx"] for p in srv.posts], [16384] * 4)
            self.assertEqual((len(prov), prov[0][0], prov[0][1], prov[0][3] - prov[0][2]), (1, pid, "blob", 4096))
            self.assertEqual(res.dispatches, ({"intent": "dispatch", "target": "codex", "input_ptr": pid},)); self.assertEqual(cas.get_text(pid), log)
    def test_serve_pointer_mode_receipt_done_and_digest_return(self):
        cas = turn_ptr_loop.get_cas(env=self.env); ret = cas.put("BUILD_HEAD_OK\ndetail line\n", role="assistant")
        with _LoopbackOllama(lambda b, n: [{"message": {"role": "assistant", "content": "pong"}, "done": True}]) as srv:
            reqs, out = [{"op": "turn", "id": 1, "line": "ping", "pointer_mode": True}, {"op": "digest_return", "id": 2, "output_ptr": ret["ptr_id"], "direct": True}, {"op": "shutdown"}], io.BytesIO()
            self.assertEqual(turn_cli.main(["--serve", "--base-url", srv.origin, "--model", "ollama/qwen3-coder:30b"], stdin=io.BytesIO("".join(json.dumps(r) + "\n" for r in reqs).encode("utf-8")), stdout=out, stderr=io.StringIO(), connect=srv.connect), 0)
            frames = [f for f in turn_frames.decode_stream(out.getvalue()) if f["kind"] == "frame"]
            kinds = [(f["channel"], json.loads(f["payload"]).get("type") if f["channel"] == "control" else "delta") for f in frames]
            self.assertLess(kinds.index(("control", "receipt")), kinds.index(("data", "delta")))
            ctrl = [json.loads(f["payload"]) for f in frames if f["channel"] == "control"]
            self.assertEqual(next(c for c in ctrl if c["type"] == "receipt")["input_ptr"], next(c for c in ctrl if c["type"] == "done" and c["id"] == 1)["input_ptr"])
            self.assertEqual(cas.get_text(next(c for c in ctrl if c["type"] == "done" and c["id"] == 1)["output_ptr"]), "pong")
            self.assertIn("MODEL_UNAVAILABLE: Qwen digest omitted", next(c for c in ctrl if c["type"] == "done" and c["id"] == 2)["text"])
    def _native_entry(self, srv):
        return {"id": "ollama", "raw": {"type": "ollama", "base_url": srv.origin, "models": "any", "is_local": True}}
    def _openai_entry(self, srv):
        return {"id": "openai", "raw": {"type": "openai_compatible", "base_url": srv.origin + "/v1", "models": "any", "is_local": True}}
    def test_openai_compatible_complete_tool_call_does_not_name_error(self):
        # Finding turn_ptr_loop.py:129 - json.dumps(ao) read before assignment when native is false.
        cas = turn_ptr_loop.get_cas(env=self.env); cur = cas.put("x" * 9000, role="user"); pid = cur["ptr_id"]
        def steps(b, n):
            if n == 1: return [{"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "c1", "type": "function", "function": {"name": "ptr_inspect", "arguments": json.dumps({"ptr_id": pid})}}]}, "finish_reason": "tool_calls"}]}]
            return [{"choices": [{"delta": {"content": "final answer"}, "finish_reason": "stop"}]}]
        with _LoopbackOllama(steps) as srv:
            res = turn_ptr_loop.run_pointer_turn(self._openai_entry(srv), "qwen3-coder", turn_ptr_loop.build_pointer_messages([], cur, env=self.env), cas=cas, env=self.env, connect=srv.connect)
            self.assertTrue(res.ok, res.error); self.assertEqual(res.text, "final answer"); self.assertEqual(len(srv.posts), 2)
            asst, tool = srv.posts[1]["body"]["messages"][-2], srv.posts[1]["body"]["messages"][-1]
            self.assertIsInstance(asst["tool_calls"][0]["function"]["arguments"], str)
            self.assertEqual(tool["role"], "tool"); self.assertEqual(json.loads(tool["content"])["ptr_id"], pid)
    def test_stream_error_frame_is_a_failure_not_exit_ok(self):
        # Finding turn_ptr_loop.py:128 - an HTTP 200 stream carrying an error object returned EXIT_OK.
        cas = turn_ptr_loop.get_cas(env=self.env); cur = cas.put("hello", role="user")
        with _LoopbackOllama(lambda b, n: [{"error": "model runner crashed"}]) as srv:
            res = turn_ptr_loop.run_pointer_turn(self._native_entry(srv), "qwen3-coder:30b", turn_ptr_loop.build_pointer_messages([], cur, env=self.env), cas=cas, env=self.env, connect=srv.connect)
            self.assertFalse(res.ok); self.assertNotEqual(res.exit_code, turn_backend.EXIT_OK); self.assertIn("model runner crashed", res.error)
    def test_truncated_native_stream_without_done_is_a_failure(self):
        # Finding turn_ptr_loop.py:128 - a stream that ends after a partial content frame returned that text as complete.
        cas = turn_ptr_loop.get_cas(env=self.env); cur = cas.put("hello", role="user")
        with _LoopbackOllama(lambda b, n: [{"message": {"role": "assistant", "content": "partial"}, "done": False}]) as srv:
            res = turn_ptr_loop.run_pointer_turn(self._native_entry(srv), "qwen3-coder:30b", turn_ptr_loop.build_pointer_messages([], cur, env=self.env), cas=cas, env=self.env, connect=srv.connect)
            self.assertFalse(res.ok); self.assertNotEqual(res.exit_code, turn_backend.EXIT_OK); self.assertNotEqual(res.text, "partial")
    def test_truncated_openai_stream_without_finish_reason_is_a_failure(self):
        # Finding turn_ptr_loop.py:128 - OpenAI-compatible stream with no finish_reason must not count as complete.
        cas = turn_ptr_loop.get_cas(env=self.env); cur = cas.put("hello", role="user")
        with _LoopbackOllama(lambda b, n: [{"choices": [{"delta": {"content": "partial"}, "finish_reason": None}]}]) as srv:
            res = turn_ptr_loop.run_pointer_turn(self._openai_entry(srv), "qwen3-coder", turn_ptr_loop.build_pointer_messages([], cur, env=self.env), cas=cas, env=self.env, connect=srv.connect)
            self.assertFalse(res.ok); self.assertNotEqual(res.exit_code, turn_backend.EXIT_OK)
    def test_tool_request_at_round_limit_is_failure_not_final_answer(self):
        # Finding turn_ptr_loop.py:126 - calls forced to [] on the last round, so an outstanding tool request returned EXIT_OK.
        cas = turn_ptr_loop.get_cas(env=self.env); cur = cas.put("x" * 9000, role="user"); pid = cur["ptr_id"]
        steps = lambda b, n: [{"message": {"role": "assistant", "content": "", "tool_calls": [{"function": {"name": "ptr_inspect", "arguments": {"ptr_id": pid}}}]}, "done": True}]
        with _LoopbackOllama(steps) as srv:
            res = turn_ptr_loop.run_pointer_turn(self._native_entry(srv), "qwen3-coder:30b", turn_ptr_loop.build_pointer_messages([], cur, env=self.env), cas=cas, env=self.env, connect=srv.connect)
            self.assertFalse(res.ok); self.assertEqual(res.exit_code, turn_backend.EXIT_PROVIDER); self.assertEqual(res.error, "max tool rounds exceeded")
            self.assertEqual(len(srv.posts), turn_ptr_loop.MAX_TOOL_ROUNDS + 1)
    def test_unresolved_tool_pointer_returns_structured_tool_error(self):
        # Finding turn_ptr_loop.py:132 - a valid-format digest with no stored blob raised out of run_pointer_turn.
        cas = turn_ptr_loop.get_cas(env=self.env); cur = cas.put("x" * 9000, role="user"); missing = "a" * 64
        def steps(b, n):
            if n == 1: return [{"message": {"role": "assistant", "content": "", "tool_calls": [{"function": {"name": "ptr_slice", "arguments": {"ptr_id": missing, "field": "blob"}}}]}, "done": True}]
            return [{"message": {"role": "assistant", "content": "recovered"}, "done": True}]
        with _LoopbackOllama(steps) as srv:
            res = turn_ptr_loop.run_pointer_turn(self._native_entry(srv), "qwen3-coder:30b", turn_ptr_loop.build_pointer_messages([], cur, env=self.env), cas=cas, env=self.env, connect=srv.connect)
            self.assertTrue(res.ok, res.error); self.assertEqual(res.text, "recovered")
            tool = srv.posts[1]["body"]["messages"][-1]; self.assertEqual(tool["role"], "tool"); self.assertFalse(json.loads(tool["content"])["ok"])
    def test_fragmented_openai_tool_call_is_assembled_into_one_call(self):
        # Finding turn_ptr_loop.py:118 - fragments sharing one index were kept as separate calls.
        cas = turn_ptr_loop.get_cas(env=self.env); cur = cas.put("x" * 9000, role="user"); pid = cur["ptr_id"]
        def steps(b, n):
            if n == 1: return [
                {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "c1", "type": "function", "function": {"name": "ptr_inspect", "arguments": '{"ptr_id": '}}]}, "finish_reason": None}]},
                {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": json.dumps(pid) + "}"}}]}, "finish_reason": "tool_calls"}]}]
            return [{"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]}]
        with _LoopbackOllama(steps) as srv:
            res = turn_ptr_loop.run_pointer_turn(self._openai_entry(srv), "qwen3-coder", turn_ptr_loop.build_pointer_messages([], cur, env=self.env), cas=cas, env=self.env, connect=srv.connect)
            self.assertTrue(res.ok, res.error)
            asst = srv.posts[1]["body"]["messages"][-2]; self.assertEqual(len(asst["tool_calls"]), 1)
            self.assertEqual(asst["tool_calls"][0]["function"]["name"], "ptr_inspect"); self.assertEqual(json.loads(asst["tool_calls"][0]["function"]["arguments"]), {"ptr_id": pid})
            tools = [m for m in srv.posts[1]["body"]["messages"] if m["role"] == "tool"]; self.assertEqual(len(tools), 1); self.assertTrue(json.loads(tools[0]["content"])["ok"])
    def test_envelope_read_verifies_blob_and_rejects_stale_cache(self):
        # Finding turn_ptr_loop.py:49 - _minimal_cas.get_envelope trusted the cached envelope without checking its blob.
        store = turn_ptr_loop._minimal_cas(root=self.env["AESOP_CAS_ROOT"]); ptr = store.put("alpha\nbeta\n", role="user"); sha = ptr["sha256"]
        cache = Path(self.env["AESOP_CAS_ROOT"]) / "envelopes" / sha[:2] / sha
        cache.write_text(json.dumps({**ptr, "head_lines": ["STALE"]}), encoding="utf-8")
        self.assertNotIn("STALE", json.dumps(store.get_envelope(ptr["ptr_id"])))
        (Path(self.env["AESOP_CAS_ROOT"]) / "blobs" / sha[:2] / sha).unlink()
        with self.assertRaises((OSError, ValueError)): store.get_envelope(ptr["ptr_id"])
    def test_bare_sha_current_ptr_resolves_to_blob_not_literal_text(self):
        # Finding turn_ptr_loop.py:57 - a bare 64-hex pointer id was stored as user text (the digest itself).
        cas = turn_ptr_loop.get_cas(env=self.env); ptr = cas.put("the referenced input", role="user")
        msgs = turn_ptr_loop.build_pointer_messages([], ptr["sha256"], env=self.env)
        self.assertEqual(msgs[-1]["content"], "the referenced input")
    def test_long_ledger_is_bounded_under_prompt_budget(self):
        # Finding turn_ptr_loop.py:67 - all ledger lines lived in the first message and were never trimmed.
        cas = turn_ptr_loop.get_cas(env=self.env); cur = cas.put("current", role="user")
        ledger = [{"turn": i, "input_ptr": "sha256:" + f"{i:064x}", "output_ptr": "", "input_bytes": 5000, "output_bytes": 0} for i in range(2000)]
        msgs = turn_ptr_loop.build_pointer_messages(ledger, cur, env=self.env)
        self.assertLessEqual(sum(len(m["content"]) for m in msgs), turn_ptr_loop.PROMPT_CHAR_BUDGET); self.assertIn("T1999", msgs[0]["content"])
    def test_ptr_search_caps_hits_and_serialized_size(self):
        # Finding turn_ptr_loop.py:85 - a caller-supplied max_hits had no upper bound.
        cas = turn_ptr_loop.get_cas(env=self.env); ptr = cas.put("a" * 10000, role="user")
        res = turn_ptr_loop.execute_ptr_tool({"name": "ptr_search", "arguments": {"ptr_id": ptr["ptr_id"], "query": "a", "max_hits": 1000000}}, cas, [], env=self.env)
        self.assertLessEqual(len(res["matches"]), 10); self.assertLessEqual(len(json.dumps(res)), turn_ptr_loop.MAX_SLICE_BYTES)
    @unittest.skipUnless(_symlinks_supported(), "symlink creation needs privilege on this platform (runs on Ubuntu)")
    def test_fallback_cas_put_refuses_symlinked_blob_destination(self):
        # Finding turn_ptr_loop.py:32 - write_bytes followed a symlink and overwrote a file outside the CAS root.
        import hashlib
        root, outside = Path(self._tmp.name) / "fallback", Path(self._tmp.name) / "outside.txt"; outside.write_text("KEEP", encoding="utf-8")
        sha = hashlib.sha256(b"payload").hexdigest(); (root / "blobs" / sha[:2]).mkdir(parents=True); os.symlink(outside, root / "blobs" / sha[:2] / sha)
        with self.assertRaises(ValueError): turn_ptr_loop._minimal_cas(root=root).put(b"payload")
        self.assertEqual(outside.read_text(encoding="utf-8"), "KEEP")
    @unittest.skipUnless(_symlinks_supported(), "symlink creation needs privilege on this platform (runs on Ubuntu)")
    def test_fallback_cas_put_refuses_symlinked_shard_directory(self):
        # Finding turn_ptr_loop.py:32 - a symlinked shard directory redirects the blob write outside the root.
        import hashlib
        root, outside_dir = Path(self._tmp.name) / "fallback2", Path(self._tmp.name) / "outside_dir"; outside_dir.mkdir(); (root / "blobs").mkdir(parents=True)
        sha = hashlib.sha256(b"payload2").hexdigest(); os.symlink(outside_dir, root / "blobs" / sha[:2])
        with self.assertRaises(ValueError): turn_ptr_loop._minimal_cas(root=root).put(b"payload2")
        self.assertEqual(list(outside_dir.iterdir()), [])
    def _serve_control(self, srv, reqs) -> list:
        out = io.BytesIO(); turn_cli.main(["--serve", "--base-url", srv.origin, "--model", "ollama/qwen3-coder:30b"], stdin=io.BytesIO("".join(json.dumps(r) + "\n" for r in reqs).encode("utf-8")), stdout=out, stderr=io.StringIO(), connect=srv.connect)
        return [json.loads(f["payload"]) for f in turn_frames.decode_stream(out.getvalue()) if f["kind"] == "frame" and f["channel"] == "control"]
    def test_digest_request_model_runs_the_turn_gate_before_connecting(self):
        # Finding turn.py:430 - a digest request's model went to the summarizer without the gate normal turns apply.
        cas = turn_ptr_loop.get_cas(env=self.env); ret = cas.put("BUILD_HEAD_OK\n", role="assistant")
        with _LoopbackOllama(lambda b, n: [{"message": {"role": "assistant", "content": "x"}, "done": True}]) as srv:
            ctrl = self._serve_control(srv, [{"op": "digest_return", "id": 3, "output_ptr": ret["ptr_id"], "model": "claude-3-opus"}, {"op": "shutdown"}])
            done = next(c for c in ctrl if c["type"] == "done" and c["id"] == 3)
            self.assertFalse(done["ok"]); self.assertTrue(done.get("refused")); self.assertIn("Claude", done["error"])
            self.assertEqual(srv.posts, [])
    def test_pointer_mode_refuses_system_plus_user_before_receipt(self):
        # Finding turn_engine.py:234 - pointer mode pinned only the last preset message, so the system message never reached the model.
        with _LoopbackOllama(lambda b, n: [{"message": {"role": "assistant", "content": "pong"}, "done": True}]) as srv:
            ctrl = self._serve_control(srv, [{"op": "turn", "id": 1, "prompt": "ping", "system": "SYSTEM_RULE_FRENCH", "pointer_mode": True}, {"op": "shutdown"}])
            self.assertFalse([c for c in ctrl if c["type"] == "receipt"])
            done = next(c for c in ctrl if c["type"] == "done" and c["id"] == 1); self.assertFalse(done["ok"])
            self.assertEqual(srv.posts, [])

    def test_p0_loopback_endpoint_never_sends_cloud_api_key(self):
        cas = turn_ptr_loop.get_cas(env=self.env); cur = cas.put("ping", role="user")
        env = {**self.env, "OPENAI_API_KEY": "dummy-test-api-token"}
        entry = {"id": "local-vllm", "raw": {"type": "openai_compatible", "base_url": None, "api_key_env": "OPENAI_API_KEY", "models": "any"}}
        with _LoopbackOllama(lambda b, n: [{"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]}]) as srv:
            entry["raw"]["base_url"] = srv.origin + "/v1"
            res = turn_ptr_loop.run_pointer_turn(entry, "qwen3-coder", turn_ptr_loop.build_pointer_messages([], cur, env=env), cas=cas, env=env, connect=srv.connect)
            self.assertTrue(res.ok, res.error)
            hdrs = srv.posts[0]["headers"]
            self.assertNotIn("dummy-test-api-token", json.dumps(hdrs))

    def test_tampered_facts_extract_and_dict_current_ptr_text_bypass_are_rejected(self):
        store = turn_ptr_loop._minimal_cas(root=self.env["AESOP_CAS_ROOT"])
        ptr = store.put("real verified input\n", role="user"); sha = ptr["sha256"]
        cache = Path(self.env["AESOP_CAS_ROOT"]) / "envelopes" / sha[:2] / sha
        cache.write_text(json.dumps({**ptr, "facts_extract": ["INJECTED_FAKE_FACT"]}), encoding="utf-8")
        env_read = store.get_envelope(ptr["ptr_id"])
        self.assertNotIn("INJECTED_FAKE_FACT", json.dumps(env_read["facts_extract"]))
        msgs = turn_ptr_loop.build_pointer_messages([], {**ptr, "text": "SPOOFED_USER_TEXT", "byte_len": 17}, env=self.env)
        self.assertEqual(msgs[-1]["content"], "real verified input\n")

    def test_non_ollama_url_without_v1_uses_openai_completions_not_api_chat(self):
        cas = turn_ptr_loop.get_cas(env=self.env); cur = cas.put("hello", role="user")
        entry = {"id": "custom_openai", "raw": {"type": "openai_compatible", "base_url": None, "is_local": False, "models": "any"}}
        with _LoopbackOllama(lambda b, n: [{"choices": [{"delta": {"content": "hi"}, "finish_reason": "stop"}]}]) as srv:
            entry["raw"]["base_url"] = srv.origin + "/openai"
            res = turn_ptr_loop.run_pointer_turn(entry, "gpt-4.1", turn_ptr_loop.build_pointer_messages([], cur, env=self.env), cas=cas, env=self.env, connect=srv.connect)
            self.assertTrue(res.ok, res.error)
            self.assertEqual(srv.posts[0]["url"], "/openai/chat/completions")

    def test_tool_followup_exceeding_sticky_ctx_refuses_before_connecting(self):
        cas = turn_ptr_loop.get_cas(env=self.env); big = cas.put("x" * 10000, role="user"); cur = cas.put("inspect", role="user")
        many_calls = [{"function": {"name": "ptr_slice", "arguments": {"ptr_id": big["ptr_id"], "start": 0, "end": 4096}}} for _ in range(9)]
        def steps(b, n):
            if n == 1: return [{"message": {"role": "assistant", "content": "", "tool_calls": many_calls}, "done": True}]
            return [{"message": {"role": "assistant", "content": "should never be reached"}, "done": True}]
        with _LoopbackOllama(steps) as srv:
            res = turn_ptr_loop.run_pointer_turn(self._native_entry(srv), "qwen3-coder:30b", turn_ptr_loop.build_pointer_messages([], cur, env=self.env), cas=cas, env=self.env, connect=srv.connect)
            self.assertFalse(res.ok); self.assertTrue(res.refused); self.assertEqual(len(srv.posts), 1)

    def test_streaming_byte_cap_and_absolute_deadline_enforced(self):
        import time
        from unittest import mock
        cas = turn_ptr_loop.get_cas(env=self.env); cur = cas.put("hello", role="user")
        with _LoopbackOllama(lambda b, n: [{"message": {"role": "assistant", "content": "A" * 1024}, "done": True}]) as srv:
            with mock.patch.object(turn_ptr_loop, "MAX_RESPONSE_BYTES", 256, create=True):
                res = turn_ptr_loop.run_pointer_turn(self._native_entry(srv), "qwen3-coder:30b", turn_ptr_loop.build_pointer_messages([], cur, env=self.env), cas=cas, env=self.env, connect=srv.connect)
                self.assertFalse(res.ok)
        class SlowConn:
            sock = None
            def connect(self): pass
            def putrequest(self, *a, **kw): pass
            def putheader(self, *a, **kw): pass
            def endheaders(self, *a, **kw): pass
            def close(self): pass
            def getresponse(self):
                class R:
                    status = 200
                    def read(self, n=-1):
                        time.sleep(0.03)
                        return b'{"message":{"content":"x"},"done":false}\n'
                return R()
        entry = {"id": "ollama", "raw": {"type": "ollama", "base_url": "http://127.0.0.1:11434", "models": "any", "is_local": True, "timeout_ms": 60}}
        res_t = turn_ptr_loop.run_pointer_turn(entry, "qwen3-coder:30b", turn_ptr_loop.build_pointer_messages([], cur, env=self.env), cas=cas, env=self.env, connect=lambda *a: SlowConn())
        self.assertFalse(res_t.ok); self.assertIn("timeout", res_t.error.lower())

    def test_full_window_prompt_eval_count_refuses_reply_and_tool_calls(self):
        cas = turn_ptr_loop.get_cas(env=self.env); cur = cas.put("hello", role="user")
        deltas = []
        frame = [{"message": {"role": "assistant", "content": "truncated answer", "tool_calls": [{"function": {"name": "dispatch_intent", "arguments": {"target": "codex", "input_ptr": cur["ptr_id"]}}}]}, "done": True, "prompt_eval_count": 16384}]
        with _LoopbackOllama(lambda b, n: frame) as srv:
            res = turn_ptr_loop.run_pointer_turn(self._native_entry(srv), "qwen3-coder:30b", turn_ptr_loop.build_pointer_messages([], cur, env=self.env), cas=cas, env=self.env, on_delta=deltas.append, connect=srv.connect)
            self.assertFalse(res.ok); self.assertTrue(res.refused); self.assertEqual(deltas, []); self.assertEqual(res.dispatches, ())

    def test_engine_pointer_fallback_and_breaker_on_retryable_failure(self):
        import turn_engine
        class _Fail503Conn:
            sock = None
            def connect(self): pass
            def putrequest(self, m, p, **kw): self._p = p
            def putheader(self, *a, **kw): pass
            def endheaders(self, *a, **kw): pass
            def close(self): pass
            def getresponse(self):
                class R:
                    status = 503
                    def __init__(self): self._done = False
                    def read(self, n=-1):
                        if self._done: return b""
                        self._done = True
                        return b'{"error":"overloaded"}'
                return R()
        with _LoopbackOllama(lambda b, n: [{"choices": [{"delta": {"content": "from-fallback"}, "finish_reason": "stop"}]}]) as srv:
            def dual_connect(scheme, host, port, timeout):
                if port == 19999: return _Fail503Conn()
                return (srv.connect or turn_ptr_loop._default_connect)(scheme, host, port, timeout)
            engine = turn_engine.TurnEngine(connect=dual_connect, env=self.env)
            registry = {
                "providers": {
                    "p1": {"type": "openai_compatible", "base_url": "http://127.0.0.1:19999/v1", "is_local": True, "models": "any"},
                    "p2": {"type": "openai_compatible", "base_url": srv.origin + "/v1", "is_local": True, "models": "any"},
                },
                "routes": {"chat": {"fallback": [{"provider": "p2", "model": "qwen3-coder"}], "fallbackOn": "retryable"}},
            }
            res = engine.run_turn(registry, {"provider": "p1", "model": "qwen3-coder"}, "ping", pointer_mode=True, env=self.env)
            self.assertTrue(res.ok, res.error); self.assertEqual(res.provider, "p2"); self.assertEqual(res.text, "from-fallback")
            self.assertEqual(engine._breaker("p1")["fails"], 1)

    def test_serve_digest_cas_error_unhashable_id_and_cancel(self):
        from unittest import mock
        cas = turn_ptr_loop.get_cas(env=self.env); ret = cas.put("BUILD_OK\n", role="assistant")
        with _LoopbackOllama(lambda b, n: [{"message": {"role": "assistant", "content": "pong"}, "done": True}]) as srv:
            ctrl1 = self._serve_control(srv, [{"op": "digest_return", "id": ["unhashable"], "output_ptr": ret["ptr_id"]}, {"op": "turn", "id": 10, "line": "hi", "pointer_mode": True}, {"op": "shutdown"}])
            self.assertTrue(any(c.get("event") == "notify" and "invalid id" in c.get("text", "") for c in ctrl1))
            self.assertTrue(any(c["type"] == "done" and c["id"] == 10 and c["ok"] for c in ctrl1))
            with mock.patch.object(turn_cli, "get_cas", side_effect=OSError("cas io failed")):
                ctrl2 = self._serve_control(srv, [{"op": "digest_return", "id": 11, "output_ptr": ret["ptr_id"], "direct": True}, {"op": "shutdown"}])
                d11 = next(c for c in ctrl2 if c["type"] == "done" and c["id"] == 11)
                self.assertFalse(d11["ok"]); self.assertIn("cas", d11["error"].lower())
            import time
            entered = threading.Event()
            def slow_connect(*a):
                entered.set()
                class SlowPS:
                    sock = None
                    def connect(self): time.sleep(0.3)
                    def request(self, *a, **kw): pass
                    def getresponse(self): return type("R", (), {"status": 200, "read": lambda s, n=-1: b'{"models":[]}'})()
                    def close(self): pass
                return SlowPS()
            inp = io.BytesIO((json.dumps({"op": "digest_return", "id": 12, "output_ptr": ret["ptr_id"]}) + "\n" + json.dumps({"op": "cancel", "id": 12}) + "\n" + json.dumps({"op": "shutdown"}) + "\n").encode("utf-8"))
            out = io.BytesIO()
            turn_cli.main(["--serve", "--base-url", srv.origin, "--model", "ollama/qwen3-coder:30b"], stdin=inp, stdout=out, stderr=io.StringIO(), connect=slow_connect)
            ctrl3 = [json.loads(f["payload"]) for f in turn_frames.decode_stream(out.getvalue()) if f["kind"] == "frame" and f["channel"] == "control"]
            d12 = next(c for c in ctrl3 if c["type"] == "done" and c["id"] == 12)
            self.assertFalse(d12["ok"]); self.assertTrue(d12.get("cancelled"))
if __name__ == "__main__": unittest.main()
