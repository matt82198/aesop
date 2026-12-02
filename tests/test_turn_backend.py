#!/usr/bin/env python3
"""Tests for driver/turn_backend.py (TUI driver plan, phase P1).

Offline only: every outcome is driven through FakeTransport, so no socket
opens. Covers ok (0), usage/base-url guard (2), unreachable (3), HTTP error
(4), timeout (5), refusal (6, zero transport calls), malformed replies (4),
and the explicit proxy-ignoring option of the shared OpenAI-compatible transport.

stdlib-only (unittest), ASCII-only, Windows + Linux safe.
"""

import json
import math
import os
import socket
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import activity_feed_isolation  # noqa: E402
activity_feed_isolation.pin()
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
DRIVER_DIR = REPO / "driver"
if str(DRIVER_DIR) not in sys.path:
    sys.path.insert(0, str(DRIVER_DIR))

import turn_backend as tb  # noqa: E402
import openai_compatible_driver as ocd  # noqa: E402
from openai_compatible_driver import make_openai_compatible_transport  # noqa: E402

OK_REPLY = {"choices": [{"message": {"role": "assistant", "content": "ok"}}]}
LOCAL_BASE = "http://127.0.0.1:11434/v1"


class FakeTransport:
    """Records every payload; returns a canned reply or raises a canned error."""

    def __init__(self, reply=None, error=None):
        self.reply = reply
        self.error = error
        self.payloads = []

    def __call__(self, payload):
        self.payloads.append(payload)
        if self.error is not None:
            raise self.error
        return self.reply


def wrapped(cause):
    """Mimic make_openai_compatible_transport: a RuntimeError chained from the real cause."""
    err = RuntimeError("OpenAI-compatible API request failed: simulated")
    err.__cause__ = cause
    return err


class DefaultProviderTests(unittest.TestCase):
    """The default provider is the local Ollama endpoint with the qwen3-coder model."""

    def test_default_provider_is_local_ollama_qwen(self):
        provider = tb.default_provider()
        self.assertEqual(provider.name, "ollama")
        self.assertEqual(provider.base_url, LOCAL_BASE)
        self.assertEqual(provider.model, "qwen3-coder:30b")
        self.assertTrue(provider.is_local)


class RunTurnOutcomeTests(unittest.TestCase):
    """Each transport outcome maps to its documented exit code."""

    def setUp(self):
        self.provider = tb.default_provider()
        self.messages = [{"role": "user", "content": "reply with exactly: ok"}]

    def test_ok_reply_maps_text_and_sends_messages(self):
        fake = FakeTransport(reply=OK_REPLY)
        result = tb.run_turn(self.provider, self.messages, transport=fake)
        self.assertTrue(result.ok)
        self.assertEqual(result.text, "ok")
        self.assertEqual(result.provider, "ollama")
        self.assertEqual(result.model, "qwen3-coder:30b")
        self.assertEqual(result.exit_code, 0)
        self.assertIsNone(result.error)
        self.assertIsInstance(result.elapsed_ms, int)
        self.assertGreaterEqual(result.elapsed_ms, 0)
        self.assertEqual(len(fake.payloads), 1)
        self.assertEqual(fake.payloads[0]["model"], "qwen3-coder:30b")
        self.assertEqual(fake.payloads[0]["messages"], self.messages)

    def test_unreachable_wrapped_urlerror_is_exit_3(self):
        cause = urllib.error.URLError(ConnectionRefusedError(10061, "refused"))
        result = tb.run_turn(self.provider, self.messages, transport=FakeTransport(error=wrapped(cause)))
        self.assertFalse(result.ok)
        self.assertEqual(result.exit_code, 3)
        self.assertTrue(result.error)

    def test_bare_connection_error_is_exit_3(self):
        result = tb.run_turn(self.provider, self.messages, transport=FakeTransport(error=ConnectionRefusedError("no")))
        self.assertEqual(result.exit_code, 3)

    def test_http_error_is_exit_4(self):
        cause = urllib.error.HTTPError(LOCAL_BASE + "/chat/completions", 404, "Not Found", None, None)
        result = tb.run_turn(self.provider, self.messages, transport=FakeTransport(error=wrapped(cause)))
        self.assertFalse(result.ok)
        self.assertEqual(result.exit_code, 4)

    def test_timeout_wrapped_urlerror_is_exit_5(self):
        cause = urllib.error.URLError(socket.timeout("timed out"))
        result = tb.run_turn(self.provider, self.messages, transport=FakeTransport(error=wrapped(cause)))
        self.assertFalse(result.ok)
        self.assertEqual(result.exit_code, 5)

    def test_raw_timeout_error_is_exit_5(self):
        result = tb.run_turn(self.provider, self.messages, transport=FakeTransport(error=TimeoutError("read timed out")))
        self.assertEqual(result.exit_code, 5)

    def test_unexpected_transport_failure_fails_closed_as_exit_4(self):
        result = tb.run_turn(self.provider, self.messages, transport=FakeTransport(error=RuntimeError("size limit")))
        self.assertFalse(result.ok)
        self.assertEqual(result.exit_code, 4)

    def test_malformed_replies_are_exit_4(self):
        bad_replies = [
            {},
            {"choices": []},
            {"choices": [{"message": {"content": None}}]},
            {"choices": [{"message": {"content": "   "}}]},
            "not a dict",
        ]
        for reply in bad_replies:
            with self.subTest(reply=reply):
                result = tb.run_turn(self.provider, self.messages, transport=FakeTransport(reply=reply))
                self.assertFalse(result.ok)
                self.assertEqual(result.exit_code, 4)


