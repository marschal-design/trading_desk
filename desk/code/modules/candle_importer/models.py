"""Candle data models — common type for all sources.

Bar = OHLCV at a specific timeframe. Sources (MT5, Dukascopy archive,
Binance archive) emit Bar objects regardless of underlying format.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum


class Timeframe(StrEnum):
    """Standard timeframes. Maps to MT5 + research tooling conventions."""

    M1 = "M1"
    M5 = "M5"
    M15 = "M15"
    M30 = "M30"
    H1 = "H1"
    H4 = "H4"
    D1 = "D1"

    @property
    def minutes(self) -> int:
        return {
            Timeframe.M1: 1,
            Timeframe.M5: 5,
            Timeframe.M15: 15,
            Timeframe.M30: 30,
            Timeframe.H1: 60,
            Timeframe.H4: 240,
            Timeframe.D1: 1440,
        }[self]


@dataclass(frozen=True)
class Bar:
    """One OHLCV bar. Time is the BAR OPEN time, UTC.

    For aggregated bars (e.g. M1 from Dukascopy ticks), `volume` is the
    sum of tick volumes. For broker bars (MT5), `volume` is the broker's
    reported tick volume.
    """

    symbol: str  # canonical (FTMO cleanSymbol)
    timeframe: Timeframe
    open_time_utc: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float
    source: str  # "mt5", "dukascopy", "binance_klines", etc.


@dataclass(frozen=True)
class HistoricalRange:
    """Inputs for a historical candle pull request."""

    symbol: str
    timeframe: Timeframe
    start: datetime
    end: datetime
