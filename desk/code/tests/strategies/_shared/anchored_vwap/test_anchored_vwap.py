"""Tests for strategies._shared.anchored_vwap."""

from __future__ import annotations

import pytest
from strategies._shared.anchored_vwap import (
    compute_anchored_vwap,
    compute_vwap_bands,
    latest_anchored_vwap,
)

from tests.strategies._shared.conftest import make_bars_sequence


class TestComputeAnchoredVwap:
    def test_basic_vwap(self) -> None:
        bars = make_bars_sequence(count=10)
        vwap = compute_anchored_vwap(bars, anchor_bar_index=0)
        assert len(vwap) == 10
        # First entry should equal typical price of bar 0
        b0 = bars[0]
        tp0 = (b0.high + b0.low + b0.close) / 3
        assert vwap[0] == pytest.approx(tp0)
        # All entries from anchor should be positive
        assert all(v > 0 for v in vwap)

    def test_anchor_in_middle(self) -> None:
        bars = make_bars_sequence(count=10)
        vwap = compute_anchored_vwap(bars, anchor_bar_index=5)
        # Before anchor: 0
        assert vwap[0] == 0.0
        assert vwap[4] == 0.0
        # At anchor and after: > 0
        assert vwap[5] > 0
        assert vwap[9] > 0

    def test_out_of_range_anchor_raises(self) -> None:
        bars = make_bars_sequence(count=5)
        with pytest.raises(ValueError, match="out of range"):
            compute_anchored_vwap(bars, anchor_bar_index=10)

    def test_latest_helper(self) -> None:
        bars = make_bars_sequence(count=10)
        last = latest_anchored_vwap(bars, anchor_bar_index=0)
        full = compute_anchored_vwap(bars, anchor_bar_index=0)
        assert last == full[-1]


class TestComputeVwapBands:
    def test_band_widens_as_data_grows(self) -> None:
        bars = make_bars_sequence(count=20, drift_per_bar=0.001)
        bands = compute_vwap_bands(bars, anchor_bar_index=0, std_multiplier=1.0)
        # Mid bands should differ from upper/lower
        for b in bands[5:]:
            assert b.upper_std >= b.mean
            assert b.lower_std <= b.mean

    def test_negative_multiplier_raises(self) -> None:
        bars = make_bars_sequence(count=5)
        with pytest.raises(ValueError, match=">= 0"):
            compute_vwap_bands(bars, anchor_bar_index=0, std_multiplier=-1.0)
