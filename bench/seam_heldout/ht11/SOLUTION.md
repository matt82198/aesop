# ht11 Solution: SemVer 2.0 Precedence Comparator

## Defect Class
Lexicographic string comparison used instead of structured SemVer 2.0 pre-release precedence rules.

## The Fix
Compare `(major, minor, patch)` first; treat absence of a pre-release tag as higher precedence than any pre-release; and compare dot-separated pre-release identifiers numerically when both are digits, with numeric < non-numeric and shorter prefix < longer.

```diff
--- a/semver.py
+++ b/semver.py
@@ -19,17 +19,43 @@ def parse_semver(raw: str) -> Tuple[int, int, int, Optional[str]]:
     return int(major), int(minor), int(patch), prerelease
 
 
+def _compare_prerelease(pre_a: Optional[str], pre_b: Optional[str]) -> int:
+    if pre_a == pre_b:
+        return 0
+    if pre_a is None:
+        return 1
+    if pre_b is None:
+        return -1
+
+    parts_a = pre_a.split(".")
+    parts_b = pre_b.split(".")
+    for id_a, id_b in zip(parts_a, parts_b):
+        if id_a == id_b:
+            continue
+        num_a = id_a.isdigit()
+        num_b = id_b.isdigit()
+        if num_a and num_b:
+            return -1 if int(id_a) < int(id_b) else 1
+        if num_a != num_b:
+            return -1 if num_a else 1
+        return -1 if id_a < id_b else 1
+
+    if len(parts_a) < len(parts_b):
+        return -1
+    if len(parts_a) > len(parts_b):
+        return 1
+    return 0
+
+
 def compare_semver(a: str, b: str) -> int:
     """Compare two SemVer 2.0 strings, returning -1, 0, or 1."""
     maj_a, min_a, pat_a, pre_a = parse_semver(a)
     maj_b, min_b, pat_b, pre_b = parse_semver(b)
 
-    left = (maj_a, min_a, pat_a, pre_a or "")
-    right = (maj_b, min_b, pat_b, pre_b or "")
-    if left < right:
+    core_a = (maj_a, min_a, pat_a)
+    core_b = (maj_b, min_b, pat_b)
+    if core_a < core_b:
         return -1
-    if left > right:
+    if core_a > core_b:
         return 1
-    return 0
+    return _compare_prerelease(pre_a, pre_b)
 
 
 def is_newer(candidate: str, current: str) -> bool:
```
