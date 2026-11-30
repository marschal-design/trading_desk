"""Tests for strategies._shared.time_in_trade_tracker."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from strategies._shared.time_in_trade_tracker import BarCountTracker, elapsed_bars


class TestBarCountTracker:
    def test_bars_since_basic(self) -> None:
        t = BarCountTracker(start_bar_index=10)
        assert t.bars_since(10) == 0
        assert t.bars_since(15) == 5
        assert t.bars_since(9) == 0  # negative clipped to 0

    def test_minutes_since_basic(self) -> None:
        start = datetime(2026, 5, 18, 10, 0, tzinfo=UTC)
        t = BarCountTracker(start_bar_index=10, start_time=start)
        assert t.minutes_since(start + timedelta(minutes=42)) == 42

    def test_minutes_since_requires_tz(self) -> None:
        start = datetime(2026, 5, 18, 10, 0, tzinfo=UTC)
        t = BarCountTracker(start_bar_index=10, start_time=start)
        with pytest.raises(ValueError, match="timezone-aware"):
            t.minutes_since(datetime(2026, 5, 18, 11, 0))  # naive

    def test_minutes_since_without_start_time_raises(self) -> None:
        t = BarCountTracker(start_bar_index=10)  # no start_time
        with pytest.raises(ValueError, match="start_time not set"):
            t.minutes_since(datetime.now(tz=UTC))


class TestElapsedBars:
    def test_basic(self) -> None:
        assert elapsed_bars(10, 15) == 5
        assert elapsed_bars(10, 10) == 0
        assert elapsed_bars(10, 5) == 0
