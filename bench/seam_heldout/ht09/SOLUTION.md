# ht09 Solution: Byte-Capacity LRU Cache Key Overwrite Accounting

## Defect Class
Capacity accounting and eviction ordering error when updating an existing cache key.

## The Fix
Pop any existing value for `key` and subtract its byte length from `self.current_bytes` before running the eviction loop and inserting the replacement value.

```diff
--- a/byte_lru.py
+++ b/byte_lru.py
@@ -25,6 +25,10 @@ class ByteLRUCache:
         if len(data) > self.max_bytes:
             raise ValueError("value exceeds cache max_bytes capacity")
 
+        if key in self._entries:
+            old = self._entries.pop(key)
+            self.current_bytes -= len(old)
+
         while self.current_bytes + len(data) > self.max_bytes and self._entries:
             _, evicted = self._entries.popitem(last=False)
             self.current_bytes -= len(evicted)
```
