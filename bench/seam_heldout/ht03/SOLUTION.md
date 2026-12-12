# ht03 Solution: Inclusive Line-Range Coalescer

## Defect Class
Interval merge upper-bound overwrite (`cur_end = next_end` instead of `max(cur_end, next_end)`).

## The Fix
Keep the maximum upper bound when coalescing overlapping or contiguous intervals.

```diff
--- a/intervals.py
+++ b/intervals.py
@@ -19,7 +19,7 @@ def merge_ranges(ranges: Iterable[Tuple[int, int]]) -> List[Tuple[int, int]]:
 
     for next_start, next_end in normalized[1:]:
         if next_start <= cur_end + 1:
-            cur_end = next_end
+            cur_end = max(cur_end, next_end)
         else:
             merged.append((cur_start, cur_end))
             cur_start, cur_end = next_start, next_end
```
