"""Oracle tests for environment template variable expansion."""
import pytest

from env_expander import expand_env


class TestEnvExpanderOracle:
    """Comprehensive verification for expand_env."""

    def test_escaped_unset_placeholder_renders_literally(self) -> None:
        assert expand_env("url=http://$${HOST}:80", {}) == "url=http://${HOST}:80"

    def test_escaped_set_placeholder_renders_literally(self) -> None:
        assert expand_env("$${HOST}", {"HOST": "prod"}) == "${HOST}"

    def test_triple_dollar_expands_following_variable(self) -> None:
        assert expand_env("$$${HOST}", {"HOST": "db"}) == "$db"

    def test_default_fallback_when_missing_or_present(self) -> None:
        assert expand_env("${PORT:-8080}", {}) == "8080"
        assert expand_env("${PORT:-8080}", {"PORT": "9000"}) == "9000"
        assert expand_env("${EMPTY:-fallback}", {"EMPTY": ""}) == ""

    def test_missing_required_variable_raises_key_error(self) -> None:
        with pytest.raises(KeyError):
            expand_env("${MISSING}", {})
