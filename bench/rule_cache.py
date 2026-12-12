"""Failure-keyed rule cache for the teaching-loop benchmark harness.

Stores rules only after a failure of that kind is observed and replays them
only when the same failure signature recurs. Standard library only.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any

_TEST_FILE_RE = re.compile(r"(?:test_[A-Za-z0-9_]+|[A-Za-z0-9_]+_test)\.py")

_DOUBLE_QUOTED_ABS_PATH_RE = re.compile(
    r'"((?:\\\\\?\\)?[A-Za-z]:[\\/][^"\n]+|/(?:[^"/\n]+/)+[^"\n]*|/(?:tmp|var|home|Users|opt|etc|usr|private|mnt|root))"'
)
_SINGLE_QUOTED_ABS_PATH_RE = re.compile(
    r"'((?:\\\\\?\\)?[A-Za-z]:[\\/][^'\n]+|/(?:[^'/\n]+/)+[^'\n]*|/(?:tmp|var|home|Users|opt|etc|usr|private|mnt|root))'"
)
_UNQUOTED_WIN_PATH_RE = re.compile(
    r'(?:\\\\\?\\)?[A-Za-z]:[\\/][^\s"\'():,;<>|*?\n]*'
)
_UNQUOTED_POSIX_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_.\-:/<>])/(?:(?:tmp|var|home|Users|opt|etc|usr|private|mnt|root|proc|sys|dev)\b(?:/[A-Za-z0-9._-]+)*|(?:[A-Za-z0-9._-]+/)+[A-Za-z0-9._-]*)"
)

_AT_HEX_ADDR_RE = re.compile(r"(?<=\bat )0x[0-9a-fA-F]+\b")
_HEX_ADDR_RE = re.compile(r"\b0x[0-9a-fA-F]{6,}\b")

_PYTEST_USER_TMP_RE = re.compile(r"\bpytest-of-[A-Za-z0-9_-]+\b")
_PYTEST_NUM_TMP_RE = re.compile(r"\bpytest-\d+\b")
_TMP_DELIM_RE = re.compile(r"\b(?:tmp|temp|tmpdir|tempdir)[_-][A-Za-z0-9_-]+\b", re.IGNORECASE)
_TMP_SUFFIX_RE = re.compile(r"\btmp[a-z0-9_]{5,}\b", re.IGNORECASE)
_TEMP_NUM_RE = re.compile(r"\btemp[0-9][A-Za-z0-9_-]*\b", re.IGNORECASE)

_ISO_TS_RE = re.compile(
    r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?\b"
)
_CLOCK_DUR_RE = re.compile(r"\b\d{1,2}:\d{2}:\d{2}(?:\.\d+)?\b")
_UNIT_DUR_RE = re.compile(
    r"\b\d+(?:\.\d+)?\s*(?:ns|us|µs|ms|msec|msecs|milliseconds?|sec|secs|seconds?|mins?|minutes?)\b",
    re.IGNORECASE,
)
_SEC_SHORT_RE = re.compile(r"\b\d+(?:\.\d+)?\s*s\b", re.IGNORECASE)

_LINE_WORD_RE = re.compile(r"\b[Ll]ine\s+\d+\b")
_COLON_LINE_RE = re.compile(r"(?<=[A-Za-z0-9_>])(?::\d+)+\b")

_BANNER_EQ_RE = re.compile(r"={4,}")
_BANNER_US_RE = re.compile(r"_{4,}")
_BANNER_DASH_RE = re.compile(r"-{4,}")
_HSPACE_RE = re.compile(r"[ \t]+")


def _normalize_path(path_str: str) -> str:
    cleaned = path_str.replace("\\", "/").rstrip("/")
    base = cleaned.rsplit("/", 1)[-1] if "/" in cleaned else cleaned
    if _TEST_FILE_RE.fullmatch(base):
        return f"<PATH>/{base}"
    return "<PATH>"


def _replace_quoted_path(quote: str, match: re.Match[str]) -> str:
    inner = match.group(1)
    node_suffix = ""
    if "::" in inner:
        inner, rest = inner.split("::", 1)
        node_suffix = "::" + rest
    line_match = re.search(r"((?::\d+)+)$", inner)
    line_suffix = ""
    if line_match:
        line_suffix = line_match.group(1)
        inner = inner[: line_match.start()]
    return f"{quote}{_normalize_path(inner)}{line_suffix}{node_suffix}{quote}"


def failure_signature(exit_code: int, output: str) -> str:
    """Return a stable short identifier for a kind of failure."""
    code = int(exit_code)
    if not output or not output.strip():
        payload = f"exit:{code}"
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]

    text = output.replace("\r\n", "\n").replace("\r", "\n")

    text = _DOUBLE_QUOTED_ABS_PATH_RE.sub(lambda m: _replace_quoted_path('"', m), text)
    text = _SINGLE_QUOTED_ABS_PATH_RE.sub(lambda m: _replace_quoted_path("'", m), text)
    text = _UNQUOTED_WIN_PATH_RE.sub(lambda m: _normalize_path(m.group(0)), text)
    text = _UNQUOTED_POSIX_PATH_RE.sub(lambda m: _normalize_path(m.group(0)), text)

    text = _AT_HEX_ADDR_RE.sub("<ADDR>", text)
    text = _HEX_ADDR_RE.sub("<ADDR>", text)

    text = _PYTEST_USER_TMP_RE.sub("<TMP>", text)
    text = _PYTEST_NUM_TMP_RE.sub("<TMP>", text)
    text = _TMP_DELIM_RE.sub("<TMP>", text)
    text = _TMP_SUFFIX_RE.sub("<TMP>", text)
    text = _TEMP_NUM_RE.sub("<TMP>", text)

    text = _ISO_TS_RE.sub("<TIME>", text)
    text = _CLOCK_DUR_RE.sub("<TIME>", text)
    text = _UNIT_DUR_RE.sub("<TIME>", text)
    text = _SEC_SHORT_RE.sub("<TIME>", text)

    text = _LINE_WORD_RE.sub("line <LINE>", text)
    text = _COLON_LINE_RE.sub(":<LINE>", text)

    text = _BANNER_EQ_RE.sub("===", text)
    text = _BANNER_US_RE.sub("___", text)
    text = _BANNER_DASH_RE.sub("---", text)

    normalized = "\n".join(
        _HSPACE_RE.sub(" ", line).strip()
        for line in text.splitlines()
        if line.strip()
    )
    payload = f"exit:{code}\n{normalized}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _is_non_negative_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


class RuleCache:
    """JSONL-backed store of failure-keyed rules."""

    def __init__(self, path: str | os.PathLike[str]) -> None:
        self.path = Path(path)
        self._rules: list[dict[str, Any]] = []
        self._lookup_seq: int = 0
        self._corrupt_lines: int = 0
        self._loaded: bool = False
        self._last_saved_text: str | None = None
        if self.path.exists():
            self._sync_from_disk()

    def _sync_from_disk(self) -> None:
        if not self.path.exists():
            if not self._loaded:
                self._loaded = True
            return

        with open(self.path, "r", encoding="utf-8", errors="replace") as fh:
            raw = fh.read()

        if self._loaded and self._last_saved_text is not None and raw == self._last_saved_text:
            return

        parsed_rules: list[dict[str, Any]] = []
        seen_keys: dict[tuple[str, str], int] = {}
        corrupt_count = 0
        max_seq = self._lookup_seq

        for line in raw.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            try:
                obj = json.loads(stripped)
            except json.JSONDecodeError:
                corrupt_count += 1
                continue

            if not isinstance(obj, dict):
                corrupt_count += 1
                continue

            required_strs = ("id", "signature", "rule_text", "source_task")
            if not all(isinstance(obj.get(k), str) for k in required_strs):
                corrupt_count += 1
                continue

            fires = obj.get("fires")
            if not _is_non_negative_int(fires):
                corrupt_count += 1
                continue

            last_active_seq = obj.get("last_active_seq", 0)
            lookup_seq = obj.get("lookup_seq", 0)
            if not _is_non_negative_int(last_active_seq) or not _is_non_negative_int(lookup_seq):
                corrupt_count += 1
                continue

            if lookup_seq > max_seq:
                max_seq = lookup_seq
            if last_active_seq > max_seq:
                max_seq = last_active_seq

            key = (obj["signature"], obj["rule_text"])
            if key in seen_keys:
                existing = parsed_rules[seen_keys[key]]
                existing["fires"] = max(existing["fires"], fires)
                existing["last_active_seq"] = max(existing["last_active_seq"], last_active_seq)
                existing["lookup_seq"] = max(existing["lookup_seq"], lookup_seq)
                continue

            seen_keys[key] = len(parsed_rules)
            parsed_rules.append(
                {
                    "id": obj["id"],
                    "signature": obj["signature"],
                    "rule_text": obj["rule_text"],
                    "source_task": obj["source_task"],
                    "fires": fires,
                    "last_active_seq": last_active_seq,
                    "lookup_seq": lookup_seq,
                }
            )

        self._rules = parsed_rules
        self._corrupt_lines = corrupt_count
        self._lookup_seq = max_seq
        self._loaded = True
        self._last_saved_text = raw

    def _save(
        self,
        rules: list[dict[str, Any]] | None = None,
        lookup_seq: int | None = None,
    ) -> None:
        target_rules = self._rules if rules is None else rules
        target_seq = self._lookup_seq if lookup_seq is None else lookup_seq
        self.path.parent.mkdir(parents=True, exist_ok=True)
        lines: list[str] = []
        for rule in target_rules:
            row = {
                "id": rule["id"],
                "signature": rule["signature"],
                "rule_text": rule["rule_text"],
                "source_task": rule["source_task"],
                "fires": rule["fires"],
                "last_active_seq": rule["last_active_seq"],
                "lookup_seq": target_seq,
            }
            lines.append(json.dumps(row, ensure_ascii=False))
        content = ("\n".join(lines) + "\n") if lines else ""

        fd, tmp_name = tempfile.mkstemp(
            dir=str(self.path.parent),
            prefix=f".{self.path.name}.",
            suffix=".tmp",
        )
        fd_owned = False
        try:
            fh = os.fdopen(fd, "w", encoding="utf-8")
            fd_owned = True
            with fh:
                fh.write(content)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, self.path)
        except BaseException:
            if not fd_owned:
                try:
                    os.close(fd)
                except OSError:
                    pass
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

        self._last_saved_text = content

    def store(self, signature: str, rule_text: str, source_task: str) -> str:
        """Store a rule for signature and return its rule id without duplicating."""
        self._sync_from_disk()
        sig = str(signature)
        text = str(rule_text)
        task = str(source_task)

        for rule in self._rules:
            if rule["signature"] == sig and rule["rule_text"] == text:
                if not self.path.exists():
                    self._save()
                return rule["id"]

        digest = hashlib.sha256(f"{sig}\0{text}".encode("utf-8")).hexdigest()[:12]
        rule_id = f"rule-{digest}"
        new_rules = [
            *self._rules,
            {
                "id": rule_id,
                "signature": sig,
                "rule_text": text,
                "source_task": task,
                "fires": 0,
                "last_active_seq": self._lookup_seq,
                "lookup_seq": self._lookup_seq,
            },
        ]
        self._save(rules=new_rules, lookup_seq=self._lookup_seq)
        self._rules = new_rules
        return rule_id

    def lookup(self, signature: str) -> list[dict[str, Any]]:
        """Return rules matching signature, incrementing and persisting fire counts."""
        self._sync_from_disk()
        next_seq = self._lookup_seq + 1
        sig = str(signature)

        new_rules: list[dict[str, Any]] = []
        matched: list[dict[str, Any]] = []
        for rule in self._rules:
            updated = dict(rule)
            updated["lookup_seq"] = next_seq
            if updated["signature"] == sig:
                updated["fires"] += 1
                updated["last_active_seq"] = next_seq
                matched.append(
                    {
                        "id": updated["id"],
                        "signature": updated["signature"],
                        "rule_text": updated["rule_text"],
                        "source_task": updated["source_task"],
                        "fires": updated["fires"],
                    }
                )
            new_rules.append(updated)

        if self.path.exists() or new_rules:
            self._save(rules=new_rules, lookup_seq=next_seq)

        self._rules = new_rules
        self._lookup_seq = next_seq
        return matched

    def expire(self, max_idle_lookups: int) -> list[str]:
        """Drop rules that did not fire in the last max_idle_lookups lookups."""
        if not isinstance(max_idle_lookups, int) or isinstance(max_idle_lookups, bool) or max_idle_lookups < 0:
            raise ValueError("max_idle_lookups must be a non-negative integer")

        self._sync_from_disk()
        dropped_ids: list[str] = []
        kept: list[dict[str, Any]] = []

        for rule in self._rules:
            idle = self._lookup_seq - rule["last_active_seq"]
            if idle >= max_idle_lookups:
                dropped_ids.append(rule["id"])
            else:
                kept.append(rule)

        if dropped_ids and self.path.exists():
            self._save(rules=kept, lookup_seq=self._lookup_seq)

        self._rules = kept
        return dropped_ids

    def stats(self) -> dict[str, Any]:
        """Return summary statistics for cached rules and skipped corrupt lines."""
        self._sync_from_disk()
        return {
            "rule_count": len(self._rules),
            "total_fires": sum(rule["fires"] for rule in self._rules),
            "per_rule_fires": {rule["id"]: rule["fires"] for rule in self._rules},
            "corrupt_lines": self._corrupt_lines,
        }
