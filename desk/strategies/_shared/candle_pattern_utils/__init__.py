"""candle_pattern_utils — classical candle pattern detection.

Public API:
  - is_engulfing(prev, cur, direction="auto")
  - is_pin_bar(bar, min_wick_ratio=2.0)
  - is_doji(bar, max_body_ratio=0.1)
  - is_inside_bar(prev, cur)
  - is_marubozu(bar, max_wick_ratio=0.05)

Pure functions, single-bar or 2-bar input. No threshold tuning state — caller
controls sensitivity via parameters.
"""

from __future__ import annotations

__version__ = "1.0.0"

from .core import (
    is_doji,
    is_engulfing,
    is_inside_bar,
    is_marubozu,
    is_pin_bar,
)

__all__ = [
    "is_doji",
    "is_engulfing",
    "is_inside_bar",
    "is_marubozu",
    "is_pin_bar",
]
