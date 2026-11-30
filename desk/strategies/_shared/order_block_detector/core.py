"""ICT order block detection. Pure function."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from modules.candle_importer.models import Bar


@dataclass(frozen=True)
class OrderBlock:
    """An ICT order block — institutional supply/demand zone."""

    direction: Literal["bullish", "bearish"]
    zone_low: float
    zone_high: float
    bar_index: int  # the OB candle itself (last opposite-color before move)
    height: float


def detect_order_blocks(
    bars: Sequence[Bar],
    atrs: Sequence[float],
    min_displacement_atr: float = 1.0,
) -> list[OrderBlock]:
    """Find ICT order blocks in the bar sequence.

    Bullish OB: a red candle (close < open) immediately followed by a green
                candle whose range >= min_displacement_atr * ATR[i+1].
                Zone = (low, high) of the OB candle.
    Bearish OB: mirror — green candle followed by strong red.

    Args:
        bars: chronological sequence. Needs len >= 2.
        atrs: ATR series aligned to bars (same length). atrs[i] = ATR at bar i.
        min_displacement_atr: range threshold for "strong" move (default 1.0).

    Returns:
        List of OrderBlock objects, chronologically ordered.

    Raises:
        ValueError: if len(bars) != len(atrs) or min_displacement_atr < 0.
    """
    if min_displacement_atr < 0:
        raise ValueError(
            f"min_displacement_atr must be >= 0, got {min_displacement_atr}"
        )
    if len(bars) != len(atrs):
        raise ValueError(
            f"bars ({len(bars)}) and atrs ({len(atrs)}) must have equal length"
        )

    out: list[OrderBlock] = []
    for i in range(len(bars) - 1):
        ob = bars[i]
        nxt = bars[i + 1]
        atr_next = atrs[i + 1]
        if atr_next <= 0:
            continue
        next_range = nxt.high - nxt.low
        if next_range < min_displacement_atr * atr_next:
            continue
        ob_red = ob.close < ob.open
        ob_green = ob.close > ob.open
        nxt_green = nxt.close > nxt.open
        nxt_red = nxt.close < nxt.open
        if ob_red and nxt_green:
            out.append(OrderBlock(
                direction="bullish",
                zone_low=ob.low,
                zone_high=ob.high,
                bar_index=i,
                height=ob.high - ob.low,
            ))
        elif ob_green and nxt_red:
            out.append(OrderBlock(
                direction="bearish",
                zone_low=ob.low,
                zone_high=ob.high,
                bar_index=i,
                height=ob.high - ob.low,
            ))
    return out
