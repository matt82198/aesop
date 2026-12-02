#!/usr/bin/env python3
"""OpenAI-compatible backend driver for aesop.

Implements AgentDriver for any OpenAI Chat Completions-COMPATIBLE endpoint
(e.g., OpenRouter, Together, local Ollama). Parameterized by base_url and
model, supporting optional custom API key environment variable.

REUSES Phase 2 CodexDriver execution contract (file injection, JSON schema,
full-file replacement, ownership enforcement, verification tier 2/3) but
overrides only the transport wiring and model resolution.

stdlib-only, ASCII-only, Windows + Linux safe.
"""

import json
import math
import os
import sys
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

# Add driver to path for imports if needed.
DRIVER_DIR = Path(__file__).resolve().parent
if str(DRIVER_DIR) not in sys.path:
    sys.path.insert(0, str(DRIVER_DIR))

from agent_driver import DriverCapabilities  # noqa: E402
from backend_config import (  # noqa: E402
    validate_base_url,
    validate_is_local_base_url,
)
from activity_feed import observe_transport  # noqa: E402
from codex_driver import CodexDriver  # noqa: E402
from openai_transport import _AuthStripRedirectHandler, MAX_RESPONSE_SIZE  # noqa: E402
from turn_context import DENSE_CHARS_PER_TOKEN, OLLAMA_REPLY_RESERVE, WindowRefusal, reported_count  # noqa: E402

# Window of Ollama's OpenAI-compatible /v1 route. Source: driver/turn_context.py:8-9 (the /v1 route IGNORES
# num_ctx and runs at 4096 tokens, silently cutting the START of longer input; finding f-db2dd2fa). This is
# the window applied to every Ollama-targeted request on this route; it is deliberately NOT the 32768 bucket
# of the native /api/chat route (turn_context.OLLAMA_NUM_CTX_MAX).
OLLAMA_V1_FIXED_WINDOW = 4096
# OLLAMA_REPLY_RESERVE (imported above from driver/turn_context.py:40, 1024 tokens) is the reply reserve when the
# request omits max_tokens.
# Ollama's documented default listen address and port (OLLAMA_HOST default 127.0.0.1:11434).
OLLAMA_DEFAULT_PORT = 11434


# The window refusal is one exception type (turn_context.WindowRefusal), so every retry and fallback loop can
# recognise it and re-raise it at once. The old name is kept as an alias for existing importers.
OllamaWindowRefusal = WindowRefusal


def is_ollama_base_url(base_url) -> bool:
    """True when base_url is treated as an Ollama server, for an endpoint with NO declaration (ruling 3).

    A declaration decides first (guard_ollama_v1 `ollama`: True or False). Only when the config declares no
    provider are these signals used, and any one of them is enough:
      - port 11434 (Ollama's default listen port) on any host, loopback or not (so a non-Ollama service on that port
        is guarded too when it is undeclared);
      - a hostname containing "ollama", case-insensitive (ollama.internal, ollama-proxy.example.com).
    A base_url that cannot be parsed is treated as Ollama (fail closed: the guard can only refuse more).
    Remaining limit: an undeclared Ollama server on another port with no "ollama" in its hostname is not guarded.
    """
    try:
        parsed = urlparse(base_url)
        host = (parsed.hostname or "").lower()
        port = parsed.port
    except (ValueError, TypeError, AttributeError):
        return True
    return port == OLLAMA_DEFAULT_PORT or "ollama" in host


def _reject_non_text_parts(messages) -> None:
    """Refuse any content part that is not a text part (ruling 1, fail closed).

    An image or other non-text part carries data this route cannot size from characters, so the request is refused
    before any request is sent. No earlier code path rejects these parts on the OpenAI-compatible route.
    """
    for message in messages:
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, list):
            continue
        for part in content:
            if not (isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str)):
                raise WindowRefusal(
                    "non-text parts cannot be sized on this route, so the request is refused before it is sent. "
                    f"The OpenAI-compatible Ollama route has a fixed window of {OLLAMA_V1_FIXED_WINDOW} tokens. "
                    "Use the native Ollama route (/api/chat) for this input, or send text parts only."
                )


