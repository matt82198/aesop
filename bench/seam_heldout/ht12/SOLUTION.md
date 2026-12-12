# ht12 Solution: Event-Sourced Snapshot Isolation and Replay Cursor

## Defect Class
Multi-module state isolation and indexing bugs: shallow snapshot copying + ignored `max_seq` filter (`snapshots.py`) and 1-based sequence slice off-by-one + missing `max_seq` propagation (`store.py`).

## The Fix
1. Deep-copy aggregate state on both `SnapshotStore.save` and `SnapshotStore.latest` in `snapshots.py`, and filter candidate snapshots to `s.seq <= max_seq` when `max_seq is not None`.
2. In `EventStore.materialize` (`store.py`), pass `max_seq=up_to_seq` to `snapshots.latest` and replay only events strictly after `snap.seq` (`event.seq > start_seq`) up to `up_to_seq`.

```diff
--- a/snapshots.py
+++ b/snapshots.py
@@ -1,4 +1,5 @@
 """In-memory snapshot cache for event-sourced aggregates."""
+import copy
 from dataclasses import dataclass
 from typing import Any, Dict, List, Optional
 
@@ -18,14 +19,17 @@ class SnapshotStore:
     def save(self, agg_id: str, seq: int, state: Dict[str, Any]) -> None:
         """Record a snapshot for agg_id at sequence number seq."""
         snaps = self._by_agg.setdefault(agg_id, [])
-        snaps.append(Snapshot(seq=seq, state=dict(state)))
+        snaps.append(Snapshot(seq=seq, state=copy.deepcopy(state)))
 
     def latest(
         self, agg_id: str, max_seq: Optional[int] = None
     ) -> Optional[Snapshot]:
         """Return the newest snapshot for agg_id with seq <= max_seq, if any."""
         snaps = self._by_agg.get(agg_id)
         if not snaps:
             return None
-        chosen = snaps[-1]
-        return Snapshot(seq=chosen.seq, state=dict(chosen.state))
+        eligible = [s for s in snaps if max_seq is None or s.seq <= max_seq]
+        if not eligible:
+            return None
+        chosen = max(eligible, key=lambda s: s.seq)
+        return Snapshot(seq=chosen.seq, state=copy.deepcopy(chosen.state))
--- a/store.py
+++ b/store.py
@@ -34,15 +34,16 @@ class EventStore:
     ) -> Dict[str, Any]:
         """Reconstruct aggregate state up to up_to_seq (or latest if None)."""
         stream = self._streams.get(agg_id, [])
-        snap = self.snapshots.latest(agg_id)
+        snap = self.snapshots.latest(agg_id, max_seq=up_to_seq)
         if snap is not None:
             state = snap.state
-            tail = stream[snap.seq - 1 :]
+            start_seq = snap.seq
         else:
             state = initial_state()
-            tail = stream
+            start_seq = 0
 
-        for event in tail:
+        for event in stream:
+            if event.seq <= start_seq:
+                continue
             if up_to_seq is not None and event.seq > up_to_seq:
                 break
             apply_event(state, event)
```
