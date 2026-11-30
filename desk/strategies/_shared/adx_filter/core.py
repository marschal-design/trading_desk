"""ADX with Wilder smoothing."""

from __future__ import annotations

from collections.abc import Sequence

from modules.candle_importer.models import Bar


def compute_adx_series(bars: Sequence[Bar], period: int = 14) -> list[float]:
    """Compute the full ADX series using Wilder smoothing.

    Standard Wilder ADX:
      1. Compute +DM, -DM, TR per bar
      2. Smooth each via Wilder RMA over `period`
      3. +DI = 100 * smoothed_+DM / smoothed_TR
         -DI = 100 * smoothed_-DM / smoothed_TR
      4. DX = 100 * |+DI - -DI| / (+DI + -DI)
      5. ADX = Wilder RMA of DX over `period`

    Args:
        bars: chronological sequence. Needs len > 2*period.
        period: smoothing period (typical 14).

    Returns:
        List of ADX values, indexed by bar position. Warmup positions
        (< 2*period) filled with 0.

    Raises:
        ValueError: if len(bars) <= 2*period or period < 1.
    """
    if period < 1:
        raise ValueError(f"period must be >= 1, got {period}")
    n = len(bars)
    if n <= 2 * period:
        raise ValueError(
            f"need len(bars) > 2*period; got {n} bars, period {period}"
        )

    plus_dm = [0.0] * n
    minus_dm = [0.0] * n
    tr = [0.0] * n
    tr[0] = bars[0].high - bars[0].low
    for i in range(1, n):
        up_move = bars[i].high - bars[i - 1].high
        down_move = bars[i - 1].low - bars[i].low
        plus_dm[i] = up_move if (up_move > down_move and up_move > 0) else 0.0
        minus_dm[i] = down_move if (down_move > up_move and down_move > 0) else 0.0
        tr[i] = max(
            bars[i].high - bars[i].low,
            abs(bars[i].high - bars[i - 1].close),
            abs(bars[i].low - bars[i - 1].close),
        )

    # Wilder smoothing of TR, +DM, -DM
    s_tr = _wilder_smooth(tr, period)
    s_plus = _wilder_smooth(plus_dm, period)
    s_minus = _wilder_smooth(minus_dm, period)

    # DI series
    plus_di = [0.0] * n
    minus_di = [0.0] * n
    dx = [0.0] * n
    for i in range(period, n):
        if s_tr[i] == 0:
            continue
        plus_di[i] = 100.0 * s_plus[i] / s_tr[i]
        minus_di[i] = 100.0 * s_minus[i] / s_tr[i]
        denom = plus_di[i] + minus_di[i]
        if denom == 0:
            continue
        dx[i] = 100.0 * abs(plus_di[i] - minus_di[i]) / denom

    # ADX = Wilder smoothed DX
    adx = _wilder_smooth(dx, period)
    return adx


def compute_adx(bars: Sequence[Bar], period: int = 14) -> float:
    """Return the most recent ADX value."""
    return compute_adx_series(bars, period=period)[-1]


def is_trending(adx_value: float, threshold: float = 25.0) -> bool:
    """True if ADX exceeds the trend-strength threshold.

    Common conventions:
      - ADX > 25: trending (trend-following systems open here)
      - ADX > 40: strong trend
      - ADX < 20: weak / range-bound (mean reversion zone)
    """
    if threshold < 0:
        raise ValueError(f"threshold must be >= 0, got {threshold}")
    return adx_value > threshold


def _wilder_smooth(values: list[float], period: int) -> list[float]:
    """Wilder's smoothing (RMA) — used throughout ADX."""
    n = len(values)
    out = [0.0] * n
    if n < period:
        return out
    # Initial = simple average of first `period` values
    initial = sum(values[:period]) / period
    out[period - 1] = initial
    for i in range(period, n):
        out[i] = ((out[i - 1] * (period - 1)) + values[i]) / period
    return out
