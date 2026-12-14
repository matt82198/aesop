"""UTF-8 byte-bounded record batcher."""
from typing import Iterable, List


def pack_batches(
    records: Iterable[str], max_items: int, max_bytes: int
) -> List[List[str]]:
    """Pack records into newline-joined batches constrained by max_items and max_bytes."""
    if max_items < 1:
        raise ValueError("max_items must be at least 1")
    if max_bytes < 1:
        raise ValueError("max_bytes must be at least 1")

    batches: List[List[str]] = []
    current: List[str] = []
    current_bytes = 0

    for record in records:
        rec_size = len(record)
        if rec_size + 1 > max_bytes:
            raise ValueError(f"record exceeds max_bytes ({max_bytes})")

        if current and (
            len(current) >= max_items or current_bytes + rec_size + 1 > max_bytes
        ):
            batches.append(current)
            current = []
            current_bytes = 0

        current.append(record)
        current_bytes += rec_size + 1

    if current:
        batches.append(current)

    return batches
