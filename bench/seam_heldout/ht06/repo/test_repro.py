"""Visible reproduction test for stopword phrase queries and stale updates."""
from index import SearchIndex
from query import keyword_search, phrase_search


class TestSearchIndexRepro:
    """Reproduces missing stopword phrase hits and stale overwritten postings."""

    def test_phrase_with_stopword_and_document_overwrite(self) -> None:
        idx = SearchIndex()
        idx.add_document("d1", "worker crashed: out of memory")
        assert phrase_search(idx, "out of memory") == ["d1"]

        idx.add_document("d1", "worker healthy")
        assert keyword_search(idx, "crashed") == []
        assert keyword_search(idx, "healthy") == ["d1"]
