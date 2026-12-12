"""Oracle tests for ByteLRUCache capacity accounting and eviction."""
import pytest

from byte_lru import ByteLRUCache


class TestByteLRUCacheOracle:
    """Comprehensive verification for ByteLRUCache."""

    def test_same_size_and_smaller_overwrite_keep_peers_and_exact_bytes(self) -> None:
        cache = ByteLRUCache(max_bytes=10)
        cache.put("a", b"12345")
        cache.put("b", b"67890")
        cache.put("a", b"abcde")
        assert cache.current_bytes == 10
        assert cache.get("a") == b"abcde"
        assert cache.get("b") == b"67890"

        cache.put("b", b"xy")
        assert cache.current_bytes == 7
        assert cache.get("a") == b"abcde"
        assert cache.get("b") == b"xy"

    def test_larger_overwrite_evicts_only_lru_peer(self) -> None:
        cache = ByteLRUCache(max_bytes=10)
        cache.put("a", b"123")
        cache.put("b", b"456")
        cache.put("c", b"789")
        # Updating "c" to 7 bytes frees 3 -> needs 4 more -> evicts "a" (3) and "b" (3)?
        # Wait: 3 + 3 + 3 = 9; freeing "c" leaves 6; 6 + 7 = 13 > 10 -> evict "a" (3) -> 3 + 7 = 10.
        cache.put("c", b"1234567")
        assert cache.get("a") is None
        assert cache.get("b") == b"456"
        assert cache.get("c") == b"1234567"
        assert cache.current_bytes == 10

    def test_get_refreshes_recency_before_eviction(self) -> None:
        cache = ByteLRUCache(max_bytes=6)
        cache.put("a", b"111")
        cache.put("b", b"222")
        assert cache.get("a") == b"111"
        cache.put("c", b"333")
        assert cache.get("b") is None
        assert cache.get("a") == b"111"
        assert cache.get("c") == b"333"
        assert cache.current_bytes == 6

    def test_delete_decrements_current_bytes(self) -> None:
        cache = ByteLRUCache(max_bytes=10)
        cache.put("k", b"abcd")
        assert cache.delete("k") is True
        assert cache.delete("k") is False
        assert cache.current_bytes == 0

    def test_oversized_update_raises_without_corrupting_existing_entry(self) -> None:
        cache = ByteLRUCache(max_bytes=5)
        cache.put("k", b"1234")
        with pytest.raises(ValueError):
            cache.put("k", b"123456")
        assert cache.get("k") == b"1234"
        assert cache.current_bytes == 4
