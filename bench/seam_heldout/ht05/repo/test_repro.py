"""Visible reproduction test for escaped $$ placeholders."""
from env_expander import expand_env


class TestEnvExpanderRepro:
    """Reproduces escaped $$ placeholder being expanded as a variable."""

    def test_escaped_placeholder_is_not_expanded(self) -> None:
        result = expand_env("cost=$${RAW} host=${HOST}", {"HOST": "db"})
        assert result == "cost=${RAW} host=db"
