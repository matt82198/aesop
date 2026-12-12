"""Semantic Versioning 2.0 parser and precedence comparator."""
from functools import cmp_to_key
import re
from typing import Iterable, Optional, Tuple

_SEMVER_RE = re.compile(
    r"^(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?$"
)


def parse_semver(raw: str) -> Tuple[int, int, int, Optional[str]]:
    """Parse a SemVer 2.0 string into (major, minor, patch, prerelease)."""
    match = _SEMVER_RE.match(raw.strip())
    if not match:
        raise ValueError(f"invalid semver: {raw!r}")
    major, minor, patch, prerelease = match.groups()
    return int(major), int(minor), int(patch), prerelease


def compare_semver(a: str, b: str) -> int:
    """Compare two SemVer 2.0 strings, returning -1, 0, or 1."""
    maj_a, min_a, pat_a, pre_a = parse_semver(a)
    maj_b, min_b, pat_b, pre_b = parse_semver(b)

    left = (maj_a, min_a, pat_a, pre_a or "")
    right = (maj_b, min_b, pat_b, pre_b or "")
    if left < right:
        return -1
    if left > right:
        return 1
    return 0


def is_newer(candidate: str, current: str) -> bool:
    """Return True if candidate has strictly higher SemVer precedence than current."""
    return compare_semver(candidate, current) > 0


def latest_compatible(
    versions: Iterable[str], floor: str, ceiling: str
) -> Optional[str]:
    """Return the highest version v satisfying floor <= v < ceiling, or None."""
    eligible = [
        ver
        for ver in versions
        if compare_semver(ver, floor) >= 0 and compare_semver(ver, ceiling) < 0
    ]
    if not eligible:
        return None
    return max(eligible, key=cmp_to_key(compare_semver))