def _estimate_tokens(payload) -> int:
    """Conservative (2 characters per token) estimate of the whole request (ruling 1).

    The estimate is ceil(len(json.dumps(payload)) / 2). json.dumps with default arguments is exactly the body
    make_openai_compatible_transport POSTs, so every field the server tokenizes is counted: all messages and roles,
    content in any form, tool_calls and their arguments, tool results, names, the tools/functions schema,
    response_format and system text. The serialized body is a superset of the messages and tools members, so it
    cannot under-count them, and JSON escaping only adds characters. Counting message content alone under-counted a
    30000-character tool_calls argument as 202 characters (review section A).
    """
    messages = payload.get("messages") if isinstance(payload, dict) else None
    if isinstance(messages, list):
        _reject_non_text_parts(messages)
    return math.ceil(len(json.dumps(payload)) / DENSE_CHARS_PER_TOKEN)


def _reply_reserve(payload) -> int:
    """Use the default for an omitted limit, or validate the supplied positive integer."""
    value = payload.get("max_tokens", OLLAMA_REPLY_RESERVE)
    if isinstance(value, float) and value.is_integer() and value > 0:
        return int(value)
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    raise WindowRefusal(f"max_tokens {value!r} must be a positive integer")


def _usage_prompt_tokens(reply):
    """The raw usage.prompt_tokens of a reply (any JSON type), or None when the reply has no usage object."""
    usage = reply.get("usage") if isinstance(reply, dict) else None
    return usage.get("prompt_tokens") if isinstance(usage, dict) else None


def _reserve_refusal(reserve: int) -> str:
    return (
        f"max_tokens {reserve} is at or over the window {OLLAMA_V1_FIXED_WINDOW}, so no input fits and every request "
        f"is refused. The OpenAI-compatible Ollama route has a fixed window of {OLLAMA_V1_FIXED_WINDOW} tokens and the "
        f"reply must fit inside it: lower max_tokens below {OLLAMA_V1_FIXED_WINDOW}, or use the native Ollama route "
        "(/api/chat, which `aesop ask` and the chat TUI use)."
    )


def _pre_request_refusal(estimate: int, reserve: int) -> str:
    return (
        f"input ~{estimate} tokens ({DENSE_CHARS_PER_TOKEN} characters per token) plus a reply reserve of {reserve} "
        f"tokens is over the window {OLLAMA_V1_FIXED_WINDOW}. The OpenAI-compatible Ollama route has a fixed window of "
        f"{OLLAMA_V1_FIXED_WINDOW} tokens and ignores num_ctx, so the start of longer input is cut and the "
        "answer would cover only part of it. Use the native Ollama route (/api/chat, which `aesop ask` and the "
        "chat TUI use) instead, or a smaller input."
    )


def _post_response_refusal(count) -> str:
    shown = "Infinity" if count == math.inf else str(math.trunc(count))
    return (
        f"the reply reports prompt_tokens {shown}, at or over the window {OLLAMA_V1_FIXED_WINDOW}. "
        "The OpenAI-compatible Ollama route has a fixed window and cut the input, so the answer is refused. "
        "Use the native Ollama route (/api/chat) instead, or a smaller input."
    )


def guard_ollama_v1(transport, base_url, *, ollama: Optional[bool] = None):
    """Wrap a transport with the fixed-window check for Ollama's /v1 route (findings f-c850a8af).

    Ruling 3: an explicit declaration decides. `ollama` True guards the route on any base_url; `ollama` False leaves
    it unguarded on any base_url (a declared non-Ollama provider, even on port 11434 or an "ollama" hostname).
    With `ollama` None (no declaration) is_ollama_base_url(base_url) decides. An unguarded route gets the transport
    back unchanged (same object). For a guarded route:
      1. before any request, a max_tokens at or over the window raises WindowRefusal (every request is refused,
         with the reason and the fix in the message); otherwise the estimate of the whole serialized request plus
         the reply reserve (a positive integral max_tokens, default OLLAMA_REPLY_RESERVE) over OLLAMA_V1_FIXED_WINDOW
         raises WindowRefusal with zero calls to the inner transport; non-text content parts are refused the same way;
      2. after the response, a usage.prompt_tokens that is a usable count at or over the window (a finite number, a
         numeric string, or +Infinity; see turn_context.reported_count) raises WindowRefusal. Any other usage value,
         or no usage, returns the reply unchanged (the pre-request check already ran). Nothing here raises for a
         malformed usage value.
    """
    guard = is_ollama_base_url(base_url) if ollama is None else bool(ollama)
    if not guard:
        return transport

    def guarded(payload: dict) -> dict:
        reserve = _reply_reserve(payload)
        if reserve >= OLLAMA_V1_FIXED_WINDOW:
            raise WindowRefusal(_reserve_refusal(reserve))
        if isinstance(payload.get("max_tokens"), float):
            payload = dict(payload, max_tokens=reserve)
        estimate = _estimate_tokens(payload)
        if estimate + reserve > OLLAMA_V1_FIXED_WINDOW:
            raise WindowRefusal(_pre_request_refusal(estimate, reserve))
        reply = transport(payload)
        count = reported_count(_usage_prompt_tokens(reply))
        if count is not None and (count == math.inf or count >= OLLAMA_V1_FIXED_WINDOW):
            raise WindowRefusal(_post_response_refusal(count))
        return reply

    return guarded


