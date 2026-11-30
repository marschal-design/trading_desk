"""Tests for strategies._shared.adx_filter."""

from __future__ import annotations

import pytest
from strategies._shared.adx_filter import compute_adx, compute_adx_series, is_trending

from tests.strategies._shared.conftest import make_bars_sequence


class TestComputeAdxSeries:
    def test_basic_computation(self) -> None:
        bars = make_bars_sequence(count=50, drift_per_bar=0.0001)
        series = compute_adx_series(bars, period=14)
        assert len(series) == 50
        assert all(v >= 0 for v in series)
        # Should converge to non-zero in trending data
        assert series[-1] > 0

    def test_period_too_large_raises(self) -> None:
        bars = make_bars_sequence(count=10)
        with pytest.raises(ValueError, match="2.period"):
            compute_adx_series(bars, period=10)

    def test_period_zero_raises(self) -> None:
        bars = make_bars_sequence(count=50)
        with pytest.raises(ValueError, match="period must be >= 1"):
            compute_adx_series(bars, period=0)


class TestComputeAdx:
    def test_returns_last_value(self) -> None:
        bars = make_bars_sequence(count=50, drift_per_bar=0.0001)
        adx = compute_adx(bars, period=14)
        series = compute_adx_series(bars, period=14)
        assert adx == series[-1]


class TestIsTrending:
    def test_above_threshold(self) -> None:
        assert is_trending(30.0, threshold=25.0) is True

    def test_below_threshold(self) -> None:
        assert is_trending(20.0, threshold=25.0) is False

    def test_at_threshold(self) -> None:
        # Strict >
        assert is_trending(25.0, threshold=25.0) is False

    def test_negative_threshold_raises(self) -> None:
        with pytest.raises(ValueError, match=">= 0"):
            is_trending(25.0, threshold=-1.0)
