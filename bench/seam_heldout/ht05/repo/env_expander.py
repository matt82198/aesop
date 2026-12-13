"""Environment template interpolation supporting defaults and $$ escapes."""
import re
from typing import Mapping, Match


def expand_env(template: str, env: Mapping[str, str]) -> str:
    """Expand ${VAR} and ${VAR:-default} placeholders while honoring $$ as literal $."""
    unescaped = template.replace("$$", "$")

    def _replace(match: Match[str]) -> str:
        expr = match.group(1)
        if ":-" in expr:
            name, default = expr.split(":-", 1)
            return env[name] if name in env else default
        if expr not in env:
            raise KeyError(expr)
        return env[expr]

    return re.sub(r"\$\{([^}]+)\}", _replace, unescaped)
