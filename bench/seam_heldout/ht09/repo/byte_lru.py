"""Byte-capacity bounded LRU cache."""
from collections import OrderedDict
from typing import Optional


class ByteLRUCache:
    """In-memory LRU cache bounded by total stored value bytes."""

    def __init__(self, max_bytes: int) -> None:
        if max_bytes < 1:
            raise ValueError("max_bytes must be at least 1")
        self.max_bytes = max_bytes
        self.current_bytes = 0
        self._entries: "OrderedDict[str, bytes]" = OrderedDict()

    def get(self, key: str) -> Optional[bytes]:
        """Return stored bytes for key and mark it most-recently-used, or None."""
        if key not in self._entries:
            return None
        self._entries.move_to_end(key)
        return self._entries[key]

    def put(self, key: str, data: bytes) -> None:
        """Insert or replace key with data, evicting oldest entries to stay <= max_bytes."""
        if len(data) > self.max_bytes:
            raise ValueError("value exceeds cache max_bytes capacity")

        while self.current_bytes + len(data) > self.max_bytes and self._entries:
            _, evicted = self._entries.popitem(last=False)
            self.current_bytes -= len(evicted)

        self._entries[key] = data
        self._entries.move_to_end(key)
        self.current_bytes += len(data)

    def delete(self, key: str) -> bool:
        """Delete key from cache, returning True if present."""
        if key not in self._entries:
            return False
        old = self._entries.pop(key)
        self.current_bytes -= len(old)
        return True
