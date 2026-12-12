"""Oracle tests for SemVer 2.0 precedence and range selection."""
from semver import compare_semver, is_newer, latest_compatible


class TestSemVerOracle:
    """Comprehensive verification for SemVer 2.0 ordering rules."""

    def test_release_vs_prerelease_precedence(self) -> None:
        assert compare_semver("1.2.0-rc.1", "1.2.0") == -1
        assert compare_semver("1.2.0", "1.2.0-rc.1") == 1
        assert is_newer("1.2.1-alpha.1", "1.2.0") is True

    def test_numeric_prerelease_identifiers_compare_numerically(self) -> None:
        assert compare_semver("1.0.0-alpha.2", "1.0.0-alpha.10") == -1
        assert compare_semver("1.0.0-rc.12", "1.0.0-rc.9") == 1

    def test_numeric_vs_alphanumeric_and_prefix_length_rules(self) -> None:
        assert compare_semver("1.0.0-1", "1.0.0-alpha") == -1
        assert compare_semver("1.0.0-alpha", "1.0.0-alpha.1") == -1
        assert compare_semver("1.0.0-alpha.1", "1.0.0-alpha.beta") == -1

    def test_build_metadata_ignored_for_precedence(self) -> None:
        assert compare_semver("1.0.0+build.1", "1.0.0+build.2") == 0
        assert compare_semver("1.0.0-beta.2+exp.1", "1.0.0-beta.2+exp.9") == 0

    def test_latest_compatible_picks_highest_matching_version(self) -> None:
        pool = ["1.0.0-alpha.2", "1.0.0-alpha.10", "1.0.0-rc.1", "1.0.0", "2.0.0-alpha.1"]
        assert latest_compatible(pool, "1.0.0-alpha.1", "2.0.0") == "2.0.0-alpha.1"
        assert latest_compatible(pool, "1.0.0-alpha.1", "1.0.0") == "1.0.0-rc.1"
        assert latest_compatible(pool, "1.0.0-alpha.1", "1.0.0-rc.1") == "1.0.0-alpha.10"
