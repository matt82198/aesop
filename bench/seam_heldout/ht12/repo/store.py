"""Event store with snapshotting and point-in-time aggregate replay."""
from typing import Any, Dict, List, Optional

from events import Event
from projector import apply_event, initial_state
from snapshots import SnapshotStore


class EventStore:
    """Append-only event log with snapshot acceleration."""

    def __init__(self) -> None:
        self._streams: Dict[str, List[Event]] = {}
        self.snapshots = SnapshotStore()

    def append(self, agg_id: str, kind: str, payload: Dict[str, Any]) -> Event:
        """Append a new 1-based sequenced event to agg_id's stream."""
        stream = self._streams.setdefault(agg_id, [])
        event = Event(seq=len(stream) + 1, kind=kind, payload=dict(payload))
        stream.append(event)
        return event

    def checkpoint(self, agg_id: str) -> Optional[int]:
        """Save a snapshot of agg_id at its current latest sequence number."""
        stream = self._streams.get(agg_id, [])
        if not stream:
            return None
        state = self.materialize(agg_id)
        seq = stream[-1].seq
        self.snapshots.save(agg_id, seq, state)
        return seq

    def materialize(
        self, agg_id: str, up_to_seq: Optional[int] = None
    ) -> Dict[str, Any]:
        """Reconstruct aggregate state up to up_to_seq (or latest if None)."""
        stream = self._streams.get(agg_id, [])
        snap = self.snapshots.latest(agg_id)
        if snap is not None:
            state = snap.state
            tail = stream[snap.seq - 1 :]
        else:
            state = initial_state()
            tail = stream

        for event in tail:
            if up_to_seq is not None and event.seq > up_to_seq:
                break
            apply_event(state, event)

        return state
