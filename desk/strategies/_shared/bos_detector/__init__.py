"""bos_detector — Break of Structure detection.

A "Break of Structure" (BOS) occurs when price closes beyond the most recent
swing extreme:
  - Bullish BOS: close above the most recent swing high
  - Bearish BOS: close below the most recent swing low

Optional anti-pattern filters (V17 SOL semantics, sub-7L audit fix V6):
  - min_displacement_atr_mult: bar range floor (V17 uses 1.0×ATR)
  - max_range_atr_mult: bar range cap (V17 uses 2.0×ATR)
  - min_body_pct_beyond: body must cover ≥ X × body of distance beyond
    the broken swing (V17 uses 0.5). Filters wick-only breaks.

When all three anti-pattern params are None (default), behavior is
identical to 1.0.0 (pure close-beyond-swing).

Public API:
  - detect_bos(bars, swings, direction="auto", *, atr=None,
               min_displacement_atr_mult=None, max_range_atr_mult=None,
               min_body_pct_beyond=None) -> BosResult | None
  - BosResult dataclass: (direction, break_price, swing_price,
    break_bar_index, swing_bar_index)

Pure function. Caller provides pre-computed swings (from swing_tracker) so
detector doesn't pay swing-recomputation cost on every bar.

Changelog:
  1.0.0 (sub-7b): initial, pure close-beyond-swing semantics.
  1.1.0 (sub-7L): added 3 optional anti-pattern filters per audit fix V6.
        V17 reconciliation requires these to match the research
        BalanceShiftDetector5M filters.
"""

from __future__ import annotations

__version__ = "1.1.0"

from .core import BosResult, detect_bos

__all__ = ["BosResult", "detect_bos"]
