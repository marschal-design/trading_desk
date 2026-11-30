"""Tests for strategies._shared.volume_profile."""

from __future__ import annotations

import pytest
from strategies._shared.volume_profile import (
    compute_initial_balance,
    compute_volume_profile,
)

from tests.strategies._shared.conftest import make_bar, make_bars_sequence


class TestComputeVolumeProfile:
    def test_single_bar_profile(self) -> None:
        bars = [make_bar(high=1.010, low=1.000, close=1.005, volume=100.0)]
        result = compute_volume_profile(bars, bin_size=0.001)
        assert result.poc >= 1.000
        assert result.poc <= 1.010

    def test_concentrated_volume_at_poc(self) -> None:
        # All bars in similar range → POC near center
        bars = make_bars_sequence(count=10, drift_per_bar=0.0, spread=0.001)
        result = compute_volume_profile(bars, bin_size=0.0005)
        # POC + value area should both be near the center price
        assert result.val <= result.poc <= result.vah

    def test_empty_bars_raises(self) -> None:
        with pytest.raises(ValueError, match="at least one bar"):
            compute_volume_profile([], bin_size=0.001)

    def test_negative_bin_size_raises(self) -> None:
        bars = [make_bar()]
        with pytest.raises(ValueError, match="bin_size"):
            compute_volume_profile(bars, bin_size=-0.001)

    def test_value_area_pct_out_of_range(self) -> None:
        bars = [make_bar()]
        with pytest.raises(ValueError, match="value_area_pct"):
            compute_volume_profile(bars, bin_size=0.001, value_area_pct=0.0)
        with pytest.raises(ValueError, match="value_area_pct"):
            compute_volume_profile(bars, bin_size=0.001, value_area_pct=1.5)


class TestComputeInitialBalance:
    def test_basic(self) -> None:
        bars = [
            make_bar(high=1.010, low=1.000),
            make_bar(high=1.015, low=0.995),
            make_bar(high=1.012, low=1.002),
        ]
        ib_low, ib_high = compute_initial_balance(bars)
        assert ib_low == 0.995
        assert ib_high == 1.015

    def test_empty_raises(self) -> None:
        with pytest.raises(ValueError, match="at least one bar"):
            compute_initial_balance([])
