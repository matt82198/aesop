"""Document index managing document storage and positional postings."""
from typing import Dict

from postings import PostingsTable
from lexer import tokenize


class SearchIndex:
    """In-memory inverted index supporting updates, deletions, and queries."""

    def __init__(self) -> None:
        self.postings = PostingsTable()
        self._documents: Dict[str, str] = {}

    def add_document(self, doc_id: str, text: str) -> None:
        """Index or replace text under doc_id."""
        self._documents[doc_id] = text
        tokens = tokenize(text, drop_stopwords=True)
        for pos, token in enumerate(tokens):
            self.postings.add_occurrence(token, doc_id, pos)

    def remove_document(self, doc_id: str) -> bool:
        """Remove doc_id from the index, returning True if it existed."""
        if doc_id not in self._documents:
            return False
        del self._documents[doc_id]
        return True

    def doc_count(self) -> int:
        """Return the number of active indexed documents."""
        return len(self._documents)
