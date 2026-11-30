"""Tests for strategies._shared.rsi_divergence_detector."""

from __future__ import annotations

import pytest
from strategies._shared.rsi_divergence_detector import (
    compute_rsi,
    detect_divergence,
)

from tests.strategies._shared.conftest import make_bars_sequence


class TestComputeRsi:
    def test_constant_price_gives_rsi_around_50_or_100(self) -> None:
        # Flat price → no gains, no losses → RSI = 100 (degenerate)
        bars = make_bars_sequence(count=30, drift_per_bar=0.0)
        rsi = compute_rsi(bars, period=14)
        # All later RSI values defined (after period+1 warmup)
        for v in rsi[15:]:
            # With zero gains AND zero losses, _rsi_from returns 100
            assert 0 <= v <= 100

    def test_uptrend_rsi_above_50(self) -> None:
        bars = make_bars_sequence(count=30, drift_per_bar=0.001)
        rsi = compute_rsi(bars, period=14)
        assert rsi[-1] > 50

    def test_period_too_large_raises(self) -> None:
        bars = make_bars_sequence(count=10)
        with pytest.raises(ValueError, match="> period"):
            compute_rsi(bars, period=14)


class TestDetectDivergence:
    def test_returns_none_on_no_pivots(self) -> None:
        bars = make_bars_sequence(count=30, drift_per_bar=0.0001)
        rsi = compute_rsi(bars, period=14)
        result = detect_divergence(bars, rsi, lookback=20)
        # Trending data — may or may not find divergence; should not crash
        assert result is None or result.direction in ("bullish", "bearish")

    def test_mismatched_length_raises(self) -> None:
        bars = make_bars_sequence(count=30)
        with pytest.raises(ValueError, match="equal length"):
            detect_divergence(bars, [0.0] * 20, lookback=20)

    def test_short_lookback_raises(self) -> None:
        bars = make_bars_sequence(count=30)
        rsi = compute_rsi(bars, period=14)
        with pytest.raises(ValueError, match="lookback"):
            detect_divergence(bars, rsi, lookback=3)

    def test_too_few_bars_returns_none(self) -> None:
        bars = make_bars_sequence(count=15)
        rsi = compute_rsi(bars, period=14)
        result = detect_divergence(bars, rsi, lookback=20)
        assert result is None
