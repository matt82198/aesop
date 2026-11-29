#!/usr/bin/env python3
"""Context-window sizing for turns sent to Ollama (TUI driver plan, phase P3).

PURPOSE: this artifact exists to make the aesop chat TUI, aesop ask and
codex/gemini/agy run every turn through the aesop driver (one turn engine;
the pipe is the product); status: real

Ollama's OpenAI-compatible `/v1` route ignores `num_ctx` and runs at 4096
tokens, silently cutting the START of long input (finding f-db2dd2fa: wrong
data shown to the user). A provider with id or type `ollama` is therefore sent
to the native `/api/chat` route with an explicit `options.num_ctx`.

- The window is a bucket (default 8192 / 16384 / 32768; override with
  `num_ctx_buckets`), the smallest one that holds the prompt estimate plus a
  reply reserve, after filtering to `num_ctx_max` and `model_max_ctx`.
- It is sticky: Ollama reloads the model whenever `num_ctx` changes, so per
  process and per (provider, base_url, model) a request never sends a smaller
  window than the last one. A growth is announced once.
- Fail closed (finding f-c850a8af): the conservative estimate counts
  DENSE_CHARS_PER_TOKEN (2) characters per token. When that estimate plus the
  reply reserve fits no bucket, the turn is REFUSED (`plan.refusal`) before any
  request is sent. A truncated view is never answered. The window for a
  dense-but-fitting input is raised to the bucket the conservative estimate needs.

This is a port of sizeOllamaContext and the sticky logic in chat/harness.mjs.
Both sides run tests/fixtures/num-ctx-cases.json, so they cannot drift.
Lengths are UTF-16 code units, as JavaScript counts them.

stdlib-only, ASCII-only, Windows + Linux safe.
"""

import math
import re
import threading
from dataclasses import dataclass
from typing import Optional

CHARS_PER_TOKEN = 3.5
# Conservative density for the fail-closed check (finding f-c850a8af). Sizing keeps CHARS_PER_TOKEN.
DENSE_CHARS_PER_TOKEN = 2
OLLAMA_REPLY_RESERVE = 1024
OLLAMA_NUM_CTX_MAX = 32768
OLLAMA_NUM_CTX_BUCKETS = (8192, 16384, 32768)


class WindowRefusal(RuntimeError):
    """A turn refused because a fixed window would cut its input (finding f-c850a8af). Final, never a retry.

    The message always starts `ollama: window:`. It is raised by the fixed-window guard and by the usage backstop
    of the OpenAI-compatible /v1 route. Every retry or fallback loop re-raises it at once: codex_driver's transport
    retry loop does not retry it, and turn_engine never sends the turn on to another provider after it.
    """

    def __init__(self, reason: str):
        super().__init__(f"ollama: window: {reason}")
        self.reason = reason


@dataclass(frozen=True)
class SizedContext:
    """The window chosen for one request."""

    num_ctx: int
    prompt_tokens: int
    truncates: bool
    cap: int


@dataclass(frozen=True)
class ContextPlan:
    """What to send (`num_ctx`), what to tell the user (`notes`, in order), and whether to refuse.

    `refusal` is the reason the turn must not be sent; when set, `num_ctx` is the largest window.
    """

    num_ctx: int
    notes: tuple
    refusal: Optional[str] = None


def declared_ollama(value) -> Optional[bool]:
    """The one normalisation of a declared provider name (PR 1512 round 3), used by every caller.

    The text is stripped of surrounding whitespace and case-folded. "ollama", "Ollama" and " OLLAMA " are Ollama
    (True). An empty or whitespace-only string, or no value at all, is NOT a declaration (None): the host and port
    rules decide, as when the field is absent. Any other non-empty string is a declared other provider (False), the
    intended opt-out from the fixed /v1 window guard.
    """
    if not isinstance(value, str):
        return None
    text = value.strip().casefold()
    if text == "":
        return None
    return text == "ollama"


def is_ollama(entry: dict) -> bool:
    """True for the Ollama provider (id or type `ollama`, declared per declared_ollama), which uses the native /api/chat route."""
    return declared_ollama(entry.get("id")) is True or declared_ollama((entry.get("raw") or {}).get("type")) is True


def js_length(value) -> int:
    """`String(value).length` in JavaScript: UTF-16 code units."""
    if isinstance(value, str):
        text = value
    elif value is None:
        text = "null"
    elif isinstance(value, bool):
        text = "true" if value else "false"
    else:
        text = str(value)
    return len(text.encode("utf-16-le", errors="surrogatepass")) // 2


def _js_number(value) -> float:
    """JavaScript `Number(value)` for config values; NaN when it is not a number."""
    if isinstance(value, bool):
        return 1.0 if value else 0.0
    if isinstance(value, (int, float)):
        return float(value)
    if value is None:
        return 0.0
    if isinstance(value, str):
        text = value.strip()
        if text == "":
            return 0.0
        try:
            return float(text)
        except ValueError:
            return math.nan
    return math.nan


def _positive(value):
    """`Number(value) > 0 ? Math.floor(Number(value)) : None`."""
    number = _js_number(value)
    if math.isfinite(number) and number > 0:
        return math.floor(number)
    return None


