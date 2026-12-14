"""Text tokenization helpers for full-text search."""
import re
from typing import List

STOPWORDS = frozenset({"a", "an", "and", "in", "of", "on", "the", "to"})
_TOKEN_RE = re.compile(r"[a-z0-9]+")


def tokenize(text: str, drop_stopwords: bool = False) -> List[str]:
    """Split text into lowercase alphanumeric tokens, optionally dropping stopwords."""
    tokens = _TOKEN_RE.findall(text.lower())
    if drop_stopwords:
        return [tok for tok in tokens if tok not in STOPWORDS]
    return tokens
