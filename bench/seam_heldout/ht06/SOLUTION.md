# ht06 Solution: Positional Inverted Index Phrase Search and Document Updates

## Defect Class
Multi-module indexing/querying asymmetry (`index.py` dropping stopwords before recording positions) combined with missing posting cleanup on document update/delete (`postings.py`, `index.py`).

## The Fix
1. Add `PostingsTable.remove_doc(doc_id)` in `postings.py` to purge all postings belonging to `doc_id` and drop empty term buckets.
2. In `SearchIndex.add_document`, purge existing postings before re-indexing an existing `doc_id` and tokenize with `drop_stopwords=False` so exact word positions are stored.
3. In `SearchIndex.remove_document`, call `self.postings.remove_doc(doc_id)`.

```diff
--- a/postings.py
+++ b/postings.py
@@ -16,6 +16,17 @@ class PostingsTable:
         """Return a mapping of doc_id -> sorted token positions for term."""
         return self._table.get(term, {})
 
+    def remove_doc(self, doc_id: str) -> None:
+        """Remove all positional entries for doc_id across all terms."""
+        empty_terms = []
+        for term, doc_map in self._table.items():
+            if doc_id in doc_map:
+                del doc_map[doc_id]
+                if not doc_map:
+                    empty_terms.append(term)
+        for term in empty_terms:
+            del self._table[term]
+
     def term_count(self) -> int:
         """Return the number of distinct terms currently stored."""
         return len(self._table)
--- a/index.py
+++ b/index.py
@@ -14,15 +14,18 @@ class SearchIndex:
 
     def add_document(self, doc_id: str, text: str) -> None:
         """Index or replace text under doc_id."""
+        if doc_id in self._documents:
+            self.postings.remove_doc(doc_id)
         self._documents[doc_id] = text
-        tokens = tokenize(text, drop_stopwords=True)
+        tokens = tokenize(text, drop_stopwords=False)
         for pos, token in enumerate(tokens):
             self.postings.add_occurrence(token, doc_id, pos)
 
     def remove_document(self, doc_id: str) -> bool:
         """Remove doc_id from the index, returning True if it existed."""
         if doc_id not in self._documents:
             return False
         del self._documents[doc_id]
+        self.postings.remove_doc(doc_id)
         return True
 
     def doc_count(self) -> int:
```
