"""Pure fill-price helpers used by PaperTraderWinglet.

Extracted from the deprecated PaperAccountHandle in Phase 6d.7 cleanup.
These are stateless math functions — no side effects, no I/O.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from modules.candle_importer.models import Bar
from modules.strategy_harness.account_handle import Direction

from .cost_model import InstrumentCosts


def fill_price_for_open(*, direction: Direction | str, mid: float, costs: InstrumentCosts) -> float:
    """Open fill: long pays ask = mid + half-spread + slippage;
    short hits bid = mid - half-spread - slippage.
    """
    dir_str = direction.value if hasattr(direction, "value") else direction
    half_spread = costs.spread_price() / 2
    slip = costs.slippage_price()
    if dir_str == "long":
        return mid + half_spread + slip
    return mid - half_spread - slip


def fill_price_for_close(*, direction: str, mid: float, costs: InstrumentCosts) -> float:
    """Close fill: long sells bid = mid - half-spread - slippage;
    short buys ask.
    """
    half_spread = costs.spread_price() / 2
    slip = costs.slippage_price()
    if direction == "long":
        return mid - half_spread - slip
    return mid + half_spread + slip


def bar_close_time(bar: Bar) -> datetime:
    """Bar close time = open_time + timeframe minutes."""
    return bar.open_time_utc + timedelta(minutes=bar.timeframe.minutes)
