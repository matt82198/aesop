"""Visible reproduction test for UTF-8 byte-bounded batching."""
from batcher import pack_batches


class TestBatcherRepro:
    """Reproduces UTF-8 byte overflow and exact-fit single-record rejection."""

    def test_multibyte_records_respect_utf8_byte_limit(self) -> None:
        # Each "\u20ac10" is 3 characters but 5 UTF-8 bytes, so two joined
        # with "\n" take 11 UTF-8 bytes and must split under max_bytes=8.
        batches = pack_batches(["\u20ac10", "\u20ac20"], max_items=10, max_bytes=8)
        assert batches == [["\u20ac10"], ["\u20ac20"]]
        for batch in batches:
            assert len("\n".join(batch).encode("utf-8")) <= 8
