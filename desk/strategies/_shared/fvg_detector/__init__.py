"""fvg_detector — Fair Value Gap detection on 3-bar pattern.

A Fair Value Gap (FVG) is a 3-bar pattern indicating imbalance:
  - Bullish FVG: bars[i+1].low > bars[i-1].high  → gap between
                 bar i-1's high and bar i+1's low (zone of unfilled buying)
  - Bearish FVG: bars[i+1].high < bars[i-1].low  → gap between
                 bar i-1's low and bar i+1's high (unfilled selling)

The center bar (i) is the "imbalance candle" — strong move that gapped
through the prior bar's range.

Public API:
  - detect_fvg_zones(bars) -> list[FvgZone]
  - fvg_overlaps_zone(fvg, zone_low, zone_high, min_overlap_pct) -> bool
  - FvgZone dataclass: (direction, zone_low, zone_high, center_bar_index, height)

Pure functions.
"""

from __future__ import annotations

__version__ = "1.0.0"

from .core import FvgZone, detect_fvg_zones, fvg_overlaps_zone

__all__ = ["FvgZone", "detect_fvg_zones", "fvg_overlaps_zone"]