def _window_buckets(raw):
    """The cap and the ascending buckets a provider may use (filtered by num_ctx_max and model_max_ctx)."""
    cap = _positive(raw.get("num_ctx_max")) or OLLAMA_NUM_CTX_MAX
    model_max = _positive(raw.get("model_max_ctx"))
    if model_max is not None:
        cap = min(cap, model_max)
    configured = raw.get("num_ctx_buckets")
    custom = [b for b in (_positive(v) for v in configured) if b is not None] if isinstance(configured, list) else []
    source = custom if custom else OLLAMA_NUM_CTX_BUCKETS
    buckets = sorted({b for b in source if b <= cap})
    if not buckets:
        buckets = [cap]
    return cap, buckets


def _total_chars(messages) -> int:
    return sum(js_length(message.get("content") if isinstance(message, dict) else None) for message in messages)


def size_ollama_context(messages, raw=None) -> SizedContext:
    """Choose the context window for one request to Ollama (estimate at CHARS_PER_TOKEN)."""
    raw = raw or {}
    prompt_tokens = math.ceil(_total_chars(messages) / CHARS_PER_TOKEN)
    cap, buckets = _window_buckets(raw)
    need = prompt_tokens + OLLAMA_REPLY_RESERVE
    num_ctx = next((b for b in buckets if b >= need), buckets[-1])
    return SizedContext(num_ctx=num_ctx, prompt_tokens=prompt_tokens, truncates=prompt_tokens > num_ctx, cap=cap)


def conservative_tokens(messages) -> int:
    """Token estimate at DENSE_CHARS_PER_TOKEN: dense text (hex, base64, minified code) tokenizes far denser
    than CHARS_PER_TOKEN, so this is the density the fail-closed check must hold for."""
    return math.ceil(_total_chars(messages) / DENSE_CHARS_PER_TOKEN)


def refusal_reason(estimate: int, window: int) -> str:
    """The user-facing reason for an input that does not fit the largest window (finding f-c850a8af)."""
    return (
        f"input ~{estimate} tokens ({DENSE_CHARS_PER_TOKEN} characters per token) does not fit the model window {window}; "
        "the answer would cover only part of the input. Use a smaller input, or a model with a bigger context window."
    )


_NUMERIC_TEXT_RE = re.compile(r"[+-]?(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
_INFINITY_TEXT_RE = re.compile(r"\+?inf(?:inity)?", re.IGNORECASE)


def reported_count(value):
    """The server-reported prompt count as a number, or None when it is no usable count (PR 1512 round 3).

    A number is that number, +Infinity included (it refuses). NaN, negatives (-Infinity included) are no usable
    count. A string denotes the number it reads as: "+Infinity", "Infinity", "inf" and any decimal literal that
    overflows to infinity ("1e400") are +Infinity; a finite decimal is that number; a negative, NaN or any other
    text is no usable count. Booleans, lists, objects and null are no usable count. Nothing here raises.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        if isinstance(value, float) and math.isnan(value):
            return None
        return value if value >= 0 else None
    if isinstance(value, str):
        text = value.strip()
        if _INFINITY_TEXT_RE.fullmatch(text):
            return math.inf
        if not _NUMERIC_TEXT_RE.fullmatch(text):
            return None
        number = float(text)
        if number == math.inf:
            return math.inf
        return number if math.isfinite(number) and number >= 0 else None
    return None


def reported_window_refusal(prompt_tokens, num_ctx) -> Optional[str]:
    """The reason to refuse a reply whose server-reported prompt count fills the window it was sent with.

    Ollama reports the prompt tokens it actually evaluated (`prompt_eval_count`, or `usage.prompt_tokens`).
    A count at or above `num_ctx` means the window was full, so truncation cannot be ruled out and the
    answer is refused (backstop to the estimate, finding f-c850a8af). +Infinity refuses too. None when the
    count is absent, not usable (see reported_count) or comfortably below the window.
    """
    count = reported_count(prompt_tokens)
    if count is None:
        return None
    if count == math.inf:
        shown = "Infinity"
    elif count < num_ctx:
        return None
    else:
        shown = str(math.trunc(count))
    return (
        f"server reported a full window ({shown} prompt tokens >= num_ctx {num_ctx}); "
        "the answer may cover only part of the input. Use a smaller input, or a model with a bigger context window."
    )


class ContextSizer:
    """Sticky window memory: per (provider, base_url, model) the window only grows.

    One instance lives for the process (DEFAULT_SIZER), so a one-shot turn gets
    bucketing only and a serve session gets the sticky behaviour.
    """

    def __init__(self):
        self._last = {}
        self._lock = threading.Lock()

    def plan(self, provider_id: str, base: str, model: str, messages, raw=None) -> ContextPlan:
        """Return the window to send and the lines to show, and remember the window.

        A refused plan changes nothing: no window is remembered, so the model is not reloaded.
        """
        raw = raw or {}
        _, buckets = _window_buckets(raw)
        estimate = conservative_tokens(messages)
        fitting = [b for b in buckets if b >= estimate + OLLAMA_REPLY_RESERVE]
        if not fitting:
            return ContextPlan(num_ctx=buckets[-1], notes=(), refusal=refusal_reason(estimate, buckets[-1]))
        sized = size_ollama_context(messages, raw)
        num_ctx = max(sized.num_ctx, fitting[0])
        notes = []
        key = f"{provider_id}|{base}|{model}"
        with self._lock:
            last = self._last.get(key)
            if last is not None and num_ctx < last and last <= sized.cap:
                num_ctx = last
            elif last is not None and num_ctx > last:
                notes.append(f"growing model window to {num_ctx} (Ollama reloads the model; this can take ~20 s)")
            self._last[key] = num_ctx
        return ContextPlan(num_ctx=num_ctx, notes=tuple(notes))


DEFAULT_SIZER = ContextSizer()
