"""rsi_divergence_detector — regular + hidden RSI divergence detection.

Regular bullish: price makes lower low, RSI makes higher low (momentum loss).
Regular bearish: price makes higher high, RSI makes lower high.
Hidden bullish:  price makes higher low, RSI makes lower low (continuation).
Hidden bearish:  price makes lower high, RSI makes higher high.

Public API:
  - compute_rsi(bars, period=14) -> list[float]
  - detect_divergence(bars, rsi_series, lookback=20, kind="regular") -> DivergenceResult | None
  - DivergenceResult dataclass (direction, kind, pivot_a_idx, pivot_b_idx)

Wilder smoothing for RSI. Pure functions.
"""

from __future__ import annotations

__version__ = "1.0.0"

from .core import DivergenceResult, compute_rsi, detect_divergence

__all__ = ["DivergenceResult", "compute_rsi", "detect_divergence"]
