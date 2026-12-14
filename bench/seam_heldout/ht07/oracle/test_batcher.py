"""Oracle tests for UTF-8 byte-bounded record batching."""
import pytest

from batcher import pack_batches


class TestBatcherOracle:
    """Comprehensive verification for pack_batches."""

    def test_exact_fit_single_ascii_record_allowed(self) -> None:
        assert pack_batches(["hello"], max_items=5, max_bytes=5) == [["hello"]]

    def test_multibyte_utf8_batches_never_exceed_max_bytes(self) -> None:
        records = ["\u20ac10", "ok", "caf\u00e9", "\u20ac20", "a"]
        batches = pack_batches(records, max_items=10, max_bytes=8)
        assert [item for batch in batches for item in batch] == records
        for batch in batches:
            assert len("\n".join(batch).encode("utf-8")) <= 8

    def test_oversized_multibyte_record_raises_value_error(self) -> None:
        # "\u20ac\u20ac" is 2 chars but 6 UTF-8 bytes > 5.
        with pytest.raises(ValueError):
            pack_batches(["\u20ac\u20ac"], max_items=5, max_bytes=5)

    def test_max_items_splits_batches_with_remaining_bytes(self) -> None:
        assert pack_batches(["a", "b", "c", "d", "e"], max_items=2, max_bytes=100) == [
            ["a", "b"],
            ["c", "d"],
            ["e"],
        ]

    def test_empty_input_returns_empty_list(self) -> None:
        assert pack_batches([], max_items=3, max_bytes=10) == []
