# ht07 Solution: UTF-8 Byte-Bounded Record Batcher

## Defect Class
Character-length vs UTF-8 byte-length confusion and unconditional separator byte accounting.

## The Fix
Measure each record using `len(record.encode("utf-8"))`, validate single-record size without an extra separator byte, and charge the 1-byte newline separator only when appending to a non-empty batch.

```diff
--- a/batcher.py
+++ b/batcher.py
@@ -16,19 +16,20 @@ def pack_batches(
     current_bytes = 0
 
     for record in records:
-        rec_size = len(record)
-        if rec_size + 1 > max_bytes:
+        rec_bytes = len(record.encode("utf-8"))
+        if rec_bytes > max_bytes:
             raise ValueError(f"record exceeds max_bytes ({max_bytes})")
 
+        sep = 1 if current else 0
         if current and (
-            len(current) >= max_items or current_bytes + rec_size + 1 > max_bytes
+            len(current) >= max_items or current_bytes + sep + rec_bytes > max_bytes
         ):
             batches.append(current)
             current = []
             current_bytes = 0
+            sep = 0
 
         current.append(record)
-        current_bytes += rec_size + 1
+        current_bytes += sep + rec_bytes
 
     if current:
         batches.append(current)
```
