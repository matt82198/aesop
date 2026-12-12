"""Inclusive integer line-range coalescing utilities."""
from typing import Iterable, List, Tuple


def merge_ranges(ranges: Iterable[Tuple[int, int]]) -> List[Tuple[int, int]]:
    """Coalesce overlapping and contiguous inclusive (start, end) line ranges."""
    normalized: List[Tuple[int, int]] = []
    for start, end in ranges:
        if end < start:
            raise ValueError(f"invalid range ({start}, {end}): end < start")
        normalized.append((start, end))

    if not normalized:
        return []

    normalized.sort(key=lambda pair: (pair[0], pair[1]))
    merged: List[Tuple[int, int]] = []
    cur_start, cur_end = normalized[0]

    for next_start, next_end in normalized[1:]:
        if next_start <= cur_end + 1:
            cur_end = next_end
        else:
            merged.append((cur_start, cur_end))
            cur_start, cur_end = next_start, next_end

    merged.append((cur_start, cur_end))
    return merged


def total_covered_lines(ranges: Iterable[Tuple[int, int]]) -> int:
    """Return total unique integer lines covered by the given inclusive ranges."""
    return sum(end - start + 1 for start, end in merge_ranges(ranges))
