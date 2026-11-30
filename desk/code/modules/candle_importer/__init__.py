"""candle-importer module — historical + live candle data.

Phase 3 scope:
  - Historical via archives (Dukascopy FX, Binance crypto klines)
  - Live + recent via MT5LiveBridge (1 connection per broker type)
  - Subscribe pattern for new-bar-close push notifications
"""

from .gateway import CandleGateway
from .models import Bar, HistoricalRange, Timeframe
from .sources import (
    BinanceKlinesArchiveSource,
    CandleSource,
    DukascopyArchiveSource,
    MT5ConnectionConfig,
    MT5ConnectionError,
    MT5LiveBridge,
    MT5SymbolNotFoundError,
)

__all__ = [
    "Bar",
    "BinanceKlinesArchiveSource",
    "CandleGateway",
    "CandleSource",
    "DukascopyArchiveSource",
    "HistoricalRange",
    "MT5ConnectionConfig",
    "MT5ConnectionError",
    "MT5LiveBridge",
    "MT5SymbolNotFoundError",
    "Timeframe",
]
