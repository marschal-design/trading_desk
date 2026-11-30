"""time_in_trade_tracker — strategy-side bar counter since fill.

Complements platform-enforced `max_bars_in_trade` (P3 in PaperTraderWinglet).
Strategy can use this to make exit-timing decisions (e.g. tighten SL after
N bars, take partial after M bars) without waiting for the platform's hard
force-close.

Public API:
  - BarCountTracker(start_bar_idx)
  - tracker.bars_since(current_bar_idx) -> int
  - tracker.minutes_since(current_time) -> int (if strategy prefers wall-clock)
  - elapsed_bars(open_bar_index, current_bar_index) -> int (functional alt)

Pure functions / pure state object. Strategy stores its own tracker
keyed by ticket_id in self.state.
"""

from __future__ import annotations

__version__ = "1.0.0"

from .core import BarCountTracker, elapsed_bars

__all__ = ["BarCountTracker", "elapsed_bars"]
