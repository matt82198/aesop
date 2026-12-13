"""Deployment rollout gate backed by maintenance blackout windows."""
from datetime import datetime
from typing import Iterable, List

from blackout import is_window_active
from schedule_parser import BlackoutWindow, parse_window


class RolloutGate:
    """Evaluates whether a deployment is permitted at a given UTC timestamp."""

    def __init__(self, window_specs: Iterable[str]) -> None:
        self.windows: List[BlackoutWindow] = [parse_window(s) for s in window_specs]

    def can_deploy(self, utc_dt: datetime) -> bool:
        """Return True if no blackout window is active at utc_dt."""
        return not any(is_window_active(utc_dt, win) for win in self.windows)
