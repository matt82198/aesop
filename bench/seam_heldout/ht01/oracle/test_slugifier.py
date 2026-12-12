"""Oracle tests for Markdown heading slug deduplication."""
from slugifier import SlugTracker


class TestSlugTrackerOracle:
    """Comprehensive verification for SlugTracker."""

    def test_exact_duplicate_headings(self) -> None:
        tracker = SlugTracker()
        results = [tracker.slugify("Setup") for _ in range(3)]
        assert results == ["setup", "setup-1", "setup-2"]

    def test_case_variant_duplicates(self) -> None:
        tracker = SlugTracker()
        results = [
            tracker.slugify("Overview"),
            tracker.slugify("overview"),
            tracker.slugify("OVERVIEW"),
        ]
        assert results == ["overview", "overview-1", "overview-2"]

    def test_punctuation_variant_duplicates(self) -> None:
        tracker = SlugTracker()
        first = tracker.slugify("API: Auth")
        second = tracker.slugify("API - Auth")
        third = tracker.slugify("api_auth")
        assert [first, second, third] == ["api-auth", "api-auth-1", "api-auth-2"]

    def test_symbol_only_heading_fallback_deduplicates(self) -> None:
        tracker = SlugTracker()
        assert tracker.slugify("???") == "section"
        assert tracker.slugify("!!!") == "section-1"

    def test_reset_clears_state(self) -> None:
        tracker = SlugTracker()
        assert tracker.slugify("Intro") == "intro"
        assert tracker.slugify("intro") == "intro-1"
        tracker.reset()
        assert tracker.slugify("intro") == "intro"
