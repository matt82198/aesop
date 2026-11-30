#!/usr/bin/env python3
"""Tests for driver/turn_ptr_loop.py and pointer-mode serve wiring."""
import io, json, os, socket, sys, tempfile, threading, unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
REPO = Path(__file__).resolve().parent.parent
for _p in (REPO, REPO / "driver", REPO / "tests"):
    if str(_p) not in sys.path: sys.path.insert(0, str(_p))
import turn as turn_cli  # noqa: E402
import turn_frames, turn_ptr_loop  # noqa: E402
class _LoopbackOllama:
    def __init__(self, post_fn, ps_models=()):
        self.posts, self._post_fn, self._ps, self.connect = [], post_fn, list(ps_models), None
        srv = self
        class H(BaseHTTPRequestHandler):
            def log_message(self, *a): pass
            def _s(self, m, b): c, ct, raw = srv.dispatch(m, self.path, b); self.send_response(c); self.send_header("content-type", ct); self.send_header("content-length", str(len(raw))); self.end_headers(); self.wfile.write(raw)
            def do_GET(self): self._s("GET", b"")
            def do_POST(self): self._s("POST", self.rfile.read(int(self.headers.get("content-length") or 0)))
        self._h = ThreadingHTTPServer(("127.0.0.1", 0), H); self.origin, self._t = f"http://127.0.0.1:{self._h.server_address[1]}", threading.Thread(target=self._h.serve_forever, daemon=True)
    def dispatch(self, method, path, raw):
        if method == "GET" and path == "/api/ps": return 200, "application/json", json.dumps({"models": self._ps}).encode("utf-8")
        body = json.loads(raw.decode("utf-8")) if raw else {}; self.posts.append({"url": path, "body": body}); res = self._post_fn(body, len(self.posts))
        return (200, "application/x-ndjson", "".join(json.dumps(f) + "\n" for f in res).encode("utf-8")) if isinstance(res, list) else (200, "application/json", json.dumps(res).encode("utf-8"))
    def __enter__(self):
        self._t.start()
        try:
            with socket.create_connection(("127.0.0.1", self._h.server_address[1]), 0.2): pass
        except PermissionError:
            srv = self
            class _C:
                sock = None
                connect = close = putheader = lambda self, *a, **kw: None
                def putrequest(self, m, p, **kw): self._m, self._p = m, p
                def endheaders(self, b=b""): self._b = b or b""
                def request(self, m, p, body=None, headers=None): self._m, self._p, self._b = m, p, body or b""
                def getresponse(self): c, _, out = srv.dispatch(self._m, self._p, self._b); return type("R", (), {"status": c, "read": lambda s: out})()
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
if __name__ == "__main__": unittest.main()
