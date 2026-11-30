"""adx_filter — ADX-based trend strength gate.

Average Directional Index measures trend strength independent of direction.
Higher ADX = stronger trend (regardless of up/down). Common gate: trade
trend-following only when ADX > 25; mean-reversion only when ADX < 20.

Public API:
  - compute_adx(bars, period=14) -> float (latest ADX value)
  - compute_adx_series(bars, period=14) -> list[float] (full series)
  - is_trending(adx_value, threshold=25.0) -> bool

Wilder smoothing throughout (standard ADX). Pure functions.
"""

from __future__ import annotations

__version__ = "1.0.0"

from .core import compute_adx, compute_adx_series, is_trending

__all__ = ["compute_adx", "compute_adx_series", "is_trending"]
