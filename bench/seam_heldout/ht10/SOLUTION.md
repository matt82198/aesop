# ht10 Solution: Overnight Maintenance Blackout Gatekeeper

## Defect Class
Multi-module time-arithmetic bugs: un-negated minutes in negative UTC offset parsing (`clock_utils.py`) and missing midnight wrap-around with previous-day weekday shift (`blackout.py`).

## The Fix
1. Apply `sign` to the entire `timedelta(hours=hours, minutes=minutes)` in `clock_utils.parse_utc_offset`.
2. In `blackout.is_window_active`, handle overnight windows (`window.start > window.end`) by checking `local_dt.weekday()` for times `>= window.start` and `(local_dt.weekday() - 1) % 7` for post-midnight times `< window.end`.

```diff
--- a/clock_utils.py
+++ b/clock_utils.py
@@ -14,7 +14,7 @@ def parse_utc_offset(spec: str) -> timezone:
     hours = int(hh_str)
     minutes = int(mm_str)
     sign = 1 if sign_char == "+" else -1
-    offset = timedelta(hours=sign * hours, minutes=minutes)
+    offset = sign * timedelta(hours=hours, minutes=minutes)
     return timezone(offset)
 
 
--- a/blackout.py
+++ b/blackout.py
@@ -13,4 +13,10 @@ def is_window_active(utc_dt: datetime, window: BlackoutWindow) -> bool:
     """
     local_dt = to_local(utc_dt, window.tz)
     local_t = local_dt.time()
-    return local_dt.weekday() in window.weekdays and window.start <= local_t < window.end
+    if window.start <= window.end:
+        return local_dt.weekday() in window.weekdays and window.start <= local_t < window.end
+    if local_t >= window.start:
+        return local_dt.weekday() in window.weekdays
+    if local_t < window.end:
+        return ((local_dt.weekday() - 1) % 7) in window.weekdays
+    return False
```