class RefusalTests(unittest.TestCase):
    """Anthropic and Claude ids are refused before any transport call (P4-lite)."""

    def setUp(self):
        self.messages = [{"role": "user", "content": "hi"}]

    def test_claude_model_id_refused_with_zero_transport_calls(self):
        for model in ("claude-3-haiku", "Claude-Opus-5"):
            with self.subTest(model=model):
                fake = FakeTransport(reply=OK_REPLY)
                provider = tb.TurnProvider("ollama", LOCAL_BASE, model)
                result = tb.run_turn(provider, self.messages, transport=fake)
                self.assertEqual(result.exit_code, 6)
                self.assertFalse(result.ok)
                self.assertEqual(fake.payloads, [])

    def test_anthropic_provider_name_refused_with_zero_transport_calls(self):
        fake = FakeTransport(reply=OK_REPLY)
        provider = tb.TurnProvider("anthropic", LOCAL_BASE, "some-model")
        result = tb.run_turn(provider, self.messages, transport=fake)
        self.assertEqual(result.exit_code, 6)
        self.assertEqual(fake.payloads, [])

    def test_anthropic_host_refused_before_transport_is_built(self):
        provider = tb.TurnProvider("gateway", "https://api.anthropic.com/v1", "gpt-x")
        with mock.patch.object(tb, "make_openai_compatible_transport") as factory:
            result = tb.run_turn(provider, self.messages)
        self.assertEqual(result.exit_code, 6)
        factory.assert_not_called()

    def test_claude_ai_host_refused(self):
        self.assertIsNotNone(tb.refusal_reason("gateway", "gpt-x", "https://claude.ai/api/v1"))

    def test_local_ollama_is_not_refused(self):
        self.assertIsNone(tb.refusal_reason("ollama", "qwen3-coder:30b", LOCAL_BASE))


class BaseUrlGuardTests(unittest.TestCase):
    """A private-range base_url is rejected (exit 2) before any transport call."""

    def test_private_range_base_url_is_usage_exit_2(self):
        fake = FakeTransport(reply=OK_REPLY)
        provider = tb.TurnProvider("ollama", "http://10.0.0.5:11434/v1", "qwen3-coder:30b")
        result = tb.run_turn(provider, [{"role": "user", "content": "hi"}], transport=fake)
        self.assertEqual(result.exit_code, 2)
        self.assertEqual(fake.payloads, [])


