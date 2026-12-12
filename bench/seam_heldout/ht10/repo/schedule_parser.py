"""Parser for maintenance blackout window specifications."""
from dataclasses import dataclass
from datetime import time, timezone
from typing import FrozenSet

from clock_utils import parse_utc_offset

WEEKDAY_MAP = {
    "Mon": 0,
    "Tue": 1,
    "Wed": 2,
    "Thu": 3,
    "Fri": 4,
    "Sat": 5,
    "Sun": 6,
}


@dataclass(frozen=True)
class BlackoutWindow:
    """Parsed maintenance blackout schedule."""

    weekdays: FrozenSet[int]
    start: time
    end: time
    tz: timezone
    spec: str


def _parse_hhmm(raw: str) -> time:
    hh_str, mm_str = raw.split(":")
    return time(hour=int(hh_str), minute=int(mm_str))


def parse_window(spec: str) -> BlackoutWindow:
    """Parse '<Days> <HH:MM>-<HH:MM> <UTC+-HH:MM>' into a BlackoutWindow."""
    parts = spec.strip().split()
    if len(parts) != 3:
        raise ValueError(f"invalid blackout window spec: {spec!r}")
    day_part, span_part, tz_part = parts
    weekdays = frozenset(WEEKDAY_MAP[d.strip()] for d in day_part.split(","))
    start_str, end_str = span_part.split("-", 1)
    return BlackoutWindow(
        weekdays=weekdays,
        start=_parse_hhmm(start_str),
        end=_parse_hhmm(end_str),
        tz=parse_utc_offset(tz_part),
        spec=spec,
    )