def make_openai_compatible_transport(
    base_url: str,
    api_key_env: str = "OPENAI_API_KEY",
    timeout_s: float = 120.0,
    is_local: bool = False,
    ignore_env_proxy: bool = False,
):
    """Factory function: return a transport callable for an OpenAI-compatible endpoint.

    Args:
        base_url: e.g. "https://openrouter.ai/api/v1", "http://localhost:11434/v1"
        api_key_env: environment variable name for the API key (default "OPENAI_API_KEY")
        timeout_s: HTTP timeout in seconds
        is_local: if True, a missing API key is replaced by a dummy Bearer
            instead of raising. Requires a loopback base_url (validated here):
            the key waiver keys off this VALIDATED flag, never off the URL
            text (a substring check is spoofable, e.g. "localhost.attacker.example").
        ignore_env_proxy: if True, HTTP(S)_PROXY / ALL_PROXY environment
            variables are ignored for this transport (an empty ProxyHandler
            is installed). Default False keeps urllib's env-proxy behavior.

    Returns:
        A transport callable (payload dict) -> dict matching the CodexDriver contract.

    Raises:
        ValueError: if is_local=True with a non-loopback base_url.
        RuntimeError: at call time, if the API key env var is not set and
            is_local is False (no URL-based waiver).
    """
    import urllib.error
    import urllib.request

    # is_local waives the key requirement, so pin it to loopback at the
    # factory too (defense in depth for direct factory callers).
    if is_local:
        validate_is_local_base_url(base_url)

    def transport(payload: dict) -> dict:
        """POST to the OpenAI-compatible endpoint via urllib."""
        # For validated-local endpoints the API key may be unused/dummy; for
        # everything else it is required. The waiver is gated on the
        # loopback-validated is_local flag ONLY -- never on the URL text.
        retrieved_key = os.environ.get(api_key_env)
        if not retrieved_key and not is_local:
            raise RuntimeError(
                f"{api_key_env} environment variable is not set, and "
                f"base_url '{base_url}' is not a validated local endpoint "
                f"(is_local). Set {api_key_env} before running, set "
                f"is_local=True for a loopback endpoint, or use a "
                f"FakeTransport in tests."
            )

        # Use dummy key for local Ollama if not set.
        if not retrieved_key:
            retrieved_key = "local-only"

        endpoint = f"{base_url}/chat/completions"

        # Build the HTTP request.
        payload_json = json.dumps(payload)
        request = urllib.request.Request(
            endpoint,
            data=payload_json.encode("utf-8"),
            headers={
                "Authorization": f"Bearer {retrieved_key}",
                "Content-Type": "application/json",
            },
        )

        try:
            # POST with hard timeout.
            # Create a custom opener with auth-stripping redirect handler.
            # This prevents Authorization header leakage on cross-origin redirects.
            handlers = [_AuthStripRedirectHandler()]
            if ignore_env_proxy:
                handlers.insert(0, urllib.request.ProxyHandler({}))
            opener = urllib.request.build_opener(*handlers)
            with opener.open(request, timeout=timeout_s) as response:
                status = response.status
                # Cap response read at MAX_RESPONSE_SIZE bytes before parsing.
                # Read MAX_RESPONSE_SIZE+1 bytes to detect if response exceeds limit.
                body_bytes = response.read(MAX_RESPONSE_SIZE + 1)
                if len(body_bytes) > MAX_RESPONSE_SIZE:
                    raise RuntimeError(
                        f"Response size limit exceeded: {len(body_bytes)} bytes > "
                        f"{MAX_RESPONSE_SIZE} bytes ({MAX_RESPONSE_SIZE // 1024}KB). "
                        f"The response is too large."
                    )
                body = body_bytes.decode("utf-8")

            # Classify non-2xx as an error.
            if not (200 <= status < 300):
                raise RuntimeError(
                    f"OpenAI-compatible API returned HTTP {status}: {body[:200]}"
                )

            return json.loads(body)

        except urllib.error.URLError as exc:
            raise RuntimeError(f"OpenAI-compatible API request failed: {exc}") from exc
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"OpenAI-compatible API returned invalid JSON: {exc}") from exc

    return transport


