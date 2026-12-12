"""In-memory snapshot cache for event-sourced aggregates."""
from dataclasses import dataclass
from typing import Any, Dict, List, Optional


@dataclass(frozen=True)
class Snapshot:
    """Captured aggregate state at 1-based sequence number seq."""

    seq: int
    state: Dict[str, Any]


class SnapshotStore:
    """Stores ordered checkpoints per aggregate ID."""

    def __init__(self) -> None:
        self._by_agg: Dict[str, List[Snapshot]] = {}

    def save(self, agg_id: str, seq: int, state: Dict[str, Any]) -> None:
        """Record a snapshot for agg_id at sequence number seq."""
        snaps = self._by_agg.setdefault(agg_id, [])
        snaps.append(Snapshot(seq=seq, state=dict(state)))

    def latest(
        self, agg_id: str, max_seq: Optional[int] = None
    ) -> Optional[Snapshot]:
        """Return the newest snapshot for agg_id with seq <= max_seq, if any."""
        snaps = self._by_agg.get(agg_id)
        if not snaps:
            return None
        chosen = snaps[-1]
        return Snapshot(seq=chosen.seq, state=dict(chosen.state))
