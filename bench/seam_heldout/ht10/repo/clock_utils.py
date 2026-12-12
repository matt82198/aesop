"""Timezone offset parsing and UTC-to-local datetime conversion."""
from datetime import datetime, timedelta, timezone
import re

_OFFSET_RE = re.compile(r"^UTC([+-])(\d{2}):(\d{2})$")


def parse_utc_offset(spec: str) -> timezone:
    """Parse a fixed UTC offset string like 'UTC-03:30' or 'UTC+05:30'."""
    match = _OFFSET_RE.match(spec.strip())
    if not match:
        raise ValueError(f"invalid UTC offset spec: {spec!r}")
    sign_char, hh_str, mm_str = match.groups()
    hours = int(hh_str)
    minutes = int(mm_str)
    sign = 1 if sign_char == "+" else -1
    offset = timedelta(hours=sign * hours, minutes=minutes)
    return timezone(offset)


def to_local(utc_dt: datetime, tz: timezone) -> datetime:
    """Convert a UTC datetime (naive assumed UTC, or aware) into target timezone."""
    if utc_dt.tzinfo is None:
        utc_dt = utc_dt.replace(tzinfo=timezone.utc)
    return utc_dt.astimezone(tz)
