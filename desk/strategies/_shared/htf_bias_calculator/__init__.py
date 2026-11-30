"""htf_bias_calculator — Higher-Timeframe trend bias with 3 selectable modes.

Used by V17 SOL Liquidity Sweep Reversion (allow_flat ship config). The
semantic model: V17 trades a LOCAL sweep reversal, but only when the
HIGHER-TF trend supports that reversal direction. Block when HTF moves
strongly AGAINST the proposed direction (the local sweep was just a
pullback in the bigger trend going the other way).

Modes:
  - "strict": block when proposed direction opposes a non-flat HTF.
              Flat HTF → ALLOW (matches V17 research strict semantics).
  - "allow_flat": looser threshold — only block when HTF moves STRONGLY
                  against the proposed direction (>1.5% by default).
                  V17 SHIP CONFIG.
  - "disabled": no filter.

Trend score is computed in one of two modes:
  - Raw mode (ema_period=None, default): direct close-to-close slope
        score = (close_now - close_lookback_ago) / close_lookback_ago
  - EMA-smoothed mode (ema_period=N): slope of EMA(N) series.
        V17 SOL uses ema_period=50, lookback=4 on H4 bars (the same
        parameters the V17 template carries inline).

Thresholds (defaults aligned with V17):
  - flat_threshold (compute_htf_bias): 0.5% — below = "flat" categorical
  - allow_flat_block_threshold (allow_trade): 1.5% — only blocks if
    |score| exceeds this AND direction opposes proposed

Public API:
  - compute_htf_bias(bars, lookback=20, flat_threshold=0.005,
                     ema_period=None) -> BiasResult
  - allow_trade(bias, proposed_direction, mode, ...) -> bool

Pure functions.

Changelog:
  1.0.0 (sub-7b): initial. Semantics INVERTED vs V17 research (docstring
        described "reversal strats oppose HTF" mental model, code locked
        in same — both strict + allow_flat allowed when proposed opposed
        the bias).
  1.1.0 (sub-7L): CORRECTNESS FIX. allow_trade now matches V17 research
        strategy.py:482-510 exactly. Block when proposed direction
        OPPOSES the HTF, allow when aligned or flat. V17 reconciliation
        depends on this fix; no other consumer existed.
  1.2.0 (sub-7k.2): EMA-smoothed slope mode via optional `ema_period`
        param on compute_htf_bias. V17 SOL research uses EMA(50) on H4
        close + 4-bar slope; 1.0.0/1.1.0 used raw close which would not
        reconcile. Default (ema_period=None) preserves raw-close
        behavior; existing callers unaffected.
"""

from __future__ import annotations

__version__ = "1.2.0"

from .core import (
    BiasMode,
    BiasResult,
    allow_trade,
    compute_htf_bias,
)

__all__ = ["BiasMode", "BiasResult", "allow_trade", "compute_htf_bias"]
