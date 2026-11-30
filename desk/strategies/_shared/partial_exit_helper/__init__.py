"""partial_exit_helper — canonical "scale out at TP1 + BE on remainder" pattern.

V17 SOL Liquidity Sweep Reversion ship pattern (and any mean-reversion strat
that takes profit at fib 0.5 / TP1 and moves SL to BE on the remainder).

Public API:
  - should_take_partial(*, direction, entry_price, current_price, tp1_price,
                         already_taken) -> bool
  - PartialExitPlan dataclass: (close_fraction, modify_to_be_price, ...)
  - build_partial_exit_plan(...) -> PartialExitPlan

Pure functions. Strategy calls these to decide WHEN to fire the partial,
and then issues `close_position(ticket, ..., fraction=plan.close_fraction)`
plus `modify_position(ticket, stop_price=plan.modify_to_be_price)` itself.
"""

from __future__ import annotations

__version__ = "1.0.0"

from .core import (
    PartialExitPlan,
    build_partial_exit_plan,
    should_take_partial,
)

__all__ = ["PartialExitPlan", "build_partial_exit_plan", "should_take_partial"]
