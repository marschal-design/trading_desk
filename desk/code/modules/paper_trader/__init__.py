"""paper-trader — perfect-twin fill simulation against live candles.

Per doctrine §17:
  - Same compliance gates as live (no relaxed paper rules)
  - Continuous mode for approved strategies
  - Fill mechanics: NEXT-BAR-OPEN at bar.open ± half_spread ± slippage
    (Phase 6d.4 closed MUSTDO #2). Worst-case gap-through fills exits
    at bar.open per doctrine §17.7.
  - Costs: per-lot commission + per-day swap (triple Wednesday for FX)
  - Journals: Trade/Leg rows with account_type='paper'

PaperTraderWinglet (Phase 6d.4+) is the canonical implementation — runs
as its own subprocess winglet on the bus, multiplexing fills across all
paper-account strategy instances. Closes MUSTDO #1b.

The pre-6d in-process PaperAccountHandle was removed in Phase 6d.7.
"""

from ._fill_helpers import (
    bar_close_time,
    fill_price_for_close,
    fill_price_for_open,
)
from .cost_model import (
    CostModel,
    InstrumentCosts,
    load_default_costs,
)
from .winglet import PaperTraderWinglet

__all__ = [
    "CostModel",
    "InstrumentCosts",
    "PaperTraderWinglet",
    "bar_close_time",
    "fill_price_for_close",
    "fill_price_for_open",
    "load_default_costs",
]
