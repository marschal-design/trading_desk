"""Tests for strategies._shared.killzone_filter."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from strategies._shared.killzone_filter import is_in_killzone


class TestIsInKillzone:
    def test_london_window(self) -> None:
        ts = datetime(2026, 5, 18, 8, 0, tzinfo=UTC)  # 08:00 UTC
        assert is_in_killzone(ts, "london") is True
        assert is_in_killzone(ts, "ny") is False
        assert is_in_killzone(ts, "any") is True

    def test_ny_window(self) -> None:
        ts = datetime(2026, 5, 18, 14, 0, tzinfo=UTC)
        assert is_in_killzone(ts, "ny") is True
        assert is_in_killzone(ts, "london") is False
        assert is_in_killzone(ts, "any") is True

    def test_outside_any_kz(self) -> None:
        ts = datetime(2026, 5, 18, 5, 0, tzinfo=UTC)  # 05:00 — before London
        assert is_in_killzone(ts, "any") is False

    def test_boundary_inclusive_start_exclusive_end(self) -> None:
        # 07:00 included
        assert is_in_killzone(datetime(2026, 5, 18, 7, 0, tzinfo=UTC), "london") is True
        # 09:00 excluded
        assert is_in_killzone(datetime(2026, 5, 18, 9, 0, tzinfo=UTC), "london") is False

    def test_naive_raises(self) -> None:
        with pytest.raises(ValueError, match="timezone-aware"):
            is_in_killzone(datetime(2026, 5, 18, 8, 0), "london")

    def test_unknown_zone_raises(self) -> None:
        with pytest.raises(ValueError, match="Unknown zone"):
            is_in_killzone(datetime(2026, 5, 18, 8, 0, tzinfo=UTC), "garbage")
