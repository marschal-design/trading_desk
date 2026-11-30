"""Anchored VWAP + standard-deviation bands."""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass

from modules.candle_importer.models import Bar


@dataclass(frozen=True)
class VwapBand:
    """VWAP + ±N stdev bands at a point in time."""

    mean: float
    upper_std: float
    lower_std: float


def compute_anchored_vwap(
    bars: Sequence[Bar], anchor_bar_index: int
) -> list[float]:
    """Compute the cumulative anchored VWAP series.

    VWAP[i] = sum(typical_price[j] * volume[j]) / sum(volume[j])
              for j from anchor_bar_index to i.

    typical_price = (high + low + close) / 3.

    Args:
        bars: chronological sequence.
        anchor_bar_index: index (in bars) where VWAP cumulation starts.
                          Bars before this index get 0.0.

    Returns:
        List of VWAP values aligned to `bars`. Positions before
        anchor_bar_index are 0.0; at/after, cumulative weighted average.

    Raises:
        ValueError: if anchor_bar_index < 0 or >= len(bars).
    """
    n = len(bars)
    if not 0 <= anchor_bar_index < n:
        raise ValueError(
            f"anchor_bar_index {anchor_bar_index} out of range [0, {n})"
        )
    out = [0.0] * n
    cum_pv = 0.0
    cum_v = 0.0
    for i in range(anchor_bar_index, n):
        b = bars[i]
        tp = (b.high + b.low + b.close) / 3.0
        cum_pv += tp * b.volume
        cum_v += b.volume
        out[i] = cum_pv / cum_v if cum_v > 0 else tp
    return out


def latest_anchored_vwap(bars: Sequence[Bar], anchor_bar_index: int) -> float:
    """Convenience: return the most recent VWAP value."""
    return compute_anchored_vwap(bars, anchor_bar_index)[-1]


def compute_vwap_bands(
    bars: Sequence[Bar],
    anchor_bar_index: int,
    std_multiplier: float = 1.0,
) -> list[VwapBand]:
    """VWAP plus volume-weighted standard deviation bands.

    Per-bar band:
      upper = vwap + std_multiplier * sigma
      lower = vwap - std_multiplier * sigma
    where sigma is the volume-weighted std of typical prices from
    anchor to this bar.

    Args:
        bars: chronological sequence
        anchor_bar_index: VWAP anchor
        std_multiplier: band width multiplier (default 1.0 = 1 sigma)

    Returns:
        List of VwapBand. Positions before anchor have (0, 0, 0).
    """
    if std_multiplier < 0:
        raise ValueError(f"std_multiplier must be >= 0, got {std_multiplier}")
    n = len(bars)
    if not 0 <= anchor_bar_index < n:
        raise ValueError(
            f"anchor_bar_index {anchor_bar_index} out of range [0, {n})"
        )
    out: list[VwapBand] = [VwapBand(0.0, 0.0, 0.0)] * n
    cum_pv = 0.0
    cum_v = 0.0
    cum_pv2 = 0.0  # sum(p * p * v) for variance
    for i in range(anchor_bar_index, n):
        b = bars[i]
        tp = (b.high + b.low + b.close) / 3.0
        cum_pv += tp * b.volume
        cum_pv2 += tp * tp * b.volume
        cum_v += b.volume
        if cum_v <= 0:
            out[i] = VwapBand(tp, tp, tp)
            continue
        mean = cum_pv / cum_v
        variance = max(0.0, (cum_pv2 / cum_v) - (mean * mean))
        sigma = math.sqrt(variance)
        out[i] = VwapBand(
            mean=mean,
            upper_std=mean + std_multiplier * sigma,
            lower_std=mean - std_multiplier * sigma,
        )
    return out
