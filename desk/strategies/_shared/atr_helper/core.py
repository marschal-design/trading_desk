"""ATR (Average True Range) with Wilder smoothing. Pure functions."""

from __future__ import annotations

from collections.abc import Sequence

from modules.candle_importer.models import Bar


def compute_true_range(prev: Bar, cur: Bar) -> float:
    """True Range of `cur` given previous bar `prev`.

    TR = max(
        cur.high - cur.low,
        |cur.high - prev.close|,
        |cur.low  - prev.close|,
    )

    First bar's TR (when no prev) is simply `cur.high - cur.low` — caller
    must handle that with `compute_atr` / `compute_atr_series` rather than
    calling this directly without `prev`.
    """
    return max(
        cur.high - cur.low,
        abs(cur.high - prev.close),
        abs(cur.low - prev.close),
    )


def compute_atr_series(bars: Sequence[Bar], period: int = 14) -> list[float]:
    """Compute the full ATR series using Wilder smoothing.

    Wilder ATR:
        TR_1            = bar_1.high - bar_1.low                  (no prev)
        TR_i (i > 1)    = max(H-L, |H-prev.C|, |L-prev.C|)
        ATR_period      = average of TR_1 .. TR_period             (initial)
        ATR_i (i > period) = ((ATR_{i-1} × (period - 1)) + TR_i) / period

    Args:
        bars: chronological sequence (oldest first). Must have len > period.
        period: smoothing period (typically 14).

    Returns:
        List of ATR values, indexed by bar position. Positions before the
        initial smoothing window are filled with the first ATR value (a
        common convention; callers should slice off the warmup window if
        precision matters).

    Raises:
        ValueError: if len(bars) <= period or period < 1.
    """
    if period < 1:
        raise ValueError(f"period must be >= 1, got {period}")
    if len(bars) <= period:
        raise ValueError(
            f"need len(bars) > period; got {len(bars)} bars, period {period}"
        )

    # TR for every bar (TR_1 = H-L only)
    tr: list[float] = [bars[0].high - bars[0].low]
    for i in range(1, len(bars)):
        tr.append(compute_true_range(bars[i - 1], bars[i]))

    # Initial ATR = simple average of TR_1..TR_period
    atr_init = sum(tr[:period]) / period
    out: list[float] = [atr_init] * period  # warmup window = initial value
    # From period onwards, use Wilder smoothing
    prev_atr = atr_init
    for i in range(period, len(bars)):
        atr_i = ((prev_atr * (period - 1)) + tr[i]) / period
        out.append(atr_i)
        prev_atr = atr_i
    return out


def compute_atr(bars: Sequence[Bar], period: int = 14) -> float:
    """Return the most recent ATR value. Convenience wrapper.

    Use `compute_atr_series` if you need the full curve (e.g. for ATR
    percentile bands or rolling ATR comparisons).
    """
    series = compute_atr_series(bars, period=period)
    return series[-1]
