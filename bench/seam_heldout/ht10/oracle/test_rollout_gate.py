"""Oracle tests for maintenance blackout gatekeeper and UTC offset parsing."""
from datetime import datetime, timedelta, timezone

from clock_utils import parse_utc_offset
from rollout_gate import RolloutGate


class TestRolloutGateOracle:
    """Comprehensive verification for timezone offsets and blackout windows."""

    def test_daytime_window_half_open_end_boundary(self) -> None:
        gate = RolloutGate(["Wed 13:00-15:00 UTC+00:00"])
        # 2026-06-10 is Wednesday.
        assert gate.can_deploy(datetime(2026, 6, 10, 12, 59, tzinfo=timezone.utc)) is True
        assert gate.can_deploy(datetime(2026, 6, 10, 13, 0, tzinfo=timezone.utc)) is False
        assert gate.can_deploy(datetime(2026, 6, 10, 14, 59, tzinfo=timezone.utc)) is False
        assert gate.can_deploy(datetime(2026, 6, 10, 15, 0, tzinfo=timezone.utc)) is True

    def test_overnight_friday_window_blocks_fri_late_and_sat_early_only(self) -> None:
        gate = RolloutGate(["Fri 22:00-02:00 UTC-05:00"])
        # 2026-06-12 is Friday; 2026-06-13 is Saturday.
        # Fri 23:00 local == Sat 04:00 UTC -> blocked.
        assert gate.can_deploy(datetime(2026, 6, 13, 4, 0, tzinfo=timezone.utc)) is False
        # Sat 01:30 local == Sat 06:30 UTC -> blocked.
        assert gate.can_deploy(datetime(2026, 6, 13, 6, 30, tzinfo=timezone.utc)) is False
        # Fri 01:30 local == Fri 06:30 UTC (Thursday night) -> allowed.
        assert gate.can_deploy(datetime(2026, 6, 12, 6, 30, tzinfo=timezone.utc)) is True
        # Sat 22:30 local == Sun 03:30 UTC -> allowed.
        assert gate.can_deploy(datetime(2026, 6, 14, 3, 30, tzinfo=timezone.utc)) is True

    def test_sunday_to_monday_weekday_wraparound(self) -> None:
        gate = RolloutGate(["Sun 23:00-03:00 UTC+00:00"])
        # 2026-06-14 is Sunday; 2026-06-15 is Monday.
        assert gate.can_deploy(datetime(2026, 6, 14, 23, 30, tzinfo=timezone.utc)) is False
        assert gate.can_deploy(datetime(2026, 6, 15, 2, 0, tzinfo=timezone.utc)) is False
        assert gate.can_deploy(datetime(2026, 6, 14, 2, 0, tzinfo=timezone.utc)) is True

    def test_negative_and_positive_half_hour_offsets(self) -> None:
        assert parse_utc_offset("UTC-03:30").utcoffset(None) == -timedelta(hours=3, minutes=30)
        assert parse_utc_offset("UTC+05:30").utcoffset(None) == timedelta(hours=5, minutes=30)

        gate = RolloutGate(["Fri 22:00-02:00 UTC-03:30"])
        # Sat 01:55 local == Sat 05:25 UTC -> blocked; Sat 02:00 local == Sat 05:30 UTC -> allowed.
        assert gate.can_deploy(datetime(2026, 6, 13, 5, 25, tzinfo=timezone.utc)) is False
        assert gate.can_deploy(datetime(2026, 6, 13, 5, 30, tzinfo=timezone.utc)) is True

    def test_multiple_windows_block_if_any_active(self) -> None:
        gate = RolloutGate([
            "Mon 09:00-10:00 UTC+00:00",
            "Fri 22:00-02:00 UTC+05:30",
        ])
        # Fri 22:30 UTC+05:30 == Fri 17:00 UTC -> blocked.
        assert gate.can_deploy(datetime(2026, 6, 12, 17, 0, tzinfo=timezone.utc)) is False
        # Tue 12:00 UTC -> allowed.
        assert gate.can_deploy(datetime(2026, 6, 9, 12, 0, tzinfo=timezone.utc)) is True
