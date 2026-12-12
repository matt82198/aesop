"""Domain event definition for the event-sourced store."""
from dataclasses import dataclass
from typing import Any, Dict


@dataclass(frozen=True)
class Event:
    """Immutable 1-based sequenced domain event."""

    seq: int
    kind: str
    payload: Dict[str, Any]
