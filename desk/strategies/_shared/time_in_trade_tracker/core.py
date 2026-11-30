"""Bar count tracking since fill."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta


@dataclass
class BarCountTracker:
    """Tracks bars elapsed since a position was opened.

    Strategy creates one tracker per open ticket and updates it as candles
    arrive. Reads `bars_since(current_idx)` for time-aware decisions.

    For wall-clock-based decisions (e.g. "exit after 4 hours regardless of
    timeframe"), use `minutes_since(now)` instead.
    """

    start_bar_index: int
    start_time: datetime | None = None

    def bars_since(self, current_bar_index: int) -> int:
        """Bars elapsed since fill bar. start_bar_index counts as bar 0."""
        if current_bar_index < self.start_bar_index:
            return 0
        return current_bar_index - self.start_bar_index

    def minutes_since(self, current_time: datetime) -> int:
        """Wall-clock minutes since fill. Requires `start_time` set."""
        if self.start_time is None:
            raise ValueError("BarCountTracker.start_time not set; use bars_since instead")
        if current_time.tzinfo is None:
            raise ValueError("current_time must be timezone-aware")
        if self.start_time.tzinfo is None:
            raise ValueError("start_time must be timezone-aware")
        delta: timedelta = current_time - self.start_time
        return int(delta.total_seconds() // 60)


def elapsed_bars(open_bar_index: int, current_bar_index: int) -> int:
    """Functional alternative to BarCountTracker.bars_since.

    Useful when strategy stores `open_bar_index` directly in its state dict
    and doesn't need a separate tracker object.
    """
    if current_bar_index < open_bar_index:
        return 0
    return current_bar_index - open_bar_index
