"""atr_helper — Average True Range and derived bands.

Public API:
  - compute_atr(bars, period=14)              — Wilder ATR of last bar
  - compute_atr_series(bars, period=14)       — full ATR series
  - compute_true_range(prev, cur)             — one bar's TR

Uses Wilder smoothing (RMA / SMMA): standard ATR convention.
Pure functions. Sufficient bars required (period + 1 minimum for first ATR).
"""

from __future__ import annotations

__version__ = "1.0.0"

from .core import compute_atr, compute_atr_series, compute_true_range

__all__ = [
    "compute_atr",
    "compute_atr_series",
    "compute_true_range",
]
