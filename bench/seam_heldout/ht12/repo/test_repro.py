"""Visible reproduction test for snapshot replay drift and off-by-one cursor."""
from store import EventStore


class TestEventStoreRepro:
    """Reproduces double-applied checkpoint event and drifting repeated materialization."""

    def test_materialize_after_checkpoint_is_exact_and_idempotent(self) -> None:
        store = EventStore()
        store.append("order-1", "deposit", {"amount": 100})
        store.append("order-1", "add_item", {"sku": "bolt", "qty": 2})
        store.checkpoint("order-1")
        store.append("order-1", "add_item", {"sku": "bolt", "qty": 3})

        first = store.materialize("order-1")
        second = store.materialize("order-1")

        assert first == {"balance": 100, "items": {"bolt": 5}, "tags": []}
        assert second == {"balance": 100, "items": {"bolt": 5}, "tags": []}
