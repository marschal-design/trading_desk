"""Tests for strategies._shared.atr_helper."""

from __future__ import annotations

import pytest
from strategies._shared.atr_helper import (
    compute_atr,
    compute_atr_series,
    compute_true_range,
)

from tests.strategies._shared.conftest import make_bar, make_bars_sequence

# ---------- compute_true_range ----------


class TestComputeTrueRange:
    def test_basic_inside_prev_range(self) -> None:
        prev = make_bar(high=1.10, low=1.00, close=1.05)
        cur = make_bar(high=1.08, low=1.02, close=1.06)
        # TR = max(1.08-1.02, |1.08-1.05|, |1.02-1.05|) = max(0.06, 0.03, 0.03) = 0.06
        assert compute_true_range(prev, cur) == pytest.approx(0.06)

    def test_gap_up_extends_tr(self) -> None:
        prev = make_bar(high=1.10, low=1.00, close=1.05)
        cur = make_bar(high=1.20, low=1.15, close=1.18)
        # TR = max(0.05, |1.20-1.05|, |1.15-1.05|) = max(0.05, 0.15, 0.10) = 0.15
        assert compute_true_range(prev, cur) == pytest.approx(0.15)

    def test_gap_down_extends_tr(self) -> None:
        prev = make_bar(high=1.10, low=1.00, close=1.05)
        cur = make_bar(high=0.95, low=0.90, close=0.93)
        # TR = max(0.05, |0.95-1.05|, |0.90-1.05|) = max(0.05, 0.10, 0.15) = 0.15
        assert compute_true_range(prev, cur) == pytest.approx(0.15)


# ---------- compute_atr_series ----------


class TestComputeAtrSeries:
    def test_basic_computation(self) -> None:
        # 20 bars with constant range = 0.001 → ATR should converge to 0.001
        bars = make_bars_sequence(count=20, spread=0.0005)
        # spread=0.0005 means range = 0.0015 per bar (high - low = (center+0.001) - (center-0.001))
        # Actually with spread=0.0005 in our helper: high=center+0.001, low=center-0.001 → range=0.002
        # Just test that result is positive + reasonable
        series = compute_atr_series(bars, period=5)
        assert len(series) == 20
        assert all(v > 0 for v in series)
        # Last value should be close to typical TR
        assert series[-1] > 0.0005
        assert series[-1] < 0.005

    def test_period_too_large_raises(self) -> None:
        bars = make_bars_sequence(count=5)
        with pytest.raises(ValueError, match="need len.bars. > period"):
            compute_atr_series(bars, period=10)

    def test_period_zero_raises(self) -> None:
        bars = make_bars_sequence(count=20)
        with pytest.raises(ValueError, match="period must be >= 1"):
            compute_atr_series(bars, period=0)

    def test_wilder_smoothing_property(self) -> None:
        """ATR should not change dramatically bar-to-bar (smoothed)."""
        bars = make_bars_sequence(count=30)
        series = compute_atr_series(bars, period=14)
        # Compare consecutive ATRs after warmup
        for i in range(15, len(series)):
            change_ratio = abs(series[i] - series[i - 1]) / series[i - 1]
            assert change_ratio < 0.5, f"ATR jumped >50% at bar {i}: {series[i - 1]} → {series[i]}"


# ---------- compute_atr ----------


class TestComputeAtr:
    def test_returns_last_value(self) -> None:
        bars = make_bars_sequence(count=30)
        single = compute_atr(bars, period=14)
        series = compute_atr_series(bars, period=14)
        assert single == series[-1]

    def test_known_scenario(self) -> None:
        # 15 bars with range exactly 0.01 each, gaps zero
        # TR is always 0.01 → ATR settles at 0.01
        from datetime import UTC, datetime, timedelta

        from modules.candle_importer.models import Bar, Timeframe

        bars = []
        for i in range(15):
            center = 1.0
            bars.append(
                Bar(
                    symbol="AUDUSD",
                    timeframe=Timeframe.M5,
                    open_time_utc=datetime(2026, 5, 18, 10, 0, tzinfo=UTC)
                    + timedelta(minutes=5 * i),
                    open=center,
                    high=center + 0.005,
                    low=center - 0.005,
                    close=center,
                    volume=100.0,
                    source="test",
                )
            )
        # range = 0.01 every bar, no gaps → TR = 0.01 every bar
        atr = compute_atr(bars, period=14)
        assert atr == pytest.approx(0.01)
