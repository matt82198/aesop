"""Visible reproduction test for byte-bounded LRU cache key updates."""
from byte_lru import ByteLRUCache


class TestByteLRUCacheRepro:
    """Reproduces spurious eviction and byte inflation on existing key update."""

    def test_updating_existing_key_preserves_other_entries_and_size(self) -> None:
        cache = ByteLRUCache(max_bytes=10)
        cache.put("a", b"12345")
        cache.put("b", b"67890")
        cache.put("b", b"vwxyz")

        assert cache.get("a") == b"12345"
        assert cache.get("b") == b"vwxyz"
        assert cache.current_bytes == 10
