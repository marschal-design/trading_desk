"""anchored_vwap — Volume-Weighted Average Price anchored to a specific bar.

Standard VWAP is session-based (typically resets daily). Anchored VWAP
starts at a chosen bar (yearly high, quarterly open, swing low, etc.)
and provides a dynamic mean-reversion / support-resistance level.

Public API:
  - compute_anchored_vwap(bars, anchor_bar_index) -> list[float]
  - latest_anchored_vwap(bars, anchor_bar_index) -> float
  - VwapBand dataclass (mean, upper_std, lower_std)
  - compute_vwap_bands(bars, anchor_bar_index, std_multiplier=1.0) -> list[VwapBand]

Pure functions. Uses (high + low + close) / 3 as typical price.
"""

from __future__ import annotations

__version__ = "1.0.0"

from .core import (
    VwapBand,
    compute_anchored_vwap,
    compute_vwap_bands,
    latest_anchored_vwap,
)

__all__ = [
    "VwapBand",
    "compute_anchored_vwap",
    "compute_vwap_bands",
    "latest_anchored_vwap",
]
