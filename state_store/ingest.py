"""state_store.ingest — backfill events from an existing tracker.json.

Migration path for the DB-source-of-truth cutover: read the current
tracker.json and emit one ``item_created`` event per item (full payload) so the
event store reproduces the current state. History is not reconstructed (only
final state exists on disk), but the projection round-trips to the same items,
so an export re-renders the identical tracker.json.
"""
from __future__ import annotations

import json

from .projections import project_tracker

_ALLOWED_ROOT_KEYS = frozenset({"version", "items", "updated_at", "meta"})


def _validate_tracker_payload(data) -> list[dict]:
    """Validate the whole tracker JSON payload up front before any store write."""
    if isinstance(data, list):
        items = data
    elif isinstance(data, dict):
        unknown = sorted(set(data.keys()) - _ALLOWED_ROOT_KEYS)
        if unknown:
            bad = ", ".join(repr(k) for k in unknown)
            raise ValueError(f"tracker.json dict root contains unexpected key(s): {bad}")
        if "items" not in data:
            raise ValueError("tracker.json dict root must contain 'items' key")
        if "version" in data and data["version"] is not None:
            ver = data["version"]
            if isinstance(ver, bool) or not isinstance(ver, int) or ver < 1:
                raise ValueError(
                    f"tracker.json 'version' must be a positive integer, got {ver!r}"
                )
        items = data["items"]
    else:
        raise TypeError(
            f"tracker.json root must be a dict or list, got {type(data).__name__}"
        )

    if not isinstance(items, list):
        raise TypeError(
            f"tracker.json 'items' field must be a list, got {type(items).__name__}"
        )

    validated: list[dict] = []
    seen_ids: dict[str, int] = {}
    for i, item in enumerate(items):
        if not isinstance(item, dict):
            raise TypeError(
                f"tracker.json item at index {i} must be a dict, got {type(item).__name__}"
            )
        item_id = item.get("id")
        if not isinstance(item_id, str) or not item_id.strip():
            raise ValueError(
                f"tracker.json item at index {i} must have a non-empty string 'id', got {item_id!r}"
            )
        if item_id in seen_ids:
            raise ValueError(
                f"tracker.json contains duplicate item id {item_id!r} "
                f"at indices {seen_ids[item_id]} and {i}"
            )
        seen_ids[item_id] = i
        json.dumps(item)
        validated.append(dict(item))
    return validated


def _read_tracker_events(api) -> list | None:
    if hasattr(api, "get") and callable(api.get):
        return api.get("tracker")
    store = getattr(api, "store", None)
    if store is not None and hasattr(store, "read") and callable(store.read):
        return store.read("tracker")
    return None


def _assert_projection_matches(api, source_items: list[dict], had_prior_events: bool) -> None:
    events = _read_tracker_events(api)
    if events is None:
        return
    projected_items = project_tracker(events).get("items", [])
    if not had_prior_events:
        if projected_items != source_items:
            raise ValueError(
                f"Post-ingest tracker projection mismatch: expected {len(source_items)} "
                f"source item(s), projected {len(projected_items)}"
            )
        return
    by_id = {it.get("id"): it for it in projected_items}
    for src in source_items:
        iid = src["id"]
        if iid not in by_id or by_id[iid] != src:
            raise ValueError(
                f"Post-ingest tracker projection mismatch for id={iid!r}"
            )


def ingest_tracker_json(api, tracker_json_path: str, actor: str = "migration") -> int:
    """Validate and transactionally backfill ``item_created`` events from ``tracker_json_path``.

    Validates the root shape, allowed root keys, and every item (dict with unique
    non-empty string ``id``) up front before writing. Appends all items in one
    atomic transaction when supported and verifies the resulting tracker projection
    matches the source items before commit.
    """
    with open(tracker_json_path, "r", encoding="utf-8") as fh:
        data = json.load(fh)

    items = _validate_tracker_payload(data)
    prior_events = _read_tracker_events(api)
    had_prior_events = bool(prior_events)
    batch = [("item_created", item) for item in items]

    def _verify():
        _assert_projection_matches(api, items, had_prior_events)

    if hasattr(api, "append_batch") and callable(api.append_batch):
        api.append_batch("tracker", batch, actor=actor, post_verify=_verify)
    elif hasattr(api, "store") and hasattr(api.store, "append_batch"):
        api.store.append_batch("tracker", batch, actor=actor, post_verify=_verify)
    else:
        for event_type, item in batch:
            api.append("tracker", event_type, item, actor)
        _verify()

    return len(items)
