"""liquidity_sweep_detector — wick-beyond-swing + close-back-inside detection.

A "liquidity sweep" is a bar whose wick extends beyond a recent swing extreme
but whose close returns INSIDE the swing — indicating stop-hunt / liquidity
grab without follow-through.

Two flavors:
  - Up sweep: wick high > swing_high + threshold AND close < swing_high
              (swept the highs but rejected — bearish bias)
  - Down sweep: wick low < swing_low - threshold AND close > swing_low
                (swept the lows but rejected — bullish bias)

Threshold is typically ATR-based: `min_wick_atr_frac * atr` (V17 default 0.3).

Public API:
  - detect_sweep(bar, swing, atr, min_wick_atr_frac=0.3, next_bar=None)
    -> SweepResult | None
  - SweepResult dataclass: (direction, swing_price, wick_extreme,
    threshold_used, close)

Close-back window:
  - Default (next_bar=None): close-back must be on the SAME bar as wick.
  - next_bar provided: close-back accepted on bar OR next_bar. V17 SOL
    uses this 2-bar window (SWEEP_CLOSE_BACK_WINDOW=2).

Pure function. Used by V17 SOL Liquidity Sweep Reversion and future sweep
reversal strategies.

Changelog:
  1.0.0 (sub-7b): initial, single-bar close-back only.
  1.1.0 (sub-7L): added optional next_bar parameter for 2-bar close-back
        window per audit fix V5. V17 reconciliation needs this.
"""

from __future__ import annotations

__version__ = "1.1.0"

from .core import SweepResult, detect_sweep

__all__ = ["SweepResult", "detect_sweep"]
