"""RSI computation + divergence detection."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from modules.candle_importer.models import Bar


@dataclass(frozen=True)
class DivergenceResult:
    """A detected RSI divergence between two pivot points."""

    direction: Literal["bullish", "bearish"]
    kind: Literal["regular", "hidden"]
    pivot_a_idx: int  # earlier pivot bar index
    pivot_b_idx: int  # later pivot bar index
    price_a: float
    price_b: float
    rsi_a: float
    rsi_b: float


def compute_rsi(bars: Sequence[Bar], period: int = 14) -> list[float]:
    """Wilder RSI series. Returns 0.0 for warmup positions (< period).

    RSI = 100 - 100 / (1 + RS), RS = avg_gain / avg_loss using Wilder
    smoothing on close-to-close differences.

    Raises:
        ValueError: if len(bars) <= period or period < 2.
    """
    if period < 2:
        raise ValueError(f"period must be >= 2, got {period}")
    n = len(bars)
    if n <= period:
        raise ValueError(f"need len(bars) > period; got {n}, period {period}")

    out = [0.0] * n
    gains = 0.0
    losses = 0.0
    for i in range(1, period + 1):
        diff = bars[i].close - bars[i - 1].close
        if diff > 0:
            gains += diff
        else:
            losses += -diff
    avg_gain = gains / period
    avg_loss = losses / period
    out[period] = _rsi_from(avg_gain, avg_loss)
    for i in range(period + 1, n):
        diff = bars[i].close - bars[i - 1].close
        gain = diff if diff > 0 else 0.0
        loss = -diff if diff < 0 else 0.0
        avg_gain = ((avg_gain * (period - 1)) + gain) / period
        avg_loss = ((avg_loss * (period - 1)) + loss) / period
        out[i] = _rsi_from(avg_gain, avg_loss)
    return out


def _rsi_from(avg_gain: float, avg_loss: float) -> float:
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100.0 - 100.0 / (1.0 + rs)


def detect_divergence(
    bars: Sequence[Bar],
    rsi_series: Sequence[float],
    lookback: int = 20,
    kind: Literal["regular", "hidden", "any"] = "regular",
) -> DivergenceResult | None:
    """Detect a divergence between the LAST swing pivot and the previous one.

    Naive pivot detection: a local low/high is a bar whose low/high is the
    extreme of its ±2 neighbors. Caller passes pre-computed RSI to align
    with bars.

    Algorithm:
      1. Find the latest two pivot lows (for bullish) or highs (for bearish)
         within the lookback window
      2. Compare price + RSI between them per divergence definition

    Args:
        bars: chronological
        rsi_series: same length as bars
        lookback: how many trailing bars to scan for pivots
        kind: "regular", "hidden", or "any" (returns first match)

    Returns:
        DivergenceResult or None.

    Raises:
        ValueError: if len(bars) != len(rsi_series) or lookback < 6.
    """
    if len(bars) != len(rsi_series):
        raise ValueError("bars and rsi_series must have equal length")
    if lookback < 6:
        raise ValueError(f"lookback must be >= 6, got {lookback}")
    n = len(bars)
    if n < lookback:
        return None

    # Find pivot lows + highs (±2 neighbors strict)
    start = max(2, n - lookback)
    pivot_lows: list[int] = []
    pivot_highs: list[int] = []
    for i in range(start, n - 2):
        if (
            bars[i].low < bars[i - 1].low
            and bars[i].low < bars[i - 2].low
            and bars[i].low < bars[i + 1].low
            and bars[i].low < bars[i + 2].low
        ):
            pivot_lows.append(i)
        if (
            bars[i].high > bars[i - 1].high
            and bars[i].high > bars[i - 2].high
            and bars[i].high > bars[i + 1].high
            and bars[i].high > bars[i + 2].high
        ):
            pivot_highs.append(i)

    # Bullish divergence (regular or hidden) compares last 2 pivot lows
    if kind in ("regular", "hidden", "any") and len(pivot_lows) >= 2:
        a, b = pivot_lows[-2], pivot_lows[-1]
        pa, pb = bars[a].low, bars[b].low
        ra, rb = rsi_series[a], rsi_series[b]
        if (kind in ("regular", "any")) and pb < pa and rb > ra:
            return DivergenceResult(
                direction="bullish", kind="regular",
                pivot_a_idx=a, pivot_b_idx=b,
                price_a=pa, price_b=pb, rsi_a=ra, rsi_b=rb,
            )
        if (kind in ("hidden", "any")) and pb > pa and rb < ra:
            return DivergenceResult(
                direction="bullish", kind="hidden",
                pivot_a_idx=a, pivot_b_idx=b,
                price_a=pa, price_b=pb, rsi_a=ra, rsi_b=rb,
            )

    # Bearish — compare last 2 pivot highs
    if kind in ("regular", "hidden", "any") and len(pivot_highs) >= 2:
        a, b = pivot_highs[-2], pivot_highs[-1]
        pa, pb = bars[a].high, bars[b].high
        ra, rb = rsi_series[a], rsi_series[b]
        if (kind in ("regular", "any")) and pb > pa and rb < ra:
            return DivergenceResult(
                direction="bearish", kind="regular",
                pivot_a_idx=a, pivot_b_idx=b,
                price_a=pa, price_b=pb, rsi_a=ra, rsi_b=rb,
            )
        if (kind in ("hidden", "any")) and pb < pa and rb > ra:
            return DivergenceResult(
                direction="bearish", kind="hidden",
                pivot_a_idx=a, pivot_b_idx=b,
                price_a=pa, price_b=pb, rsi_a=ra, rsi_b=rb,
            )

    return None
