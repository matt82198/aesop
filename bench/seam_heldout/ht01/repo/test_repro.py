"""Visible reproduction test for heading slug deduplication."""
from slugifier import SlugTracker


class TestSlugDeduplicationRepro:
    """Reproduces duplicate anchor collisions across case variants."""

    def test_case_variant_headings_get_unique_slugs(self) -> None:
        tracker = SlugTracker()
        first = tracker.slugify("Overview")
        second = tracker.slugify("overview")
        assert [first, second] == ["overview", "overview-1"]
