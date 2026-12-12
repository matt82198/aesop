"""Visible reproduction test for nested line-range merging."""
from intervals import merge_ranges


class TestMergeRangesRepro:
    """Reproduces upper-bound truncation when a sub-interval is nested."""

    def test_nested_range_keeps_outer_upper_bound(self) -> None:
        assert merge_ranges([(1, 10), (3, 5)]) == [(1, 10)]
