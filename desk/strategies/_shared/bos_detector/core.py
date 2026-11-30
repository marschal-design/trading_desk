"""Break of Structure detector. Pure function."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from modules.candle_importer.models import Bar
from strategies._shared.swing_tracker import SwingSet


@dataclass(frozen=True)
class BosResult:
    """A confirmed Break of Structure event."""

    direction: Literal["bullish", "bearish"]
    break_price: float
    swing_price: float
    break_bar_index: int  # index in the input bars sequence
    swing_bar_index: int  # index of the swing that was broken


def detect_bos(
    bars: Sequence[Bar],
    swings: SwingSet,
    direction: Literal["bullish", "bearish", "auto"] = "auto",
    *,
    atr: float | None = None,
    min_displacement_atr_mult: float | None = None,
    max_range_atr_mult: float | None = None,
    min_body_pct_beyond: float | None = None,
) -> BosResult | None:
    """Detect Break of Structure on the LATEST bar.

    Bullish BOS: latest bar's close > most recent swing high (occurring
                 before the current bar)
    Bearish BOS: latest bar's close < most recent swing low

    Optional anti-pattern filters (V17 SOL semantic, sub-7L audit fix V6):
      - `min_displacement_atr_mult`: reject when bar range < threshold × ATR
        (V17 uses 1.0). Filters tiny low-conviction breaks.
      - `max_range_atr_mult`: reject when bar range > threshold × ATR
        (V17 uses 2.0). Filters overextended breaks that often retrace.
      - `min_body_pct_beyond`: require the body to cover at least
        `min_body_pct_beyond × body_size` of the distance beyond the
        broken swing (V17 uses 0.5). Filters wick-only breaks that
        close just barely past the swing.

    Anti-pattern filters are OPT-IN. If any of the three is non-None,
    `atr` MUST be provided. With all four params None (default), the
    function behaves exactly as in 1.0.0 — pure close-beyond-swing.

    Args:
        bars: chronological sequence; the LAST bar is the candidate breakout
        swings: pre-computed SwingSet
        direction: filter — "bullish" only checks against swing highs,
                   "bearish" only swing lows, "auto" returns either
        atr: ATR at the candidate bar's time (required if any anti-pattern set)
        min_displacement_atr_mult: AP — displacement floor (V17: 1.0)
        max_range_atr_mult: AP — range cap (V17: 2.0)
        min_body_pct_beyond: AP — body-cover requirement (V17: 0.5)

    Returns:
        BosResult if the latest bar breaks structure AND passes any
        configured anti-patterns; None otherwise.

    Raises:
        ValueError: if bars is empty, or anti-pattern set without atr.
    """
    if not bars:
        raise ValueError("detect_bos requires at least one bar")
    if (
        min_displacement_atr_mult is not None
        or max_range_atr_mult is not None
    ) and (atr is None or atr <= 0):
        raise ValueError(
            "anti-pattern displacement/range filters require atr > 0"
        )

    last_idx = len(bars) - 1
    last_bar = bars[last_idx]

    # Bar-shape anti-pattern checks: these short-circuit the whole search
    # if the candidate bar's geometry disqualifies it as a BOS bar
    # regardless of which swing it might break.
    bar_range = last_bar.high - last_bar.low
    body = abs(last_bar.close - last_bar.open)
    if bar_range == 0 or body == 0:
        # A zero-range or zero-body bar can't validly BOS in any AP regime
        if any(
            p is not None
            for p in (min_displacement_atr_mult, max_range_atr_mult, min_body_pct_beyond)
        ):
            return None
    if min_displacement_atr_mult is not None and atr is not None:
        if bar_range < min_displacement_atr_mult * atr:
            return None
    if max_range_atr_mult is not None and atr is not None:
        if bar_range > max_range_atr_mult * atr:
            return None

    def _passes_body_cover(beyond: float) -> bool:
        """AP1: body must cover ≥ min_body_pct_beyond × body of the
        distance beyond the broken swing. Returns True if passes or
        filter not configured."""
        if min_body_pct_beyond is None:
            return True
        if body == 0:
            return False
        return beyond >= min_body_pct_beyond * body

    bullish_result: BosResult | None = None
    bearish_result: BosResult | None = None

    if direction in ("bullish", "auto"):
        for sh in reversed(swings.highs):
            if sh.bar_index >= last_idx:
                continue
            if last_bar.close > sh.price:
                beyond = last_bar.close - sh.price
                if not _passes_body_cover(beyond):
                    continue  # try the next-older swing
                bullish_result = BosResult(
                    direction="bullish",
                    break_price=last_bar.close,
                    swing_price=sh.price,
                    break_bar_index=last_idx,
                    swing_bar_index=sh.bar_index,
                )
                break

    if direction in ("bearish", "auto"):
        for sl in reversed(swings.lows):
            if sl.bar_index >= last_idx:
                continue
            if last_bar.close < sl.price:
                beyond = sl.price - last_bar.close
                if not _passes_body_cover(beyond):
                    continue
                bearish_result = BosResult(
                    direction="bearish",
                    break_price=last_bar.close,
                    swing_price=sl.price,
                    break_bar_index=last_idx,
                    swing_bar_index=sl.bar_index,
                )
                break

    if direction == "bullish":
        return bullish_result
    if direction == "bearish":
        return bearish_result
    # auto — return whichever fires; if both, prefer the one whose swing is more recent
    if bullish_result and bearish_result:
        return bullish_result if bullish_result.swing_bar_index > bearish_result.swing_bar_index else bearish_result
    return bullish_result or bearish_result
