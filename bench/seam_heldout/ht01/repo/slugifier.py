"""Markdown heading anchor slug generator."""
import re
from typing import Dict


def normalize_heading(heading: str) -> str:
    """Convert a heading string into a lowercase hyphen-separated anchor."""
    cleaned = re.sub(r"[^a-z0-9]+", "-", heading.lower()).strip("-")
    return cleaned or "section"


class SlugTracker:
    """Generates unique Markdown anchor slugs across a document."""

    def __init__(self) -> None:
        self._counts: Dict[str, int] = {}

    def slugify(self, heading: str) -> str:
        """Return a unique normalized slug for heading, adding -1, -2 on collisions."""
        base = normalize_heading(heading)
        seen = self._counts.get(heading, 0)
        self._counts[heading] = seen + 1
        if seen == 0:
            return base
        return f"{base}-{seen}"

    def reset(self) -> None:
        """Reset tracked heading counts for a new document."""
        self._counts.clear()
