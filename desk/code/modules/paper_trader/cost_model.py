"""Per-instrument cost model for paper-trader.

Loads from `desk/paper/default_costs.json` (IC Markets Raw Spread baseline).
Per-broker override files deferred — see SUGGESTIONS.md.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class InstrumentCosts:
    """Cost parameters for one instrument."""

    instrument: str
    spread_pips: float
    slippage_pips: float
    commission_per_lot_usd: float
    pip_size: float  # e.g. 0.0001 for AUDUSD, 0.01 for XAUUSD, 1.0 for BTCUSD
    pip_value_per_lot_usd: float  # USD value of 1 pip on a 1-lot position
    swap_long_per_lot_per_day_usd: float
    swap_short_per_lot_per_day_usd: float
    wednesday_triple_swap: bool = False

    def spread_price(self) -> float:
        """Spread expressed in price units (pip_size * spread_pips)."""
        return self.spread_pips * self.pip_size

    def slippage_price(self) -> float:
        return self.slippage_pips * self.pip_size

    def commission_round_trip_usd(self, lots: float) -> float:
        """Entry + exit commission combined. Strategies typically check
        if their edge survives this against their position size.
        """
        return 2 * self.commission_per_lot_usd * lots

    def pnl_in_usd(self, *, direction: str, entry: float, exit_price: float, lots: float) -> float:
        """Convert price movement to USD P&L.

        Generic formula: pips_moved * pip_value_per_lot_usd * lots.
        For FX where quote currency is USD this matches the standard
        "(exit-entry)/pip_size * pip_value * lots" formula.
        """
        price_diff = exit_price - entry if direction == "long" else entry - exit_price
        pips_moved = price_diff / self.pip_size
        return pips_moved * self.pip_value_per_lot_usd * lots


class CostModel:
    """Looks up InstrumentCosts by instrument symbol. Unknown symbols
    fall back to a conservative "unknown" profile (high spread + commission).
    """

    _UNKNOWN_FALLBACK = InstrumentCosts(
        instrument="<unknown>",
        spread_pips=10.0,
        slippage_pips=2.0,
        commission_per_lot_usd=10.0,
        pip_size=0.0001,
        pip_value_per_lot_usd=10.0,
        swap_long_per_lot_per_day_usd=-5.0,
        swap_short_per_lot_per_day_usd=-5.0,
        wednesday_triple_swap=False,
    )

    def __init__(self, by_instrument: dict[str, InstrumentCosts]) -> None:
        self._costs = dict(by_instrument)

    def get(self, instrument: str) -> InstrumentCosts:
        return self._costs.get(instrument, self._UNKNOWN_FALLBACK)

    def has(self, instrument: str) -> bool:
        return instrument in self._costs

    def swap_for_held_overnight(
        self,
        *,
        instrument: str,
        direction: str,
        lots: float,
        open_time_utc: datetime,
        close_time_utc: datetime,
    ) -> float:
        """Aggregate swap charge for holding a position across one or more
        rollovers (00:00 broker time, simplified to UTC here).

        Triple swap on Wednesday for FX (3-day forward to Monday).
        """
        costs = self.get(instrument)
        per_day = (
            costs.swap_long_per_lot_per_day_usd
            if direction == "long"
            else costs.swap_short_per_lot_per_day_usd
        )
        total = 0.0
        # Walk midnights between open and close
        current = open_time_utc
        while True:
            next_midnight = (
                current.replace(hour=0, minute=0, second=0, microsecond=0).replace(day=current.day)
                + _one_day()
            )
            if next_midnight > close_time_utc:
                break
            current = next_midnight
            multiplier = 1.0
            # Wednesday triple swap: charged for the rollover that closes Wed (i.e., Wed UTC midnight)
            # weekday() — Mon=0, Tue=1, Wed=2 (so the midnight rolling INTO Wednesday)
            if costs.wednesday_triple_swap and current.weekday() == 2:
                multiplier = 3.0
            total += per_day * lots * multiplier
        return total


def _one_day():
    from datetime import timedelta

    return timedelta(days=1)


def load_default_costs(path: Path | str) -> CostModel:
    """Load `default_costs.json` from disk."""
    raw: dict[str, Any] = json.loads(Path(path).read_text(encoding="utf-8"))
    raw.pop("_meta", None)
    out: dict[str, InstrumentCosts] = {}
    for sym, vals in raw.items():
        out[sym] = InstrumentCosts(instrument=sym, **vals)
    return CostModel(out)
