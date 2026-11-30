"""CandleSource ABC — common interface for all data sources.

Sources implement two methods:
  - pull_historical(range) → list[Bar]
  - subscribe_live(symbol, timeframe, callback) → live stream (Phase 4+)

For Phase 3 MVP we focus on pull_historical (archive sources). MT5 live
bridge comes in candle_importer/sources/mt5_bridge.py — built on top of
terminal-manager once we have a logged-in MT5 session via the discover_
symbols flow.
"""

from __future__ import annotations

from abc import ABC, abstractmethod

from ..models import Bar, HistoricalRange


class CandleSource(ABC):
    """One data source for candles (live + historical)."""

    name: str  # "dukascopy", "binance_klines", "mt5", etc.

    @abstractmethod
    def pull_historical(self, range_: HistoricalRange) -> list[Bar]:
        """Synchronous historical pull. Returns bars sorted by open_time_utc."""

    def supports_symbol(self, canonical: str) -> bool:  # noqa: ARG002
        """Optional capability check. Default: try and let pull return empty."""
        return True
