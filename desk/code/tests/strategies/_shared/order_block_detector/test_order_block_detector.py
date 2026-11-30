"""Tests for strategies._shared.order_block_detector."""

from __future__ import annotations

import pytest
from strategies._shared.order_block_detector import detect_order_blocks

from tests.strategies._shared.conftest import make_bar


class TestDetectOrderBlocks:
    def test_bullish_ob(self) -> None:
        # bar i: red (close < open), small body
        # bar i+1: green (close > open), wide range (>= 1 ATR)
        bars = [
            make_bar(open=1.010, high=1.012, low=1.005, close=1.007),  # red
            make_bar(open=1.007, high=1.030, low=1.005, close=1.028),  # green, wide
        ]
        atrs = [0.010, 0.010]  # range 0.025 >= 1.0 * 0.010
        result = detect_order_blocks(bars, atrs, min_displacement_atr=1.0)
        assert len(result) == 1
        assert result[0].direction == "bullish"
        assert result[0].zone_low == 1.005
        assert result[0].zone_high == 1.012
        assert result[0].bar_index == 0

    def test_bearish_ob(self) -> None:
        bars = [
            make_bar(open=1.005, high=1.012, low=1.005, close=1.010),  # green
            make_bar(open=1.010, high=1.012, low=0.985, close=0.987),  # red, wide
        ]
        atrs = [0.010, 0.010]
        result = detect_order_blocks(bars, atrs, min_displacement_atr=1.0)
        assert len(result) == 1
        assert result[0].direction == "bearish"

    def test_weak_next_bar_no_ob(self) -> None:
        # Next bar's range too small relative to ATR
        bars = [
            make_bar(open=1.010, high=1.012, low=1.005, close=1.007),  # red
            make_bar(open=1.007, high=1.012, low=1.005, close=1.010),  # weak green
        ]
        atrs = [0.010, 0.100]  # ATR much bigger than next range
        assert detect_order_blocks(bars, atrs, min_displacement_atr=1.0) == []

    def test_mismatched_lengths_raises(self) -> None:
        bars = [make_bar(), make_bar()]
        with pytest.raises(ValueError, match="equal length"):
            detect_order_blocks(bars, [0.001], min_displacement_atr=1.0)

    def test_zero_atr_skipped(self) -> None:
        bars = [make_bar(), make_bar()]
        # ATR=0 → skip silently
        result = detect_order_blocks(bars, [0.0, 0.0])
        assert result == []
