"""Oracle tests for inclusive integer line-range coalescing."""
from intervals import merge_ranges, total_covered_lines


class TestIntervalsOracle:
    """Comprehensive verification for merge_ranges and total_covered_lines."""

    def test_multiple_nested_subranges(self) -> None:
        assert merge_ranges([(1, 10), (3, 5), (6, 8)]) == [(1, 10)]

    def test_unsorted_nested_and_overlapping_ranges(self) -> None:
        assert merge_ranges([(8, 12), (1, 10), (2, 4)]) == [(1, 12)]

    def test_contiguous_vs_disjoint_ranges(self) -> None:
        assert merge_ranges([(1, 3), (4, 5), (7, 9)]) == [(1, 5), (7, 9)]

    def test_empty_and_single_ranges(self) -> None:
        assert merge_ranges([]) == []
        assert merge_ranges([(5, 5)]) == [(5, 5)]

    def test_total_covered_lines_with_nested_ranges(self) -> None:
        assert total_covered_lines([(10, 20), (12, 14), (21, 25)]) == 16
