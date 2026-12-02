#!/usr/bin/env python3
"""Tests for driver/turn_context.py and the native Ollama route (TUI driver plan, phase P3).

The sizing and sticky cases come from tests/fixtures/num-ctx-cases.json, the
same file tests/chat-num-ctx-fixture.test.mjs runs against chat/harness.mjs,
so the driver and the harness cannot drift. The CLI tests cover finding
f-db2dd2fa: a 30 KB piped input keeps its first line. Finding f-c850a8af:
input that does not fit the window is refused, never answered from a cut view.

Offline only (fake server on 127.0.0.1). stdlib-only (unittest), ASCII-only.
"""

import io
import json
import math
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
DRIVER_DIR = REPO / "driver"
TESTS_DIR = REPO / "tests"
for _p in (DRIVER_DIR, TESTS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import backend_config  # noqa: E402
import openai_compatible_driver  # noqa: E402
import turn as turn_cli  # noqa: E402
import turn_backend  # noqa: E402
import turn_context  # noqa: E402
import turn_stream  # noqa: E402
from agent_driver import WorkerRequest  # noqa: E402
from turn_fake_server import FakeServer  # noqa: E402

FIXTURE = json.loads((TESTS_DIR / "fixtures" / "num-ctx-cases.json").read_text(encoding="utf-8"))
SECRET_LINE = "The secret code is ZEBRA-" + "7421."


def messages_for(case):
    if "repeat" in case:
        return [{"role": "user", "content": case["repeat"]["unit"] * case["repeat"]["count"]}]
    return [{"role": "user", "content": "x" * n} for n in case["chars"]]


def ndjson_reply(reply, request, n):
    reply.head(200, "application/x-ndjson")
    reply.write(json.dumps({"message": {"role": "assistant", "content": "man"}, "done": False}) + "\n")
    reply.write(json.dumps({"message": {"role": "assistant", "content": "go"}, "done": False}) + "\n")
    reply.write(json.dumps({"message": {"role": "assistant", "content": ""}, "done": True, "prompt_eval_count": 7, "eval_count": 2}) + "\n")


def entry_for(url, provider_id="ollama", **raw):
    base = {"type": "openai", "base_url": url, "models": "any", "is_local": True, "timeout_ms": 5000}
    base.update(raw)
    return {"id": provider_id, "raw": base}


def run_turn(entry, text, sizer, model="m"):
    notes = []
    result = turn_stream.run_stream_turn(
        entry, model, [{"role": "user", "content": text}], env={}, notify=notes.append, sizer=sizer,
    )
    return result, notes


class PipedStdin(io.StringIO):
    def isatty(self):
        return False


def run_cli(argv, stdin_text=""):
    out, err = io.StringIO(), io.StringIO()
    code = turn_cli.main(argv, stdin=PipedStdin(stdin_text), stdout=out, stderr=err)
    return code, out.getvalue(), err.getvalue()


class SharedFixtureTests(unittest.TestCase):
    def test_sizing_cases_match_the_shared_fixture(self):
        self.assertGreaterEqual(len(FIXTURE["sizing"]), 10)
        for case in FIXTURE["sizing"]:
            with self.subTest(case=case["name"]):
                sized = turn_context.size_ollama_context(messages_for(case), case["raw"])
                self.assertEqual(
                    {"numCtx": sized.num_ctx, "promptTokens": sized.prompt_tokens, "truncates": sized.truncates, "cap": sized.cap},
                    case["expect"],
                )

    def test_sequences_match_num_ctx_on_the_wire_and_the_notices(self):
        self.assertGreaterEqual(len(FIXTURE["sequences"]), 3)
        for seq in FIXTURE["sequences"]:
            with self.subTest(sequence=seq["name"]):
                with FakeServer(ndjson_reply) as fake:
                    sizer = turn_context.ContextSizer()
                    entry = entry_for(fake.url, **seq["raw"])
                    sent = 0
                    for step in seq["steps"]:
                        result, notes = run_turn(entry, "x" * step["chars"], sizer)
                        if step.get("refused"):
                            # Fail closed: no answer, exit 4 (provider/model), and no request reaches the server.
                            self.assertEqual((result.ok, result.text, result.exit_code), (False, "", 4), step)
                            self.assertEqual(len(fake.posts()), sent, step)
                            self.assertRegex(notes[-1], r"^error: ollama: window: input ~\d+ tokens ", step)
                            continue
                        post = fake.posts()[sent]
                        sent += 1
                        self.assertEqual(result.text, "mango", step)
                        self.assertEqual(post["url"], "/api/chat", step)
                        self.assertEqual(post["body"]["options"], {"num_ctx": step["num_ctx"]}, step)
                        self.assertEqual(notes, step["notes"], step)


class NativeRouteTests(unittest.TestCase):
    def test_ollama_goes_to_the_native_route_with_ndjson_and_usage(self):
        with FakeServer(ndjson_reply) as fake:
            result, notes = run_turn(entry_for(fake.url), "hi", turn_context.ContextSizer())
            post = fake.posts()[0]
            self.assertEqual(post["url"], "/api/chat")
            self.assertEqual(post["headers"]["accept"], "application/x-ndjson")
            self.assertEqual(post["body"], {"model": "m", "stream": True, "messages": [{"role": "user", "content": "hi"}], "options": {"num_ctx": 8192}})
            self.assertEqual((result.ok, result.text, notes), (True, "mango", []))
            self.assertEqual(result.usage, {"prompt_tokens": 7, "completion_tokens": 2})

    def test_type_ollama_is_native_and_other_providers_are_untouched(self):
        with FakeServer(ndjson_reply) as fake:
            run_turn(entry_for(fake.url, "box", type="ollama"), "hi", turn_context.ContextSizer())
            self.assertEqual(fake.posts()[0]["url"], "/api/chat")
        with FakeServer() as fake:
            result, notes = run_turn(entry_for(fake.url, "lab"), "x" * 130000, turn_context.ContextSizer())
            post = fake.posts()[0]
            self.assertEqual(post["url"], "/v1/chat/completions")
            self.assertNotIn("options", post["body"])
            self.assertEqual((result.text, notes), ("hello", []))

    def test_sticky_window_is_kept_per_provider_base_and_model(self):
        with FakeServer(ndjson_reply) as fake:
            sizer = turn_context.ContextSizer()
            entry = entry_for(fake.url)
            run_turn(entry, "x" * 60000, sizer, model="big")
            run_turn(entry, "tiny", sizer, model="big")
            run_turn(entry, "tiny", sizer, model="other")
            self.assertEqual([p["body"]["options"]["num_ctx"] for p in fake.posts()], [32768, 32768, 8192])

    def test_a_remembered_window_above_the_cap_is_not_reused(self):
        with FakeServer(ndjson_reply) as fake:
            sizer = turn_context.ContextSizer()
            run_turn(entry_for(fake.url), "x" * 60000, sizer)
            run_turn(entry_for(fake.url, num_ctx_max=16384), "tiny", sizer)
            self.assertEqual([p["body"]["options"]["num_ctx"] for p in fake.posts()], [32768, 8192])


class FindingDb2dd2faTests(unittest.TestCase):
    """f-db2dd2fa: long piped input must keep its start, and over-window input must warn."""

    def paste(self, size):
        filler = "Filler line with nothing of interest in it at all.\n"
        body = SECRET_LINE + "\n" + filler * (size // len(filler))
        return body[:size]

    def test_30kb_piped_input_keeps_line_one_and_sizes_the_window(self):
        paste = self.paste(30 * 1024)
        with FakeServer(ndjson_reply) as fake:
            code, out, err = run_cli(["--base-url", fake.url, "--model", "ollama/m", "What is the secret code?"], paste)
            post = fake.posts()[0]
            self.assertEqual((code, out), (0, "mango\n"))
            self.assertEqual(post["url"], "/api/chat")
            # At 2 characters per token (finding f-c850a8af) the paste plus the driver's system message needs 32768.
            self.assertEqual(post["body"]["options"], {"num_ctx": 32768})
            content = post["body"]["messages"][-1]["content"]
            self.assertTrue(content.startswith(SECRET_LINE), "the first line of the paste was lost")
            self.assertTrue(content.endswith("What is the secret code?"))
            self.assertGreater(len(content), 30 * 1024)
            self.assertNotIn("warning:", err)

    def test_input_over_the_window_is_refused_and_never_answered(self):
        # Finding f-c850a8af: a 150 KB input used to be sent with num_ctx 32768 and answered from its cut start.
        paste = self.paste(150 * 1024)
        with FakeServer(ndjson_reply) as fake:
            code, out, err = run_cli(["--base-url", fake.url, "--model", "ollama/m", "What is the secret code?"], paste)
            self.assertEqual((code, out), (4, ""))
            self.assertEqual(fake.posts(), [])
            self.assertRegex(err, r"^error: ollama: window: input ~\d+ tokens .* window 32768; .*smaller input, or a model with a bigger context window\.\n$")

    def test_dense_text_at_the_window_boundary_is_answered_and_one_more_char_is_refused(self):
        # Hex digits tokenize far denser than 3.5 characters per token, so the estimate at 2 characters per
        # token decides: the largest window (32768) holds 63488 characters of such text, not 63490.
        with FakeServer(ndjson_reply) as fake:
            result, notes = run_turn(entry_for(fake.url), "a" * 63488, turn_context.ContextSizer())
            self.assertEqual((result.ok, result.text, notes), (True, "mango", []))
            self.assertEqual(fake.posts()[0]["body"]["options"], {"num_ctx": 32768})
        with FakeServer(ndjson_reply) as fake:
            result, notes = run_turn(entry_for(fake.url), "a" * 63490, turn_context.ContextSizer())
            self.assertEqual((result.ok, result.text, result.exit_code), (False, "", 4))
            self.assertEqual(fake.posts(), [])
            self.assertRegex(notes[-1], r"^error: ollama: window: input ~31745 tokens \(2 characters per token\) does not fit the model window 32768")

    def test_json_mode_refuses_over_window_input_with_one_error_object(self):
        paste = self.paste(150 * 1024)
        with FakeServer(ndjson_reply) as fake:
            code, out, err = run_cli(["--json", "--base-url", fake.url, "--model", "ollama/m", "q"], paste)
            obj = json.loads(out)
            self.assertEqual(code, 4)
            self.assertFalse(obj["ok"])
            self.assertIn("window: input ~", obj["error"])
            self.assertEqual(fake.posts(), [])

    def test_frames_mode_sends_the_refusal_as_a_notify_event_and_no_text(self):
        import turn_frames

        class BinaryOut(io.BytesIO):
            pass

        paste = self.paste(150 * 1024)
        with FakeServer(ndjson_reply) as fake:
            out = BinaryOut()
            code = turn_cli.main(["--frames", "--base-url", fake.url, "--model", "ollama/m", "q"], stdin=PipedStdin(paste), stdout=out, stderr=io.StringIO())
            items = [i for i in turn_frames.decode_stream(out.getvalue()) if i["kind"] == "frame"]
            self.assertEqual(code, 4)
            self.assertFalse(any(i["channel"] == "data" for i in items))
            self.assertEqual(fake.posts(), [])
            texts = [json.loads(i["payload"]).get("text", "") for i in items if i["channel"] != "data"]
            self.assertTrue(any(t.startswith("error: ollama: window: input ~") for t in texts), texts)

    def full_window_reply(self, reply, request, n):
        """Text streamed, then a done frame whose server-reported prompt count fills the 8192 window."""
        reply.head(200, "application/x-ndjson")
        reply.write(json.dumps({"message": {"content": "hel"}, "done": False}) + "\n")
        reply.write(json.dumps({"message": {"content": "lo"}, "done": False}) + "\n")
        reply.write(json.dumps({"message": {"content": ""}, "done": True, "prompt_eval_count": 8192, "eval_count": 2}) + "\n")

    def test_json_refusal_after_streamed_text_carries_the_refused_marker_and_the_reason(self):
        with FakeServer(self.full_window_reply) as fake:
            code, out, err = run_cli(["--json", "--base-url", fake.url, "--model", "ollama/m", "q"])
        obj = json.loads(out)
        self.assertEqual(code, 4)
        self.assertEqual(set(obj), {"ok", "provider", "model", "text", "elapsed_ms", "error", "refused"})
        self.assertIs(obj["ok"], False)
        self.assertIs(obj["refused"], True)
        self.assertEqual(obj["text"], "hello")
        self.assertTrue(obj["error"].startswith("error: ollama: window: server reported a full window (8192 prompt tokens >= num_ctx 8192)"), obj["error"])
        self.assertIn("error: ollama: window: server reported a full window", err)

    def test_a_successful_json_answer_has_no_refused_key(self):
        with FakeServer(lambda reply, request, n: ndjson_reply(reply, request, n)) as fake:
            code, out, _ = run_cli(["--json", "--base-url", fake.url, "--model", "ollama/m", "q"])
        obj = json.loads(out)
        self.assertEqual((code, obj["ok"], obj["text"]), (0, True, "mango"))
        self.assertNotIn("refused", obj)

    def test_frames_done_message_carries_the_refused_marker(self):
        import turn_frames

        class BinaryOut(io.BytesIO):
            pass

        out = BinaryOut()
        with FakeServer(self.full_window_reply) as fake:
            code = turn_cli.main(["--frames", "--base-url", fake.url, "--model", "ollama/m", "q"], stdin=PipedStdin(""), stdout=out, stderr=io.StringIO())
        done = [json.loads(i["payload"]) for i in turn_frames.decode_stream(out.getvalue()) if i["kind"] == "frame" and i["channel"] == "control"]
        done = [d for d in done if d.get("type") == "done"]
        self.assertEqual(code, 4)
        self.assertEqual(len(done), 1)
        self.assertIs(done[0]["refused"], True)
        self.assertEqual(done[0]["text"], "hello")


CLEAN_REPLY = {"choices": [{"message": {"role": "assistant", "content": '{"files": [], "summary": "ok", "done": true}'}}]}


class CountingTransport:
    """An injected /v1 transport: counts the requests it is sent and always answers with a clean reply."""

    def __init__(self):
        self.calls = 0

    def __call__(self, payload):
        self.calls += 1
        return CLEAN_REPLY


class DeclaredProviderAndInfiniteCountTests(unittest.TestCase):
    """PR 1512 round 3. The declared provider is case-folded once (blank is no declaration), and numeric
    strings that denote +infinity refuse like the number they denote."""

    # (base_url, provider name or None when absent, guarded?) rows shared by the turn path and the driver path.
    MATRIX = (
        ("http://127.0.0.1:11434/v1", "Ollama", True),
        ("http://127.0.0.1:11434/v1", " OLLAMA ", True),
        ("http://127.0.0.1:11434/v1", "ollama", True),
        ("http://127.0.0.1:11434/v1", "", True),
        ("http://127.0.0.1:11434/v1", "   ", True),
        ("http://127.0.0.1:11434/v1", "other", False),
        ("http://127.0.0.1:11434/v1", "Other Thing", False),
        ("http://relay.example.com/v1", "ollama", True),
        ("http://relay.example.com/v1", "Ollama", True),
        ("http://relay.example.com/v1", "", False),
        ("http://relay.example.com/v1", "unknown-string", False),
        ("http://ollama-proxy.example.com/v1", "", True),
    )

    def setUp(self):
        feed_dir = tempfile.mkdtemp(prefix="round3-feed-")
        self.addCleanup(shutil.rmtree, feed_dir, True)
        patcher = mock.patch.dict(os.environ, {"AESOP_ACTIVITY_FEED": str(Path(feed_dir) / "feed.jsonl")})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_turn_backend_declaration_is_case_folded_and_blank_is_no_declaration(self):
        long_prompt = [{"role": "user", "content": "x" * 22220}]
        for base, name, guarded in self.MATRIX:
            with self.subTest(base=base, name=name):
                transport = CountingTransport()
                result = turn_backend.run_turn(turn_backend.TurnProvider(name, base, "m"), long_prompt, transport=transport)
                if guarded:
                    self.assertEqual((transport.calls, result.exit_code), (0, 4))
                    self.assertTrue(result.error.startswith("ollama: window: "), result.error)
                else:
                    self.assertEqual((transport.calls, result.ok), (1, True))

    def test_build_driver_declaration_is_case_folded_and_blank_is_no_declaration(self):
        rows = list(self.MATRIX) + [
            ("http://127.0.0.1:11434/v1", None, True),
            ("http://ollama-proxy.example.com/v1", None, True),
            ("http://relay.example.com/v1", None, False),
        ]
        for base, name, guarded in rows:
            with self.subTest(base=base, name=name):
                cfg = {"backend": "openai-compatible", "base_url": base, "model": "m", "allow_unverified_models": True}
                if name is not None:
                    cfg["provider"] = name
                transport = CountingTransport()
                with mock.patch.object(openai_compatible_driver, "make_openai_compatible_transport", return_value=transport):
                    driver = backend_config.build_driver(cfg)
                with tempfile.TemporaryDirectory() as tmp:
                    res = driver.dispatch_worker(WorkerRequest(prompt="x" * 22220, owned_files=(), workdir=tmp, label="w"))
                if guarded:
                    self.assertEqual(transport.calls, 0)
                    self.assertFalse(res.ok)
                    self.assertTrue((res.error or "").startswith("ollama: window: "), res.error)
                else:
                    self.assertEqual(transport.calls, 1)
                    self.assertTrue(res.ok, res.error)

    def test_declared_provider_names_normalise_once(self):
        for text in ("ollama", "Ollama", " OLLAMA ", "\tollama\n"):
            with self.subTest(text=text):
                self.assertIs(turn_context.declared_ollama(text), True)
        self.assertIs(turn_context.declared_ollama("other"), False)
        self.assertIs(turn_context.declared_ollama("unknown-string"), False)
        for text in ("", "   ", None):
            with self.subTest(text=text):
                self.assertIsNone(turn_context.declared_ollama(text))
        self.assertTrue(turn_context.is_ollama({"id": "Ollama", "raw": {}}))
        self.assertTrue(turn_context.is_ollama({"id": "box", "raw": {"type": " OLLAMA "}}))
        self.assertFalse(turn_context.is_ollama({"id": "", "raw": {}}))

    def test_only_ascii_text_denotes_a_count(self):
        for value in ("\u0131nf", "+\u0130nFiNiTy", "\u00a0inf", "4096\u2003"):
            with self.subTest(value=value):
                self.assertIsNone(turn_context.reported_count(value))
        self.assertEqual(turn_context.reported_count(" \t+InFiNiTy "), math.inf)

    def test_infinite_numeric_strings_are_the_number_they_denote(self):
        for text in ("+Infinity", "Infinity", "inf", "+inf", "1e400", " 1e400 "):
            with self.subTest(text=text):
                self.assertEqual(turn_context.reported_count(text), math.inf)
                refusal = turn_context.reported_window_refusal(text, 4096)
                self.assertIsNotNone(refusal)
                self.assertTrue(refusal.startswith("server reported a full window (Infinity prompt tokens"), refusal)

    def test_negative_zero_is_no_usable_count(self):
        for value in (-0.0, "-0", " -0.0 ", "-1e-400"):
            with self.subTest(value=value):
                self.assertIsNone(turn_context.reported_count(value))
        for value in (0.0, "+0", "1e-400"):
            self.assertEqual(turn_context.reported_count(value), 0)

    def test_negative_nan_and_non_numeric_values_are_no_usable_count(self):
        for value in ("-Infinity", "-inf", "-1e400", "NaN", "abc", "", "1e", -5, -0.5, float("-inf"), float("nan")):
            with self.subTest(value=value):
                self.assertIsNone(turn_context.reported_count(value))
                self.assertIsNone(turn_context.reported_window_refusal(value, 4096))
        self.assertEqual(turn_context.reported_count("4096"), 4096)
        self.assertEqual(turn_context.reported_count(0), 0)


if __name__ == "__main__":
    unittest.main()
