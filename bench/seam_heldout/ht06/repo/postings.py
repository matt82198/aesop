"""Positional postings storage mapping terms to per-document token offsets."""
from typing import Dict, List


class PostingsTable:
    """Stores term -> {doc_id: [positions...]} mappings."""

    def __init__(self) -> None:
        self._table: Dict[str, Dict[str, List[int]]] = {}

    def add_occurrence(self, term: str, doc_id: str, position: int) -> None:
        """Record a single token occurrence for term inside doc_id."""
        doc_map = self._table.setdefault(term, {})
        doc_map.setdefault(doc_id, []).append(position)

    def get_postings(self, term: str) -> Dict[str, List[int]]:
        """Return a mapping of doc_id -> sorted token positions for term."""
        return self._table.get(term, {})

    def term_count(self) -> int:
        """Return the number of distinct terms currently stored."""
        return len(self._table)
