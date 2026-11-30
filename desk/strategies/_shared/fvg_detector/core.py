"""Fair Value Gap detection. Pure functions."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from modules.candle_importer.models import Bar


@dataclass(frozen=True)
class FvgZone:
    """A detected Fair Value Gap zone."""

    direction: Literal["bullish", "bearish"]
    zone_low: float
    zone_high: float
    center_bar_index: int  # the imbalance candle (bar i)
    height: float  # zone_high - zone_low


def detect_fvg_zones(bars: Sequence[Bar]) -> list[FvgZone]:
    """Find all Fair Value Gaps in the bar sequence.

    Iterates over bars[1:-1] as candidate center bars. For each candidate,
    checks if the surrounding 3-bar pattern forms an FVG.

    Args:
        bars: chronological sequence (oldest first). Needs at least 3 bars.

    Returns:
        List of FvgZone, in chronological order (oldest first).
    """
    zones: list[FvgZone] = []
    if len(bars) < 3:
        return zones
    for i in range(1, len(bars) - 1):
        prev = bars[i - 1]
        nxt = bars[i + 1]
        # Bullish FVG: next bar's low > prev bar's high
        if nxt.low > prev.high:
            zones.append(FvgZone(
                direction="bullish",
                zone_low=prev.high,
                zone_high=nxt.low,
                center_bar_index=i,
                height=nxt.low - prev.high,
            ))
        # Bearish FVG: next bar's high < prev bar's low
        elif nxt.high < prev.low:
            zones.append(FvgZone(
                direction="bearish",
                zone_low=nxt.high,
                zone_high=prev.low,
                center_bar_index=i,
                height=prev.low - nxt.high,
            ))
    return zones


def fvg_overlaps_zone(
    fvg: FvgZone,
    zone_low: float,
    zone_high: float,
    min_overlap_pct: float = 0.5,
) -> bool:
    """Check if an FVG overlaps a target zone by at least `min_overlap_pct`.

    Overlap is measured as: overlap_height / fvg.height. So if the FVG is
    entirely inside the target zone, overlap_pct = 1.0. If half the FVG is
    inside, 0.5.

    Args:
        fvg: the FVG zone
        zone_low, zone_high: the target zone (e.g. liquidity sweep zone)
        min_overlap_pct: minimum required overlap fraction (0.0 to 1.0).
                         Default 0.5 = at least 50% of FVG must be inside zone.

    Returns:
        True if overlap >= min_overlap_pct.

    Raises:
        ValueError: if zone_low > zone_high.
    """
    if zone_low > zone_high:
        raise ValueError(f"zone_low {zone_low} must be <= zone_high {zone_high}")
    if fvg.height == 0:
        return False
    overlap_low = max(fvg.zone_low, zone_low)
    overlap_high = min(fvg.zone_high, zone_high)
    overlap_height = max(0.0, overlap_high - overlap_low)
    return (overlap_height / fvg.height) >= min_overlap_pct
