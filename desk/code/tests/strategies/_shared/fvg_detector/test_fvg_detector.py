"""Tests for strategies._shared.fvg_detector."""

from __future__ import annotations

import pytest
from strategies._shared.fvg_detector import (
    FvgZone,
    detect_fvg_zones,
    fvg_overlaps_zone,
)

from tests.strategies._shared.conftest import make_bar

# ---------- detect_fvg_zones ----------


class TestDetectFvgZones:
    def test_bullish_fvg(self) -> None:
        # Bar i-1.high=1.00, bar i (huge bullish), bar i+1.low=1.05
        # → gap from 1.00 to 1.05
        bars = [
            make_bar(open=0.99, high=1.00, low=0.98, close=0.99),
            make_bar(open=1.00, high=1.06, low=1.00, close=1.05),  # imbalance
            make_bar(open=1.05, high=1.08, low=1.05, close=1.07),
        ]
        zones = detect_fvg_zones(bars)
        assert len(zones) == 1
        assert zones[0].direction == "bullish"
        assert zones[0].zone_low == 1.00
        assert zones[0].zone_high == 1.05
        assert zones[0].center_bar_index == 1
        assert zones[0].height == pytest.approx(0.05)

    def test_bearish_fvg(self) -> None:
        # Bar i-1.low=1.10, bar i (huge bearish), bar i+1.high=1.05
        bars = [
            make_bar(open=1.11, high=1.12, low=1.10, close=1.11),
            make_bar(open=1.10, high=1.10, low=1.04, close=1.05),
            make_bar(open=1.05, high=1.05, low=1.02, close=1.03),
        ]
        zones = detect_fvg_zones(bars)
        assert len(zones) == 1
        assert zones[0].direction == "bearish"
        assert zones[0].zone_low == 1.05
        assert zones[0].zone_high == 1.10

    def test_no_fvg_normal_overlap(self) -> None:
        # All bars overlap → no gap
        bars = [
            make_bar(open=1.00, high=1.02, low=0.98, close=1.01),
            make_bar(open=1.01, high=1.03, low=0.99, close=1.02),
            make_bar(open=1.02, high=1.04, low=1.00, close=1.03),
        ]
        assert detect_fvg_zones(bars) == []

    def test_short_sequence_returns_empty(self) -> None:
        bars = [make_bar(), make_bar()]
        assert detect_fvg_zones(bars) == []

    def test_multiple_fvgs(self) -> None:
        bars = [
            make_bar(high=1.00, low=0.98),
            make_bar(high=1.06, low=1.00),
            make_bar(high=1.10, low=1.05),
            make_bar(high=1.12, low=1.10),
            make_bar(high=1.20, low=1.15),
        ]
        zones = detect_fvg_zones(bars)
        # Each center bar 1, 2, 3 creates an FVG because each step is a clean gap:
        # bar 1 center: prev.high=1.00, next.low=1.05 → FVG 1.00→1.05
        # bar 2 center: prev.high=1.06, next.low=1.10 → FVG 1.06→1.10
        # bar 3 center: prev.high=1.10, next.low=1.15 → FVG 1.10→1.15
        assert len(zones) == 3
        assert zones[0].zone_low == pytest.approx(1.00)
        assert zones[1].zone_low == pytest.approx(1.06)
        assert zones[2].zone_low == pytest.approx(1.10)


# ---------- fvg_overlaps_zone ----------


class TestFvgOverlapsZone:
    def test_full_overlap(self) -> None:
        fvg = FvgZone(
            direction="bullish", zone_low=1.00, zone_high=1.05, center_bar_index=1, height=0.05
        )
        # Target zone fully contains FVG
        assert fvg_overlaps_zone(fvg, zone_low=0.95, zone_high=1.10) is True

    def test_partial_overlap_above_threshold(self) -> None:
        fvg = FvgZone(
            direction="bullish", zone_low=1.00, zone_high=1.05, center_bar_index=1, height=0.05
        )
        # Target zone covers 1.02 to 1.10 — overlap is 1.02 to 1.05 = 0.03 / 0.05 = 60%
        assert fvg_overlaps_zone(fvg, zone_low=1.02, zone_high=1.10, min_overlap_pct=0.5) is True

    def test_partial_overlap_below_threshold(self) -> None:
        fvg = FvgZone(
            direction="bullish", zone_low=1.00, zone_high=1.05, center_bar_index=1, height=0.05
        )
        # Target 1.04 to 1.10 — overlap 0.01 / 0.05 = 20%
        assert fvg_overlaps_zone(fvg, zone_low=1.04, zone_high=1.10, min_overlap_pct=0.5) is False

    def test_no_overlap(self) -> None:
        fvg = FvgZone(
            direction="bullish", zone_low=1.00, zone_high=1.05, center_bar_index=1, height=0.05
        )
        assert fvg_overlaps_zone(fvg, zone_low=1.10, zone_high=1.20) is False

    def test_zone_low_greater_than_high_raises(self) -> None:
        fvg = FvgZone(
            direction="bullish", zone_low=1.00, zone_high=1.05, center_bar_index=1, height=0.05
        )
        with pytest.raises(ValueError, match="must be <="):
            fvg_overlaps_zone(fvg, zone_low=1.10, zone_high=1.00)

    def test_zero_height_returns_false(self) -> None:
        fvg = FvgZone(
            direction="bullish", zone_low=1.00, zone_high=1.00, center_bar_index=1, height=0.0
        )
        assert fvg_overlaps_zone(fvg, zone_low=0.95, zone_high=1.05) is False
