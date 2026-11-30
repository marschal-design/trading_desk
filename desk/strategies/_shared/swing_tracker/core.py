"""Swing high / swing low detection on bar sequences."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal

from modules.candle_importer.models import Bar


@dataclass(frozen=True)
class Swing:
    """A confirmed swing point."""

    bar_index: int
    time: datetime
    price: float
    kind: Literal["high", "low"]


@dataclass
class SwingSet:
    """All swings found in a sequence. Highs and lows kept separate;
    each list is in chronological order (oldest first).
    """

    highs: list[Swing] = field(default_factory=list)
    lows: list[Swing] = field(default_factory=list)

    def latest_high(self) -> Swing | None:
        return self.highs[-1] if self.highs else None

    def latest_low(self) -> Swing | None:
        return self.lows[-1] if self.lows else None

    def highs_before(self, bar_index: int) -> list[Swing]:
        """Swing highs strictly before the given bar_index."""
        return [s for s in self.highs if s.bar_index < bar_index]

    def lows_before(self, bar_index: int) -> list[Swing]:
        return [s for s in self.lows if s.bar_index < bar_index]


StrictSide = Literal["both", "either"]


def find_swings(
    bars: Sequence[Bar],
    window: int = 5,
    strict_side: StrictSide = "both",
) -> SwingSet:
    """Find all swing highs and lows in a sequence using N-bar fractal rule.

    Two strictness modes:

    "both" (default — historical platform behavior):
        Bar at index i is a swing high if `bars[i].high` is STRICTLY greater
        than `bars[j].high` for ALL j in [i-window, i+window], j != i.
        Ties on either side disqualify.

    "either" (V17 SOL research semantics, sub-7L):
        Bar at index i is a swing high if:
          1. `bars[i].high` is the MAX of the window (>= all others), AND
          2. `bars[i].high` is STRICTLY greater than the max of at least
             ONE side (left-only OR right-only). Ties allowed on the
             other side.
        This recognizes flat-top swings where one bar in the window matches
        the peak but the other side is clearly lower — research V17 uses
        this to catch sweep candidates on SOL's flat-top consolidations.

    Edge bars (without `window` bars on both sides) are NOT eligible in
    either mode.

    Args:
        bars: chronological sequence (oldest first).
        window: half-window size. Default 5 (bar i compared to 5 bars each side).
        strict_side: "both" or "either". V17 uses "either".

    Returns:
        SwingSet with highs + lows lists, ordered chronologically.

    Raises:
        ValueError: if window < 1 or strict_side is invalid.
    """
    if window < 1:
        raise ValueError(f"window must be >= 1, got {window}")
    if strict_side not in ("both", "either"):
        raise ValueError(f"strict_side must be 'both' or 'either', got {strict_side!r}")
    if len(bars) < 2 * window + 1:
        return SwingSet()

    highs: list[Swing] = []
    lows: list[Swing] = []
    for i in range(window, len(bars) - window):
        center_high = bars[i].high
        center_low = bars[i].low
        is_high = _is_swing_high(bars, i, window, center_high, strict_side)
        is_low = _is_swing_low(bars, i, window, center_low, strict_side)
        if is_high:
            highs.append(Swing(bar_index=i, time=bars[i].open_time_utc, price=center_high, kind="high"))
        if is_low:
            lows.append(Swing(bar_index=i, time=bars[i].open_time_utc, price=center_low, kind="low"))
    return SwingSet(highs=highs, lows=lows)


def _is_swing_high(
    bars: Sequence[Bar],
    i: int,
    window: int,
    center: float,
    strict_side: StrictSide,
) -> bool:
    if strict_side == "both":
        return all(
            bars[j].high < center
            for j in range(i - window, i + window + 1)
            if j != i
        )
    # "either" — V17 research semantic: center is max of window AND
    # strictly greater than max of at least one side
    left_max = max(bars[j].high for j in range(i - window, i))
    right_max = max(bars[j].high for j in range(i + 1, i + window + 1))
    is_max = center >= left_max and center >= right_max
    strictly_greater_one_side = center > left_max or center > right_max
    return is_max and strictly_greater_one_side


def _is_swing_low(
    bars: Sequence[Bar],
    i: int,
    window: int,
    center: float,
    strict_side: StrictSide,
) -> bool:
    if strict_side == "both":
        return all(
            bars[j].low > center
            for j in range(i - window, i + window + 1)
            if j != i
        )
    # "either" — V17 research semantic
    left_min = min(bars[j].low for j in range(i - window, i))
    right_min = min(bars[j].low for j in range(i + 1, i + window + 1))
    is_min = center <= left_min and center <= right_min
    strictly_less_one_side = center < left_min or center < right_min
    return is_min and strictly_less_one_side


class SwingTracker:
    """Incremental swing tracker — feed bars one at a time, query latest swings.

    Useful for live strategies that receive on_candle bar-by-bar and want
    the swings up to "now" without re-scanning the whole history.

    Note: a swing at bar i is only **confirmed** after `window` more bars
    have passed (need bars on both sides to verify). So latest swings lag
    by `window` bars from the current bar — that's by design (fractal rule).
    """

    def __init__(self, window: int = 5, strict_side: StrictSide = "both") -> None:
        if window < 1:
            raise ValueError(f"window must be >= 1, got {window}")
        if strict_side not in ("both", "either"):
            raise ValueError(f"strict_side must be 'both' or 'either', got {strict_side!r}")
        self.window = window
        self.strict_side: StrictSide = strict_side
        self._bars: list[Bar] = []
        self._swings: SwingSet = SwingSet()
        # Track how far we've scanned — next bar to check is at index
        # len(_bars) - window - 1 because we need `window` bars on each side
        self._next_check_idx: int = 0

    def update(self, bar: Bar) -> SwingSet:
        """Add a bar and re-scan eligible center indices. Returns current
        SwingSet (cumulative, all confirmed swings so far).
        """
        self._bars.append(bar)
        n = len(self._bars)
        # New eligible center indices: i where i + window < n
        # So we check from self._next_check_idx up to n - window - 1
        max_idx = n - self.window - 1
        for i in range(self._next_check_idx, max_idx + 1):
            if i < self.window:
                continue  # need `window` bars BEFORE i too
            self._check_swing_at(i)
        self._next_check_idx = max(self._next_check_idx, max_idx + 1)
        return self._swings

    def _check_swing_at(self, i: int) -> None:
        center_high = self._bars[i].high
        center_low = self._bars[i].low
        is_high = _is_swing_high(self._bars, i, self.window, center_high, self.strict_side)
        is_low = _is_swing_low(self._bars, i, self.window, center_low, self.strict_side)
        if is_high:
            self._swings.highs.append(
                Swing(bar_index=i, time=self._bars[i].open_time_utc,
                      price=center_high, kind="high")
            )
        if is_low:
            self._swings.lows.append(
                Swing(bar_index=i, time=self._bars[i].open_time_utc,
                      price=center_low, kind="low")
            )

    @property
    def swings(self) -> SwingSet:
        """Read-only view of cumulative swings (confirmed so far)."""
        return self._swings
