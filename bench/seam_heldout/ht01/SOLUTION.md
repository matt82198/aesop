# ht01 Solution: Markdown Heading Slug Deduplicator

## Defect Class
Deduplication key mismatch (keying collision counts on raw input instead of normalized output).

## The Fix
Track seen counts by the normalized `base` slug in `SlugTracker.slugify`.

```diff
--- a/slugifier.py
+++ b/slugifier.py
@@ -18,8 +18,8 @@ class SlugTracker:
     def slugify(self, heading: str) -> str:
         """Return a unique normalized slug for heading, adding -1, -2 on collisions."""
         base = normalize_heading(heading)
-        seen = self._counts.get(heading, 0)
-        self._counts[heading] = seen + 1
+        seen = self._counts.get(base, 0)
+        self._counts[base] = seen + 1
         if seen == 0:
             return base
         return f"{base}-{seen}"
```
