"""Visible reproduction test for SemVer 2.0 pre-release precedence."""
from semver import is_newer


class TestSemVerRepro:
    """Reproduces inverted release vs pre-release and numeric identifier ordering."""

    def test_release_beats_prerelease_and_numeric_ids_compare_as_ints(self) -> None:
        assert is_newer("1.2.0", "1.2.0-rc.1") is True
        assert is_newer("1.2.0-alpha.10", "1.2.0-alpha.2") is True
