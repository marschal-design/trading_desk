"""CandleGateway — facade that routes pull requests to the right source.

Source selection rule (Phase 3 MVP):
  - Crypto symbols (BTCUSDT, ETHUSDT, SOLUSDT, etc.) → BinanceKlinesArchiveSource
  - Forex / metals / indices → DukascopyArchiveSource
  - Live MT5 (Phase 4+) — separate path

Cache: Phase 3 MVP doesn't cache aggressively; CSVs are local files
already, reads are sub-second. If we later add network sources (Yahoo,
broker APIs), we add an LRU cache here.
"""

from __future__ import annotations

import logging

from .models import Bar, HistoricalRange
from .sources import (
    BinanceKlinesArchiveSource,
    CandleSource,
    DukascopyArchiveSource,
)

_log = logging.getLogger(__name__)

# FTMO Crypto CFD canonical names use no suffix (BTCUSD), but Binance
# kline archives use the spot pair name (BTCUSDT). Common crypto symbol
# prefix → Binance pair name.
_CRYPTO_BINANCE_MAP: dict[str, str] = {
    "BTCUSD": "BTCUSDT",
    "ETHUSD": "ETHUSDT",
    "SOLUSD": "SOLUSDT",
    "XRPUSD": "XRPUSDT",
    "LTCUSD": "LTCUSDT",
    "ADAUSD": "ADAUSDT",
}


class CandleGateway:
    """Routes pull_historical calls to the right archive source."""

    def __init__(
        self,
        *,
        dukascopy: DukascopyArchiveSource | None = None,
        binance: BinanceKlinesArchiveSource | None = None,
    ) -> None:
        self.dukascopy = dukascopy or DukascopyArchiveSource()
        self.binance = binance or BinanceKlinesArchiveSource()

    def pull_historical(self, range_: HistoricalRange) -> list[Bar]:
        source = self._pick_source(range_.symbol)
        if source is None:
            _log.warning("No source for %s — returning empty", range_.symbol)
            return []
        # If we routed to Binance, translate canonical → kline pair name
        if source is self.binance and range_.symbol in _CRYPTO_BINANCE_MAP:
            translated = HistoricalRange(
                symbol=_CRYPTO_BINANCE_MAP[range_.symbol],
                timeframe=range_.timeframe,
                start=range_.start,
                end=range_.end,
            )
            bars = source.pull_historical(translated)
            # Restamp source-pair back to canonical so downstream is consistent
            return [
                Bar(
                    symbol=range_.symbol,
                    timeframe=b.timeframe,
                    open_time_utc=b.open_time_utc,
                    open=b.open,
                    high=b.high,
                    low=b.low,
                    close=b.close,
                    volume=b.volume,
                    source=b.source,
                )
                for b in bars
            ]
        return source.pull_historical(range_)

    def _pick_source(self, canonical: str) -> CandleSource | None:
        # Crypto routing
        if canonical in _CRYPTO_BINANCE_MAP and self.binance.supports_symbol(
            _CRYPTO_BINANCE_MAP[canonical]
        ):
            return self.binance
        if self.binance.supports_symbol(canonical):
            return self.binance
        # FX / metals / indices
        if self.dukascopy.supports_symbol(canonical):
            return self.dukascopy
        return None
