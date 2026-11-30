"""volume_profile — TPO + volume profile levels (POC, VAH, VAL, IB).

Time-Price Opportunity (TPO) profile maps how much time price spent at
each price level over a session/range. Volume profile uses volume instead
of time. Both yield key levels:

  - POC (Point of Control): highest-volume / most-time price level
  - VAH/VAL (Value Area High/Low): boundary of the 70% volume zone
  - IB (Initial Balance): first hour's high + low (NY pit convention)

Public API:
  - compute_volume_profile(bars, bin_size) -> VolumeProfileResult
  - compute_initial_balance(bars_first_hour) -> tuple[float, float]
  - VolumeProfileResult dataclass (poc, vah, val, bins)

Pure functions. Bin_size determines granularity. Bars provide
(high, low, volume) — distribution within bar is approximated as uniform
across high-low range, which is the simplest acceptable model for
intraday TPO without tick data.
"""

from __future__ import annotations

__version__ = "1.0.0"

from .core import (
    VolumeProfileResult,
    compute_initial_balance,
    compute_volume_profile,
)

__all__ = [
    "VolumeProfileResult",
    "compute_initial_balance",
    "compute_volume_profile",
]
