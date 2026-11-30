"""TPO + volume profile computation."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field

from modules.candle_importer.models import Bar


@dataclass(frozen=True)
class VolumeProfileResult:
    """Computed profile levels for a bar range."""

    poc: float  # Point of Control — highest-volume price
    vah: float  # Value Area High — upper boundary of 70% volume zone
    val: float  # Value Area Low — lower boundary
    bins: dict[float, float] = field(default_factory=dict)
    # bins[price_bucket_low] = accumulated volume in that bucket


def compute_volume_profile(
    bars: Sequence[Bar],
    bin_size: float,
    value_area_pct: float = 0.7,
) -> VolumeProfileResult:
    """Compute POC + Value Area from a bar range.

    Each bar's volume is distributed uniformly across its (low, high) range
    over discrete price bins of width `bin_size`. POC = bin with most volume.
    Value Area = smallest set of bins around POC containing `value_area_pct`
    of total volume (typically 70% per Steidlmayer TPO).

    Args:
        bars: chronological sequence (any timeframe). Must have len >= 1.
        bin_size: price bin width (e.g. 0.0001 for FX, 0.5 for indices)
        value_area_pct: fraction of total volume defining the value area

    Returns:
        VolumeProfileResult with poc + vah + val + bins dict.

    Raises:
        ValueError: empty bars, non-positive bin_size, value_area_pct out of (0,1].
    """
    if not bars:
        raise ValueError("compute_volume_profile requires at least one bar")
    if bin_size <= 0:
        raise ValueError(f"bin_size must be > 0, got {bin_size}")
    if not 0.0 < value_area_pct <= 1.0:
        raise ValueError(f"value_area_pct must be in (0, 1], got {value_area_pct}")

    # Build bins
    bins: dict[float, float] = {}
    for b in bars:
        if b.volume <= 0:
            continue
        bar_range = b.high - b.low
        if bar_range == 0:
            bin_key = _floor_to_bin(b.close, bin_size)
            bins[bin_key] = bins.get(bin_key, 0.0) + b.volume
            continue
        # Distribute uniformly across bins covering [low, high]
        start = _floor_to_bin(b.low, bin_size)
        end = _floor_to_bin(b.high, bin_size)
        n_bins = int(round((end - start) / bin_size)) + 1
        per_bin = b.volume / n_bins
        for k in range(n_bins):
            bin_key = round(start + k * bin_size, 10)
            bins[bin_key] = bins.get(bin_key, 0.0) + per_bin

    if not bins:
        # All zero-volume bars — use last close as degenerate POC
        last = bars[-1].close
        return VolumeProfileResult(poc=last, vah=last, val=last, bins={})

    # POC = bin with max volume
    poc_bin = max(bins.items(), key=lambda kv: kv[1])[0]
    total_vol = sum(bins.values())
    target = total_vol * value_area_pct

    # Expand from POC outward until target volume reached
    sorted_bins = sorted(bins.keys())
    poc_idx = sorted_bins.index(poc_bin)
    low_idx = high_idx = poc_idx
    accumulated = bins[poc_bin]
    while accumulated < target:
        # Try extending one bin up and one down, take the higher-volume side
        next_low = sorted_bins[low_idx - 1] if low_idx > 0 else None
        next_high = sorted_bins[high_idx + 1] if high_idx < len(sorted_bins) - 1 else None
        v_low = bins[next_low] if next_low is not None else -1.0
        v_high = bins[next_high] if next_high is not None else -1.0
        if v_low == -1.0 and v_high == -1.0:
            break  # exhausted
        if v_high >= v_low:
            high_idx += 1
            accumulated += v_high
        else:
            low_idx -= 1
            accumulated += v_low
    val = sorted_bins[low_idx]
    vah = sorted_bins[high_idx] + bin_size  # exclusive upper bound
    return VolumeProfileResult(poc=poc_bin, vah=vah, val=val, bins=bins)


def compute_initial_balance(bars_first_hour: Sequence[Bar]) -> tuple[float, float]:
    """NY pit's "Initial Balance" = first hour's high + low.

    Args:
        bars_first_hour: bars covering the first hour after session open.

    Returns:
        (ib_low, ib_high)

    Raises:
        ValueError: empty input.
    """
    if not bars_first_hour:
        raise ValueError("compute_initial_balance requires at least one bar")
    ib_high = max(b.high for b in bars_first_hour)
    ib_low = min(b.low for b in bars_first_hour)
    return (ib_low, ib_high)


def _floor_to_bin(price: float, bin_size: float) -> float:
    """Round price DOWN to the nearest bin boundary.

    Uses a small epsilon to avoid float-precision issues where e.g.
    `1.000 // 0.001` evaluates to 999.0 instead of 1000.0 due to binary
    representation of 0.001.
    """
    n_bins = int((price + 1e-9) / bin_size)
    return round(n_bins * bin_size, 10)
