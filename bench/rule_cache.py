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
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

DEFAULT_LOCK_TIMEOUT_S = 10.0
DEFAULT_STALE_LOCK_AGE_S = 60.0
_LOCK_POLL_INTERVAL_S = 0.005
_IS_WINDOWS = os.name == "nt"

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
# Bare temp names are normalized only for the tmp/tmpdir prefixes and only when they carry
# a digit and a random-looking tail. The temp/tempdir prefixes are not normalized as bare
# tokens, so digit-bearing identifiers such as temp_file12 and temp12 stay distinct.
# Real temp paths are still normalized by the path rules above. Known limit: a tmp-prefixed
# identifier with a digit tail (tmp_file12) collapses like tmp_abc123, which the existing
# tests pin as one signature.
_TMP_DELIM_RE = re.compile(
    r"\b(?:tmp|tmpdir)[_-](?=[A-Za-z0-9_-]*[0-9])[A-Za-z0-9_-]{6,}\b",
    re.IGNORECASE,
)
_TMP_SUFFIX_RE = re.compile(r"\btmp(?=[a-z0-9_]*[0-9])[a-z0-9_]{5,}\b", re.IGNORECASE)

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
# Line numbers only after a file extension (pkg/parser.py:42), so status:500 stays distinct.
_COLON_LINE_RE = re.compile(r"(\.[A-Za-z][A-Za-z0-9]{0,7}):\d+(?::\d+)*\b")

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

    text = _ISO_TS_RE.sub("<TIME>", text)
    text = _CLOCK_DUR_RE.sub("<TIME>", text)
    text = _UNIT_DUR_RE.sub("<TIME>", text)
    text = _SEC_SHORT_RE.sub("<TIME>", text)

    text = _LINE_WORD_RE.sub("line <LINE>", text)
    text = _COLON_LINE_RE.sub(r"\1:<LINE>", text)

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
    """JSONL-backed store of failure-keyed rules.

    The backing file on disk is the sole source of truth. Every operation
    acquires a cross-platform exclusive lock file beside the cache path,
    reads the current file state fresh from disk, performs any update via a
    same-directory temporary file and ``os.replace``, and removes the lock
    file in ``finally``. A lock file older than ``stale_lock_age`` seconds
    (default 60.0s) is treated as stale and broken automatically.
    """

    def __init__(
        self,
        path: str | os.PathLike[str],
        *,
        lock_timeout: float = DEFAULT_LOCK_TIMEOUT_S,
        stale_lock_age: float = DEFAULT_STALE_LOCK_AGE_S,
    ) -> None:
        if lock_timeout <= 0:
            raise ValueError("lock_timeout must be positive")
        if stale_lock_age <= 0:
            raise ValueError("stale_lock_age must be positive")
        self.path = Path(path)
        self._lock_timeout = float(lock_timeout)
        self._stale_lock_age = float(stale_lock_age)

    @property
    def lock_path(self) -> Path:
        return self.path.parent / f".{self.path.name}.lock"

    def _try_break_stale_lock(self, lock_file: Path) -> bool:
        # Limit: safe for the pilot's single-process use, not for concurrent POSIX writers slower than the stale age.
        try:
            st = os.stat(lock_file)
        except FileNotFoundError:
            return True
        except OSError:
            return False

        if (time.time() - st.st_mtime) < self._stale_lock_age:
            return False

        try:
            os.unlink(lock_file)
            return True
        except FileNotFoundError:
            return True
        except OSError:
            return False

    @contextmanager
    def _file_lock(self) -> Iterator[None]:
        lock_file = self.lock_path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + self._lock_timeout
        token = f"{os.getpid()}:{time.monotonic_ns()}:{os.urandom(8).hex()}\n".encode("ascii")
        fd: int | None = None

        while True:
            try:
                fd = os.open(
                    str(lock_file),
                    os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                    0o600,
                )
                try:
                    os.write(fd, token)
                except BaseException:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                    try:
                        os.unlink(lock_file)
                    except OSError:
                        pass
                    raise
                break
            except FileExistsError:
                if self._try_break_stale_lock(lock_file):
                    continue
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(
                        f"Timed out after {self._lock_timeout:.2f}s waiting for rule cache lock: {lock_file}"
                    )
                time.sleep(min(_LOCK_POLL_INTERVAL_S, remaining))
            except PermissionError:
                if not (_IS_WINDOWS and lock_file.exists()):
                    raise
                if self._try_break_stale_lock(lock_file):
                    continue
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(
                        f"Timed out after {self._lock_timeout:.2f}s waiting for rule cache lock: {lock_file}"
                    )
                time.sleep(min(_LOCK_POLL_INTERVAL_S, remaining))

        try:
            yield
        finally:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
            try:
                check_fd = os.open(str(lock_file), os.O_RDONLY)
                try:
                    current_token = os.read(check_fd, len(token) + 1)
                finally:
                    os.close(check_fd)
                if current_token == token:
                    os.unlink(lock_file)
            except OSError:
                pass

    def _read_state_unlocked(self) -> tuple[list[dict[str, Any]], int, list[str]]:
        if not self.path.exists():
            return [], 0, []

        with open(self.path, "r", encoding="utf-8", errors="replace") as fh:
            raw = fh.read()

        parsed_rules: list[dict[str, Any]] = []
        seen_keys: dict[tuple[str, str], int] = {}
        corrupt_raw_lines: list[str] = []
        max_seq = 0

        # Records are split on "\n" only: str.splitlines() also breaks on U+2028, U+2029 and U+0085.
        for line in raw.split("\n"):
            stripped = line.strip()
            if not stripped:
                continue
            try:
                obj = json.loads(stripped)
            except json.JSONDecodeError:
                corrupt_raw_lines.append(stripped)
                continue

            if not isinstance(obj, dict):
                corrupt_raw_lines.append(stripped)
                continue

            required_strs = ("id", "signature", "rule_text", "source_task")
            if not all(isinstance(obj.get(k), str) for k in required_strs):
                corrupt_raw_lines.append(stripped)
                continue

            fires = obj.get("fires")
            if not _is_non_negative_int(fires):
                corrupt_raw_lines.append(stripped)
                continue

            last_active_seq = obj.get("last_active_seq", 0)
            lookup_seq = obj.get("lookup_seq", 0)
            if not _is_non_negative_int(last_active_seq) or not _is_non_negative_int(lookup_seq):
                corrupt_raw_lines.append(stripped)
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

        return parsed_rules, max_seq, corrupt_raw_lines

    def _write_state_unlocked(
        self,
        rules: list[dict[str, Any]],
        lookup_seq: int,
        corrupt_raw_lines: list[str] | None = None,
    ) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        lines: list[str] = []
        for rule in rules:
            row = {
                "id": rule["id"],
                "signature": rule["signature"],
                "rule_text": rule["rule_text"],
                "source_task": rule["source_task"],
                "fires": rule["fires"],
                "last_active_seq": rule["last_active_seq"],
                "lookup_seq": lookup_seq,
            }
            # ensure_ascii=True escapes U+2028, U+2029 and U+0085 so each record stays on one line.
            lines.append(json.dumps(row, ensure_ascii=True))
        if corrupt_raw_lines:
            lines.extend(corrupt_raw_lines)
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

    def store(self, signature: str, rule_text: str, source_task: str) -> str:
        """Store a rule for signature and return its rule id without duplicating."""
        sig = str(signature)
        text = str(rule_text)
        task = str(source_task)

        with self._file_lock():
            rules, lookup_seq, corrupt_lines = self._read_state_unlocked()
            for rule in rules:
                if rule["signature"] == sig and rule["rule_text"] == text:
                    return rule["id"]

            digest = hashlib.sha256(f"{sig}\0{text}".encode("utf-8")).hexdigest()[:12]
            rule_id = f"rule-{digest}"
            new_rules = [
                *rules,
                {
                    "id": rule_id,
                    "signature": sig,
                    "rule_text": text,
                    "source_task": task,
                    "fires": 0,
                    "last_active_seq": lookup_seq,
                    "lookup_seq": lookup_seq,
                },
            ]
            self._write_state_unlocked(new_rules, lookup_seq, corrupt_lines)
            return rule_id

    def lookup(self, signature: str) -> list[dict[str, Any]]:
        """Return rules matching signature, incrementing and persisting fire counts."""
        sig = str(signature)

        with self._file_lock():
            if not self.path.exists():
                return []

            rules, lookup_seq, corrupt_lines = self._read_state_unlocked()
            if not rules:
                return []

            next_seq = lookup_seq + 1
            new_rules: list[dict[str, Any]] = []
            matched: list[dict[str, Any]] = []
            for rule in rules:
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

            self._write_state_unlocked(new_rules, next_seq, corrupt_lines)
            return matched

    def expire(self, max_idle_lookups: int) -> list[str]:
        """Drop rules that did not fire in the last max_idle_lookups lookups."""
        if (
            not isinstance(max_idle_lookups, int)
            or isinstance(max_idle_lookups, bool)
            or max_idle_lookups < 0
        ):
            raise ValueError("max_idle_lookups must be a non-negative integer")

        with self._file_lock():
            if not self.path.exists():
                return []

            rules, lookup_seq, corrupt_lines = self._read_state_unlocked()
            dropped_ids: list[str] = []
            kept: list[dict[str, Any]] = []

            for rule in rules:
                idle = lookup_seq - rule["last_active_seq"]
                if idle >= max_idle_lookups:
                    dropped_ids.append(rule["id"])
                else:
                    kept.append(rule)

            if dropped_ids:
                self._write_state_unlocked(kept, lookup_seq, corrupt_lines)

            return dropped_ids

    def stats(self) -> dict[str, Any]:
        """Return summary statistics for cached rules and skipped corrupt lines."""
        with self._file_lock():
            rules, _lookup_seq, corrupt_lines = self._read_state_unlocked()
            return {
                "rule_count": len(rules),
                "total_fires": sum(rule["fires"] for rule in rules),
                "per_rule_fires": {rule["id"]: rule["fires"] for rule in rules},
                "corrupt_lines": len(corrupt_lines),
            }
