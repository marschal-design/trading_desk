"""BinanceKlinesArchiveSource — read Binance kline monthly archives.

download_archives.py populates:
    research/_data/binance_klines/<PAIR>/M1/<YEAR>.csv  (concatenated)
    research/_data/binance_klines/<PAIR>/<PAIR>-1m-<year>-<month>.zip  (raw)

Format (per Binance kline columns):
    open_time_ms,open,high,low,close,volume,close_time_ms,
    quote_asset_volume,num_trades,taker_buy_base,taker_buy_quote
"""

from __future__ import annotations

import csv
import logging
from datetime import UTC, datetime
from pathlib import Path

from ..models import Bar, HistoricalRange, Timeframe
from .base import CandleSource
from .dukascopy_archive import DukascopyArchiveSource

_log = logging.getLogger(__name__)

DEFAULT_ARCHIVE_ROOT = Path("research/_data/binance_klines")


class BinanceKlinesArchiveSource(CandleSource):
    """Read Binance M1 CSVs + resample. Uses same resample logic as Dukascopy."""

    name = "binance_klines"

    def __init__(self, archive_root: Path = DEFAULT_ARCHIVE_ROOT) -> None:
        self.archive_root = Path(archive_root)

    def supports_symbol(self, canonical: str) -> bool:
        return (self.archive_root / canonical / "M1").exists()

    def pull_historical(self, range_: HistoricalRange) -> list[Bar]:
        m1_bars = self._read_m1(symbol=range_.symbol, start=range_.start, end=range_.end)
        if range_.timeframe is Timeframe.M1:
            return m1_bars
        return DukascopyArchiveSource._resample(m1_bars, target=range_.timeframe)

    def _read_m1(self, *, symbol: str, start: datetime, end: datetime) -> list[Bar]:
        m1_dir = self.archive_root / symbol / "M1"
        if not m1_dir.exists():
            _log.warning("BinanceKlinesArchiveSource: no M1 dir for %s", symbol)
            return []

        bars: list[Bar] = []
        for year in range(start.year, end.year + 1):
            csv_path = m1_dir / f"{year}.csv"
            if not csv_path.exists():
                continue
            with csv_path.open(encoding="utf-8") as f:
                reader = csv.DictReader(f)
                for row in reader:
                    ts_ms = int(row["open_time_ms"])
                    ts = datetime.fromtimestamp(ts_ms / 1000.0, tz=UTC)
                    if ts < start:
                        continue
                    if ts >= end:
                        break
                    bars.append(
                        Bar(
                            symbol=symbol,
                            timeframe=Timeframe.M1,
                            open_time_utc=ts,
                            open=float(row["open"]),
                            high=float(row["high"]),
                            low=float(row["low"]),
                            close=float(row["close"]),
                            volume=float(row["volume"]),
                            source=self.name,
                        )
                    )
        return bars
