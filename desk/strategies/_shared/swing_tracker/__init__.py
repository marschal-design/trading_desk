"""swing_tracker — track recent swing highs and swing lows on a rolling window.

A "swing high" at bar i is one whose high is the highest among
bars [i-n .. i+n]. Two strictness modes:
  - "both" (default): n bars on each side are strictly lower; ties on
    either side disqualify.
  - "either" (V17 SOL semantic): center is max of window AND strictly
    higher than at least one side; ties allowed on the other side.
"swing low" mirror.

Public API:
  - SwingTracker(window=5, strict_side="both"|"either"): incremental
    tracker; .update(bar) per bar.
  - find_swings(bars, window=5, strict_side="both"|"either") -> SwingSet:
    batch over a fixed sequence.
  - Swing dataclass: (bar_index, time, price, kind="high"|"low")
  - StrictSide = Literal["both", "either"]

Pure functions. No I/O. Used by bos_detector, liquidity_sweep_detector,
target_finder, htf_bias_calculator.

Changelog:
  1.0.0 (sub-7b): initial. Only "both" semantics (strict on both sides).
  1.1.0 (sub-7L): added strict_side="either" mode (V17 research semantics)
        per audit fix V4. Recognizes flat-top swings on SOL.
"""

from __future__ import annotations

__version__ = "1.1.0"

from .core import StrictSide, Swing, SwingSet, SwingTracker, find_swings

__all__ = [
    "StrictSide",
    "Swing",
    "SwingSet",
    "SwingTracker",
    "find_swings",
]