class ProxyIgnoreTests(unittest.TestCase):
    """Proxy env vars are ignored explicitly; the shared transport gets a no-proxy handler."""

    def test_transport_with_ignore_env_proxy_installs_empty_proxy_handler(self):
        captured = {}

        def fake_build_opener(*handlers):
            captured["handlers"] = handlers
            opener = mock.Mock()
            opener.open.side_effect = RuntimeError("stop before network")
            return opener

        transport = make_openai_compatible_transport(
            LOCAL_BASE,
            api_key_env="AESOP_TURN_API_KEY",
            timeout_s=5,
            is_local=True,
            ignore_env_proxy=True,
        )
        env = {"HTTP_PROXY": "http://proxy.invalid:3128", "http_proxy": "http://proxy.invalid:3128"}
        with mock.patch.dict(os.environ, env), mock.patch.object(
            urllib.request, "build_opener", side_effect=fake_build_opener
        ):
            with self.assertRaises(RuntimeError):
                transport({"model": "m", "messages": []})
        proxy_handlers = [h for h in captured["handlers"] if isinstance(h, urllib.request.ProxyHandler)]
        self.assertEqual(len(proxy_handlers), 1)
        self.assertEqual(proxy_handlers[0].proxies, {})

    def test_run_turn_builds_transport_with_proxy_ignored(self):
        with mock.patch.object(tb, "make_openai_compatible_transport", return_value=FakeTransport(reply=OK_REPLY)) as factory:
            result = tb.run_turn(tb.default_provider(), [{"role": "user", "content": "hi"}], timeout_s=9)
        self.assertTrue(result.ok)
        kwargs = factory.call_args.kwargs
        self.assertTrue(kwargs["ignore_env_proxy"])
        self.assertTrue(kwargs["is_local"])
        self.assertEqual(kwargs["timeout_s"], 9)


