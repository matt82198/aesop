"""Keyword and exact phrase query execution against SearchIndex."""
from typing import List, Set

from index import SearchIndex
from lexer import tokenize


def keyword_search(index: SearchIndex, query_text: str) -> List[str]:
    """Return sorted doc IDs containing all non-stopword terms in query_text."""
    terms = tokenize(query_text, drop_stopwords=True)
    if not terms:
        return []
    matching_docs: Set[str] = set(index.postings.get_postings(terms[0]).keys())
    for term in terms[1:]:
        matching_docs &= set(index.postings.get_postings(term).keys())
    return sorted(matching_docs)


def phrase_search(index: SearchIndex, phrase: str) -> List[str]:
    """Return sorted doc IDs containing the exact consecutive token sequence."""
    terms = tokenize(phrase, drop_stopwords=False)
    if not terms:
        return []

    term_postings = [index.postings.get_postings(term) for term in terms]
    candidate_docs: Set[str] = set(term_postings[0].keys())
    for postings in term_postings[1:]:
        candidate_docs &= set(postings.keys())

    matched: List[str] = []
    for doc_id in sorted(candidate_docs):
        start_positions = term_postings[0][doc_id]
        next_position_sets = [set(postings[doc_id]) for postings in term_postings[1:]]
        for start in start_positions:
            if all(
                (start + offset) in pos_set
                for offset, pos_set in enumerate(next_position_sets, start=1)
            ):
                matched.append(doc_id)
                break
    return matched
