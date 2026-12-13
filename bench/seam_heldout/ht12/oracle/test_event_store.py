"""Oracle tests for event-sourced aggregate store with snapshots and replay."""
from store import EventStore


class TestEventStoreOracle:
    """Comprehensive verification for SnapshotStore and EventStore."""

    def test_repeated_materialize_is_idempotent_for_nested_collections(self) -> None:
        store = EventStore()
        store.append("a1", "deposit", {"amount": 50})
        store.append("a1", "add_item", {"sku": "nut", "qty": 4})
        store.append("a1", "add_tag", {"tag": "vip"})
        store.checkpoint("a1")
        store.append("a1", "add_item", {"sku": "nut", "qty": 2})
        store.append("a1", "add_tag", {"tag": "rush"})

        expected = {"balance": 50, "items": {"nut": 6}, "tags": ["vip", "rush"]}
        assert store.materialize("a1") == expected
        assert store.materialize("a1") == expected
        assert store.materialize("a1") == expected

    def test_snapshot_replay_matches_snapshot_free_replay(self) -> None:
        with_snaps = EventStore()
        no_snaps = EventStore()
        events = [
            ("deposit", {"amount": 100}),
            ("add_item", {"sku": "gear", "qty": 3}),
            ("deposit", {"amount": 25}),
            ("add_item", {"sku": "gear", "qty": 1}),
            ("add_tag", {"tag": "shipped"}),
        ]
        for idx, (kind, payload) in enumerate(events, start=1):
            with_snaps.append("agg", kind, payload)
            no_snaps.append("agg", kind, payload)
            if idx == 3:
                with_snaps.checkpoint("agg")

        assert with_snaps.materialize("agg") == no_snaps.materialize("agg")

    def test_caller_mutation_of_materialized_state_does_not_corrupt_snapshot(self) -> None:
        store = EventStore()
        store.append("a1", "add_item", {"sku": "pin", "qty": 1})
        store.checkpoint("a1")

        leaked = store.materialize("a1")
        leaked["items"]["pin"] = 999
        leaked["tags"].append("corrupted")

        assert store.materialize("a1") == {
            "balance": 0,
            "items": {"pin": 1},
            "tags": [],
        }

    def test_historical_materialize_respects_up_to_seq_before_newer_snapshot(self) -> None:
        store = EventStore()
        store.append("a1", "deposit", {"amount": 10})
        store.append("a1", "add_item", {"sku": "clip", "qty": 2})
        store.checkpoint("a1")  # seq 2
        store.append("a1", "deposit", {"amount": 40})
        store.append("a1", "add_item", {"sku": "clip", "qty": 5})
        store.checkpoint("a1")  # seq 4

        assert store.materialize("a1", up_to_seq=1) == {
            "balance": 10,
            "items": {},
            "tags": [],
        }
        assert store.materialize("a1", up_to_seq=2) == {
            "balance": 10,
            "items": {"clip": 2},
            "tags": [],
        }
        assert store.materialize("a1", up_to_seq=3) == {
            "balance": 50,
            "items": {"clip": 2},
            "tags": [],
        }
        assert store.materialize("a1") == {
            "balance": 50,
            "items": {"clip": 7},
            "tags": [],
        }

    def test_multiple_aggregates_remain_isolated(self) -> None:
        store = EventStore()
        store.append("a1", "deposit", {"amount": 20})
        store.append("a2", "deposit", {"amount": 75})
        store.checkpoint("a1")
        store.append("a1", "deposit", {"amount": 5})
        assert store.materialize("a1")["balance"] == 25
        assert store.materialize("a2")["balance"] == 75
