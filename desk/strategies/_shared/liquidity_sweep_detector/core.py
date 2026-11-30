"""Liquidity sweep detection. Pure function.

Reproduces V17 SOL Liquidity Sweep Reversion sweep semantics on a per-bar basis.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from modules.candle_importer.models import Bar
from strategies._shared.swing_tracker import Swing


@dataclass(frozen=True)
class SweepResult:
    """A confirmed liquidity sweep event."""

    direction: Literal["up", "down"]
    swing_price: float
    wick_extreme: float  # bar.high for up sweep, bar.low for down sweep
    threshold_used: float  # the threshold beyond swing (swing + wick_atr_frac*atr)
    close: float


def detect_sweep(
    bar: Bar,
    swing: Swing,
    atr: float,
    min_wick_atr_frac: float = 0.3,
    next_bar: Bar | None = None,
) -> SweepResult | None:
    """Detect a liquidity sweep on a single bar against a single swing.

    Two close-back windows:
      - Default (next_bar=None): close-back must happen on the SAME bar
        that wicked beyond the swing. Single-bar semantic, the original
        7b behavior.
      - With next_bar (sub-7L V17 semantic): wick beyond happens on `bar`,
        but close-back is accepted on EITHER `bar` OR `next_bar`. Matches
        V17 research `SWEEP_CLOSE_BACK_WINDOW=2`. Use this when the
        strategy can wait one additional bar for confirmation.

    Args:
        bar: candidate sweep bar (the one that wicked beyond)
        swing: the swing to test against. `swing.kind` determines direction:
               - "high" → checks for UP sweep (wick above swing_high, close below)
               - "low"  → checks for DOWN sweep (wick below swing_low, close above)
        atr: ATR at the bar's time (used for threshold scaling)
        min_wick_atr_frac: minimum wick-beyond-swing in units of ATR (default 0.3)
        next_bar: optional follow-up bar. If provided, close-back acceptance
                  extends to this bar's close. Wick-beyond MUST still happen
                  on `bar` itself.

    Returns:
        SweepResult if the bar swept the swing; None otherwise. The
        `close` field carries the confirming bar's close (either `bar` or
        `next_bar` depending on which one closed back inside).

    Raises:
        ValueError: if atr <= 0 or min_wick_atr_frac < 0.
    """
    if atr <= 0:
        raise ValueError(f"atr must be > 0, got {atr}")
    if min_wick_atr_frac < 0:
        raise ValueError(f"min_wick_atr_frac must be >= 0, got {min_wick_atr_frac}")

    threshold = min_wick_atr_frac * atr

    if swing.kind == "high":
        # UP sweep: wick above swing_high + threshold, close back below swing
        sweep_level = swing.price + threshold
        if bar.high < sweep_level:
            return None  # wick condition not met on the candidate bar
        # Check close-back on the candidate bar first
        if bar.close < swing.price:
            return SweepResult(
                direction="up",
                swing_price=swing.price,
                wick_extreme=bar.high,
                threshold_used=threshold,
                close=bar.close,
            )
        # V17 close-back-window: fall through to next_bar if provided
        if next_bar is not None and next_bar.close < swing.price:
            return SweepResult(
                direction="up",
                swing_price=swing.price,
                wick_extreme=bar.high,
                threshold_used=threshold,
                close=next_bar.close,
            )
        return None
    elif swing.kind == "low":
        # DOWN sweep: wick below swing_low - threshold, close back above swing
        sweep_level = swing.price - threshold
        if bar.low > sweep_level:
            return None
        if bar.close > swing.price:
            return SweepResult(
                direction="down",
                swing_price=swing.price,
                wick_extreme=bar.low,
                threshold_used=threshold,
                close=bar.close,
            )
        if next_bar is not None and next_bar.close > swing.price:
            return SweepResult(
                direction="down",
                swing_price=swing.price,
                wick_extreme=bar.low,
                threshold_used=threshold,
                close=next_bar.close,
            )
        return None
    return None
