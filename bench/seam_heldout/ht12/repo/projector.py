"""State projection logic applying domain events to aggregate state."""
from typing import Any, Dict

from events import Event


def initial_state() -> Dict[str, Any]:
    """Return a fresh empty aggregate state."""
    return {"balance": 0, "items": {}, "tags": []}


def apply_event(state: Dict[str, Any], event: Event) -> Dict[str, Any]:
    """Apply a single event to state in place and return state."""
    if event.kind == "deposit":
        state["balance"] += int(event.payload["amount"])
    elif event.kind == "add_item":
        sku = str(event.payload["sku"])
        qty = int(event.payload["qty"])
        state["items"][sku] = state["items"].get(sku, 0) + qty
    elif event.kind == "add_tag":
        tag = str(event.payload["tag"])
        if tag not in state["tags"]:
            state["tags"].append(tag)
    else:
        raise ValueError(f"unknown event kind: {event.kind}")
    return state
