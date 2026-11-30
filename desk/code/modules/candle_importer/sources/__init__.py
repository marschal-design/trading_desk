"""Candle data sources — pluggable adapters."""

from .base import CandleSource
from .binance_klines_archive import BinanceKlinesArchiveSource
from .dukascopy_archive import DukascopyArchiveSource
from .mt5_live import (
    MT5ConnectionConfig,
    MT5ConnectionError,
    MT5LiveBridge,
    MT5SymbolNotFoundError,
)

__all__ = [
    "BinanceKlinesArchiveSource",
    "CandleSource",
    "DukascopyArchiveSource",
    "MT5ConnectionConfig",
    "MT5ConnectionError",
    "MT5LiveBridge",
    "MT5SymbolNotFoundError",
]
