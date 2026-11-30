"""Synthetic quote builder for paper accounts.

Generates one Quote per candle close using cost_model spread. Real-world
spread variation (news spikes, low-liquidity widening) is NOT modeled —
this is a "fair fill" simulation matching the paper-trader's existing
cost_model assumptions.
"""

from __future__ import annotations

from modules.candle_importer.models import Bar
from modules.paper_trader.cost_model import CostModel

from .models import Quote


def synth_quote_from_candle(bar: Bar, cost_model: CostModel) -> Quote:
    """Build a synthetic Quote at bar close.

    Args:
        bar: most recent closed candle (any timeframe).
        cost_model: instrument cost lookup. Unknown instruments use the
                    conservative _UNKNOWN_FALLBACK cost profile.

    Returns:
        Quote with bid = close - half_spread, ask = close + half_spread,
        timestamp = bar.close_time (open + tf duration), source = "synth".
    """
    costs = cost_model.get(bar.symbol)
    half_spread = costs.spread_price() / 2.0
    bid = bar.close - half_spread
    ask = bar.close + half_spread
    # Use bar's open_time + bar duration as the "close time" of this tick.
    # For minute-level granularity, open_time + minutes works; we rely on
    # candle_importer.models.Bar.open_time_utc as authoritative.
    from datetime import timedelta

    close_time = bar.open_time_utc + timedelta(minutes=bar.timeframe.minutes)
    return Quote(
        instrument=bar.symbol,
        bid=bid,
        ask=ask,
        spread=costs.spread_price(),
        spread_pips=costs.spread_pips,
        timestamp=close_time,
        source="synth",
    )
