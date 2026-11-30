"""bar_utils — low-level bar manipulation helpers.

Public API:
  - last_n_bars(bars, n)
  - highest_high(bars)
  - lowest_low(bars)
  - consecutive_bars_above(bars, threshold, field="close")
  - consecutive_bars_below(bars, threshold, field="close")
  - find_bar_at_or_before(bars, timestamp)

All functions are pure (no I/O, no global state, no time.time() calls). Bars
are passed in via the standard `Bar` dataclass from `modules.candle_importer.models`.
"""

from __future__ import annotations

__version__ = "1.0.0"

from .core import (
    consecutive_bars_above,
    consecutive_bars_below,
    find_bar_at_or_before,
    highest_high,
    last_n_bars,
    lowest_low,
)

__all__ = [
    "consecutive_bars_above",
    "consecutive_bars_below",
    "find_bar_at_or_before",
    "highest_high",
    "last_n_bars",
    "lowest_low",
]
