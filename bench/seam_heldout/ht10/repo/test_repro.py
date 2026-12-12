"""Visible reproduction test for overnight blackout and negative half-hour offset."""
from datetime import datetime, timezone

from rollout_gate import RolloutGate


class TestRolloutGateRepro:
    """Reproduces overnight Friday blackout and UTC-03:30 offset miscalculation."""

    def test_friday_overnight_blackout_in_negative_half_hour_offset(self) -> None:
        gate = RolloutGate(["Fri 22:00-02:00 UTC-03:30"])

        # 2026-06-13 is Saturday; 05:25 UTC == Saturday 01:55 local (inside Fri night blackout).
        sat_early_utc = datetime(2026, 6, 13, 5, 25, tzinfo=timezone.utc)
        assert gate.can_deploy(sat_early_utc) is False

        # 2026-06-12 is Friday; 04:30 UTC == Friday 01:00 local (Thursday night -> allowed).
        fri_early_utc = datetime(2026, 6, 12, 4, 30, tzinfo=timezone.utc)
        assert gate.can_deploy(fri_early_utc) is True