class OpenAICompatibleDriver(CodexDriver):
    """AgentDriver for OpenAI-Chat-Completions-COMPATIBLE endpoints.

    Supports OpenRouter, Together, local Ollama, and any service offering
    OpenAI-compatible endpoints. Configurable base_url, model, and API key env var.

    REUSES CodexDriver's Phase 2 execution contract entirely (file injection,
    JSON schema validation with retry, full-file replacement, ownership enforcement).
    Overrides only:
      - resolve_model: returns the configured model (not a role map)
      - transport construction: points urllib at the configured base_url
      - probe_capabilities: honest reporting of verification tier (2 for hosted, 3 for local small)
    """

    name = "openai-compatible"

    def __init__(
        self,
        base_url: str,
        model: str,
        api_key_env: str = "OPENAI_API_KEY",
        is_local: bool = False,
        model_map: Optional[dict] = None,
        transport: Optional[callable] = None,
        now: Optional[callable] = None,
        max_owned_bytes: int = 200_000,
        max_retries: int = 2,
        timeout_s: float = 120.0,
        allow_unverified_models: bool = False,
        ollama: Optional[bool] = None,
    ):
        """Initialize the OpenAI-compatible driver.

        Args:
            base_url: OpenAI-compatible endpoint URL (e.g., https://openrouter.ai/api/v1)
            model: Model ID to use (e.g., "gpt-4-turbo" on OpenRouter, "neural-chat" on Ollama)
            api_key_env: Environment variable name for API key (default "OPENAI_API_KEY").
                For local Ollama, can be unused/dummy.
            is_local: If True, marks this as a local/small model and sets verification tier to 3.
                Default False (hosted models -> tier 2). Requires a loopback base_url
                (localhost/127.0.0.1/::1): is_local disables the key requirement, so a
                remote base_url is rejected at construction (ValueError).
            model_map: Optional role-to-model mapping for setup/verify roles (default=None, uses role-based fallback).
            transport: Optional injectable transport callable for testing (default=None, builds from base_url).
            now: callable returning time.time() for testing (default=time.time).
            max_owned_bytes: max total bytes of owned files (default 200KB).
            max_retries: max in-turn retries on malformed JSON (default 2).
            timeout_s: HTTP timeout in seconds (default 120).
            ollama: The config's declaration of the provider (build_driver: True for provider "ollama", False for
                any other declared provider, None when no provider is declared). A declaration decides: True guards
                the fixed /v1 window, False does not. None falls back to is_ollama_base_url(base_url). Default None.
        """
        # SSRF guard: validate base_url UNCONDITIONALLY at construction
        # (parity with OpenAICompatibleOrchestratorBackend.__init__), so a
        # direct construction with a private/link-local address fails even
        # when the config-layer checks were bypassed.
        validate_base_url(base_url)
        # is_local disables the API-key requirement, so it must be pinned to
        # a loopback base_url (parity with the orchestrator seat + config
        # layer): is_local + remote would ship prompts with a dummy Bearer.
        if is_local:
            validate_is_local_base_url(base_url)
        self._base_url = base_url
        self._model = model
        self._api_key_env = api_key_env
        self._is_local = is_local

        # Build the transport if not provided (for testing).
        if transport is None:
            transport = make_openai_compatible_transport(
                base_url=base_url,
                api_key_env=api_key_env,
                timeout_s=timeout_s,
                is_local=is_local,
            )

        # If no model_map provided, use a simple single-model fallback.
        # All roles use the same model.
        if model_map is None:
            model_map = {}

        # json_schema guard (CodexDriver init-time check) must see the
        # CONFIGURED model, not the role-default map this driver never uses.
        # Hosted: every role maps to the configured model so the guard checks it.
        # Local (is_local): status quo -- the guard is not applied to the
        # configured model (contract for local back ends is unresolved; see
        # lane report), so the local path is waived via allow_unverified_models.
        if is_local:
            guard_map = model_map
            guard_allow = True
        else:
            guard_map = {role: model for role in ("worker", "setup", "verify")}
            guard_map.update(model_map)
            guard_allow = allow_unverified_models

        # Initialize CodexDriver with the transport.
        # CodexDriver's __init__ will merge model_map with defaults.
        super().__init__(
            model_map=guard_map,
            transport=transport,
            now=now,
            max_owned_bytes=max_owned_bytes,
            max_retries=max_retries,
            timeout_s=timeout_s,
            allow_unverified_models=guard_allow,
        )
        # Fixed-window check for Ollama's /v1 route (ruling 1/2): lives here, the lowest shared point, so every
        # caller of this driver is covered. Non-Ollama base_urls get the transport back unchanged.
        self._transport = guard_ollama_v1(self._transport, base_url, ollama=ollama)
        # Mirror every model call to the shared activity feed (driver/activity_feed.py).
        # Wrapping the transport keeps the reply and any raised exception unchanged.
        self._transport = observe_transport(self._transport)

    def probe_capabilities(self) -> DriverCapabilities:
        """Honest capability matrix for OpenAI-compatible backend.

        Reuses CodexDriver tier 2 (hosted strong models like OpenRouter GPT-4)
        or tier 3 (local small models like Ollama neural-chat) based on is_local.

        Same contract as CodexDriver:
          - No native parallelism (orchestrator provides external loop).
          - No worker filesystem/shell (orchestrator injects + runs).
          - Structured output via JSON schema.
          - No worktree isolation (temp-dir).
          - Honest tool-use accuracy (lower for local small models).
        """
        if self._is_local:
            # Local/small model: Tier 3 (higher verification burden).
            # Tool-use accuracy lower than hosted models.
            accuracy = 0.80
            tier = 3
            notes = (
                "Local/small open model (e.g., Ollama neural-chat). Tier 3: "
                "validate all output, heavy spot-check, adversarial review required. "
                "Orchestrator-managed backend: no parallelism, no worker filesystem/shell."
            )
        else:
            # Hosted strong model (e.g., OpenRouter GPT-4): Tier 2.
            # Better accuracy than local models but lower than Claude.
            accuracy = 0.92
            tier = 2
            notes = (
                "Hosted OpenAI-compatible backend (e.g., OpenRouter, Together). "
                "Tier 2: validate all JSON, ~50% spot-check, adversarial review. "
                "Orchestrator-managed backend: no parallelism, no worker filesystem/shell."
            )

        return DriverCapabilities(
            name=f"{self.name} ({self._model})",
            parallel_dispatch=False,  # no native async; orchestrator loops
            worker_filesystem_access=False,  # orchestrator injects files
            worker_shell_access=False,  # orchestrator runs tests
            structured_output=True,  # JSON schema + response_format
            worktree_isolation=False,  # temp-dir fallback; no git
            native_cost_tracking=True,  # most endpoints report usage
            native_stall_detection=False,  # orchestrator times out
            tool_use_accuracy=accuracy,
            recommended_verification_tier=tier,
            available_models=(self._model,),
            notes=notes,
        )

    def resolve_model(self, role: str) -> str:
        """Resolve an abstract role to the configured model.

        For an OpenAI-compatible endpoint, always use the configured model.
        This overrides CodexDriver's role-based model mapping since we're a
        single-model adapter (all roles use the same model).

        Args:
            role: abstract role (worker/setup/verify)

        Returns:
            The configured model string (same for all roles).
        """
        # Always use self._model for OpenAI-compatible drivers.
        # They target a single endpoint/model, unlike CodexDriver which can
        # vary models by role (worker=gpt-3.5, setup/verify=gpt-4).
        return self._model
