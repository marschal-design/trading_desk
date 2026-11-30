"""Tests for strategies._shared.bar_utils."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from strategies._shared.bar_utils import (
    consecutive_bars_above,
    consecutive_bars_below,
    find_bar_at_or_before,
    highest_high,
    last_n_bars,
    lowest_low,
)

from tests.strategies._shared.conftest import make_bar, make_bars_sequence

# ---------- last_n_bars ----------


class TestLastNBars:
    def test_returns_trailing_n(self, ten_bars) -> None:
        result = last_n_bars(ten_bars, 3)
        assert len(result) == 3
        assert result[-1] is ten_bars[-1]
        assert result[0] is ten_bars[-3]

    def test_n_zero_returns_empty(self, ten_bars) -> None:
        assert last_n_bars(ten_bars, 0) == []

    def test_n_larger_than_sequence_returns_all(self, ten_bars) -> None:
        result = last_n_bars(ten_bars, 999)
        assert len(result) == 10

    def test_n_negative_raises(self, ten_bars) -> None:
        with pytest.raises(ValueError, match="n must be >= 0"):
            last_n_bars(ten_bars, -1)

    def test_empty_input(self) -> None:
        assert last_n_bars([], 5) == []


# ---------- highest_high / lowest_low ----------


class TestHighestHigh:
    def test_basic(self) -> None:
        bars = [
            make_bar(high=1.0),
            make_bar(high=2.5),
            make_bar(high=1.8),
        ]
        assert highest_high(bars) == 2.5

    def test_empty_raises(self) -> None:
        with pytest.raises(ValueError, match="at least one bar"):
            highest_high([])

    def test_single_bar(self) -> None:
        bars = [make_bar(high=1.234)]
        assert highest_high(bars) == 1.234


class TestLowestLow:
    def test_basic(self) -> None:
        bars = [
            make_bar(low=1.0),
            make_bar(low=0.3),
            make_bar(low=0.8),
        ]
        assert lowest_low(bars) == 0.3

    def test_empty_raises(self) -> None:
        with pytest.raises(ValueError, match="at least one bar"):
            lowest_low([])


# ---------- consecutive_bars_above / below ----------


class TestConsecutiveBarsAbove:
    def test_full_streak(self) -> None:
        bars = [make_bar(close=1.0), make_bar(close=1.1), make_bar(close=1.2)]
        assert consecutive_bars_above(bars, threshold=0.5) == 3

    def test_partial_streak_from_end(self) -> None:
        bars = [
            make_bar(close=0.4),  # below
            make_bar(close=0.6),  # above
            make_bar(close=0.7),  # above
        ]
        assert consecutive_bars_above(bars, threshold=0.5) == 2

    def test_no_streak(self) -> None:
        bars = [make_bar(close=0.6), make_bar(close=0.4)]
        # Last bar is below threshold → streak = 0
        assert consecutive_bars_above(bars, threshold=0.5) == 0

    def test_strict_threshold(self) -> None:
        # close == threshold should NOT count (strict >)
        bars = [make_bar(close=0.5), make_bar(close=0.5)]
        assert consecutive_bars_above(bars, threshold=0.5) == 0

    def test_field_high(self) -> None:
        bars = [make_bar(high=1.5), make_bar(high=1.8)]
        assert consecutive_bars_above(bars, threshold=1.0, field="high") == 2

    def test_invalid_field(self) -> None:
        bars = [make_bar()]
        with pytest.raises(ValueError, match="field must be one of"):
            consecutive_bars_above(bars, threshold=1.0, field="garbage")

    def test_empty(self) -> None:
        assert consecutive_bars_above([], threshold=0.5) == 0


class TestConsecutiveBarsBelow:
    def test_basic(self) -> None:
        bars = [make_bar(close=0.4), make_bar(close=0.3), make_bar(close=0.2)]
        assert consecutive_bars_below(bars, threshold=0.5) == 3

    def test_streak_breaks(self) -> None:
        bars = [
            make_bar(close=0.4),
            make_bar(close=0.6),  # above — breaks
            make_bar(close=0.2),
            make_bar(close=0.1),
        ]
        assert consecutive_bars_below(bars, threshold=0.5) == 2


# ---------- find_bar_at_or_before ----------


class TestFindBarAtOrBefore:
    def test_finds_match(self) -> None:
        bars = make_bars_sequence(count=5)
        # bars[2] open_time should be at minute=10
        target = bars[2].open_time_utc
        result = find_bar_at_or_before(bars, target)
        assert result is bars[2]

    def test_finds_before_target(self) -> None:
        bars = make_bars_sequence(count=5)
        # 1 second after bars[2]'s open_time → still bars[2]
        from datetime import timedelta

        target = bars[2].open_time_utc + timedelta(seconds=1)
        result = find_bar_at_or_before(bars, target)
        assert result is bars[2]

    def test_target_before_all_bars(self) -> None:
        bars = make_bars_sequence(count=5)
        target = datetime(2025, 1, 1, tzinfo=UTC)
        assert find_bar_at_or_before(bars, target) is None

    def test_empty_input(self) -> None:
        assert find_bar_at_or_before([], datetime.now(UTC)) is None