class OllamaV1WindowTests(unittest.TestCase):
    """run_turn runs on the OpenAI-compatible /v1 route, which ignores num_ctx and has a fixed 4096-token window.

    Ruling 4 (finding f-c850a8af follow-up): run_turn never claims the 32768 streamed window here. The threshold is
    the shared OLLAMA_V1_FIXED_WINDOW (4096), the same value the driver uses, and no options.num_ctx is sent.
    Boundary (rulings 1 and 2): the estimate is ceil(len(json.dumps(payload)) / 2) over the whole request run_turn
    sends (model, messages, stream), plus the 1024 reply reserve, must fit 4096. For this payload that is 6052
    content characters (sent); one more is refused before any transport call.
    """

    LIMIT_CHARS = 6052

    def _messages(self, chars):
        return [{"role": "user", "content": "a" * chars}]

    def test_boundary_is_derived_from_the_serialized_request(self):
        def payload(chars):
            return {"model": "qwen3-coder:30b", "messages": self._messages(chars), "stream": False}

        fit = math.ceil(len(json.dumps(payload(self.LIMIT_CHARS))) / 2)
        self.assertLessEqual(fit + 1024, 4096)
        over = math.ceil(len(json.dumps(payload(self.LIMIT_CHARS + 1))) / 2)
        self.assertGreater(over + 1024, 4096)

    def test_tool_call_arguments_over_window_refused_with_zero_calls(self):
        # Ruling 1 (review section A4): content is short but tool_calls arguments are 30000 characters.
        fake = FakeTransport(reply=OK_REPLY)
        provider = tb.TurnProvider("ollama", LOCAL_BASE, "qwen3-coder:30b")
        messages = [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "f", "arguments": "x" * 30000}}]},
            {"role": "tool", "tool_call_id": "c1", "content": "ok"},
        ]
        result = tb.run_turn(provider, messages, transport=fake)
        self.assertEqual(fake.payloads, [])
        self.assertEqual(result.exit_code, 4)
        self.assertTrue(result.error.startswith("ollama: window:"), result.error)

    def test_over_window_refusal_matches_guard_refusal(self):
        # Restored from main (review section F1), re-pointed: the expected text is now the guard's own refusal
        # for the same request, not the streamed sizer's reason.
        messages = self._messages(self.LIMIT_CHARS + 1)
        payload = {"model": "qwen3-coder:30b", "messages": messages, "stream": False}
        try:
            ocd.guard_ollama_v1(FakeTransport(reply=OK_REPLY), LOCAL_BASE)(payload)
            expected = None
        except ocd.OllamaWindowRefusal as exc:
            expected = str(exc)
        self.assertIsNotNone(expected)
        result = tb.run_turn(
            tb.TurnProvider("ollama", LOCAL_BASE, "qwen3-coder:30b"), messages, transport=FakeTransport(reply=OK_REPLY),
        )
        # The label is part of the exception text now (WindowRefusal), so the one-shot error is the guard's text as is.
        self.assertEqual(result.error, expected)
        self.assertTrue(result.error.startswith("ollama: window: input ~"), result.error)

    def test_in_window_input_is_sent_unchanged_without_num_ctx(self):
        # Restored from main (review section F2), re-pointed: small input is sent with no options and the
        # boundary is the new threshold (LIMIT_CHARS) instead of 8192.
        fake = FakeTransport(reply=OK_REPLY)
        provider = tb.TurnProvider("ollama", LOCAL_BASE, "qwen3-coder:30b")
        messages = self._messages(1000)
        result = tb.run_turn(provider, messages, transport=fake)
        self.assertTrue(result.ok, result.error)
        self.assertEqual(fake.payloads[0]["messages"], messages)
        self.assertNotIn("options", fake.payloads[0])
        self.assertEqual(self.LIMIT_CHARS, 6052)

    def test_over_window_input_makes_zero_transport_calls_and_refuses(self):
        fake = FakeTransport(reply=OK_REPLY)
        provider = tb.TurnProvider("ollama", LOCAL_BASE, "qwen3-coder:30b")
        result = tb.run_turn(provider, self._messages(self.LIMIT_CHARS + 1), transport=fake)
        self.assertEqual(fake.payloads, [])
        self.assertFalse(result.ok)
        self.assertEqual(result.text, "")
        self.assertEqual(result.exit_code, 4)
        self.assertTrue(result.error.startswith("ollama: window:"), result.error)
        self.assertIn("fixed window", result.error)
        self.assertNotIn("32768", result.error)
        self.assertIn("/api/chat", result.error)

    def test_exactly_at_limit_is_sent_without_num_ctx_options(self):
        fake = FakeTransport(reply=OK_REPLY)
        provider = tb.TurnProvider("ollama", LOCAL_BASE, "qwen3-coder:30b")
        result = tb.run_turn(provider, self._messages(self.LIMIT_CHARS), transport=fake)
        self.assertTrue(result.ok, result.error)
        self.assertEqual(len(fake.payloads), 1)
        self.assertNotIn("options", fake.payloads[0])

    def test_non_ollama_provider_is_not_refused_and_payload_is_unchanged(self):
        fake = FakeTransport(reply=OK_REPLY)
        provider = tb.TurnProvider("gateway", "http://127.0.0.1:8080/v1", "gpt-x")
        messages = self._messages(self.LIMIT_CHARS + 1)
        result = tb.run_turn(provider, messages, transport=fake)
        self.assertTrue(result.ok, result.error)
        self.assertEqual(fake.payloads[0]["messages"], messages)
        self.assertNotIn("options", fake.payloads[0])

    def test_usage_prompt_tokens_at_window_is_refused_as_exit_4(self):
        reply = {"choices": [{"message": {"content": "answer"}}], "usage": {"prompt_tokens": 4096}}
        provider = tb.TurnProvider("ollama", LOCAL_BASE, "qwen3-coder:30b")
        result = tb.run_turn(provider, self._messages(10), transport=FakeTransport(reply=reply))
        self.assertFalse(result.ok)
        self.assertEqual(result.exit_code, 4)
        self.assertEqual(result.text, "")
        self.assertTrue(result.error.startswith("ollama: window:"), result.error)


class DeclaredProviderGuardTests(unittest.TestCase):
    """Ruling 3 on the one-shot route: the provider name is the declaration. Only "ollama" is guarded."""

    def test_declared_other_provider_on_port_11434_is_not_guarded(self):
        fake = FakeTransport(reply=OK_REPLY)
        provider = tb.TurnProvider("gateway", LOCAL_BASE, "gpt-x")
        messages = [{"role": "user", "content": "a" * 22220}]
        result = tb.run_turn(provider, messages, transport=fake)
        self.assertTrue(result.ok, result.error)
        self.assertEqual(len(fake.payloads), 1)

    def test_declared_ollama_on_port_11434_is_still_guarded(self):
        fake = FakeTransport(reply=OK_REPLY)
        provider = tb.TurnProvider("ollama", LOCAL_BASE, "gpt-x")
        messages = [{"role": "user", "content": "a" * 22220}]
        result = tb.run_turn(provider, messages, transport=fake)
        self.assertEqual(fake.payloads, [])
        self.assertEqual(result.exit_code, 4)
        self.assertTrue(result.error.startswith("ollama: window:"), result.error)


if __name__ == "__main__":
    unittest.main()
