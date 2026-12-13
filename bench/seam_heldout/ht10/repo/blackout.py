"""Blackout window active-time evaluation."""
from datetime import datetime

from clock_utils import to_local
from schedule_parser import BlackoutWindow


def is_window_active(utc_dt: datetime, window: BlackoutWindow) -> bool:
    """Return True if utc_dt falls inside window in the window's local offset.

    An overnight blackout listed for a weekday (such as Fri 22:00-02:00) starts
    at 22:00 on Friday and ends at 02:00 on Saturday morning in the local offset.
    """
    local_dt = to_local(utc_dt, window.tz)
    local_t = local_dt.time()
    return local_dt.weekday() in window.weekdays and window.start <= local_t < window.end
