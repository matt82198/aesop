"""Oracle tests for positional inverted index phrase queries and updates."""
from index import SearchIndex
from query import keyword_search, phrase_search


class TestSearchIndexOracle:
    """Comprehensive verification for SearchIndex, keyword_search, and phrase_search."""

    def test_exact_phrase_containing_stopwords_matches(self) -> None:
        idx = SearchIndex()
        idx.add_document("d1", "worker crashed: out of memory")
        idx.add_document("d2", "state of the art parser")
        assert phrase_search(idx, "out of memory") == ["d1"]
        assert phrase_search(idx, "state of the art") == ["d2"]

    def test_phrase_search_does_not_skip_stopwords_between_words(self) -> None:
        idx = SearchIndex()
        idx.add_document("d1", "state of the art parser")
        assert phrase_search(idx, "state art") == []

    def test_phrase_search_distinguishes_different_stopwords(self) -> None:
        idx = SearchIndex()
        idx.add_document("d1", "worker crashed: out of memory")
        assert phrase_search(idx, "out in memory") == []

    def test_remove_document_purges_keyword_and_phrase_postings(self) -> None:
        idx = SearchIndex()
        idx.add_document("d1", "database timeout on primary")
        idx.add_document("d2", "database healthy")
        assert idx.remove_document("d1") is True
        assert idx.remove_document("d1") is False
        assert idx.doc_count() == 1
        assert keyword_search(idx, "timeout") == []
        assert phrase_search(idx, "timeout on primary") == []
        assert keyword_search(idx, "database") == ["d2"]

    def test_overwrite_document_replaces_old_postings(self) -> None:
        idx = SearchIndex()
        idx.add_document("d1", "legacy alpha release")
        idx.add_document("d1", "modern beta release")
        assert idx.doc_count() == 1
        assert keyword_search(idx, "alpha") == []
        assert phrase_search(idx, "legacy alpha") == []
        assert phrase_search(idx, "modern beta release") == ["d1"]

    def test_keyword_search_ignores_stopwords_with_and_semantics(self) -> None:
        idx = SearchIndex()
        idx.add_document("d1", "production crash report")
        idx.add_document("d2", "staging crash report")
        assert keyword_search(idx, "crash in the production") == ["d1"]
