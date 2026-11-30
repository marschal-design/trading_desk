"""DukascopyArchiveSource — read pre-aggregated M1 CSVs from research/_data.

The download_archives.py script populates:
    research/_data/dukascopy/<PAIR>/M1/<YEAR>.csv

Format:
    timestamp_ms,open,high,low,close,volume,n_ticks

This source reads + filters + (when needed) resamples to higher timeframes.
"""

from __future__ import annotations

import csv
import logging
from datetime import UTC, datetime
from pathlib import Path

from ..models import Bar, HistoricalRange, Timeframe
from .base import CandleSource

_log = logging.getLogger(__name__)

# Default location relative to repo root (desk-platform/)
DEFAULT_ARCHIVE_ROOT = Path("research/_data/dukascopy")


class DukascopyArchiveSource(CandleSource):
    """Read M1 CSV archives + resample to higher timeframes when requested."""

    name = "dukascopy"

    def __init__(self, archive_root: Path = DEFAULT_ARCHIVE_ROOT) -> None:
        self.archive_root = Path(archive_root)

    def supports_symbol(self, canonical: str) -> bool:
        return (self.archive_root / canonical / "M1").exists()

    def pull_historical(self, range_: HistoricalRange) -> list[Bar]:
        """Pull bars covering [start, end). Resamples M1 → higher TF."""
        m1_bars = self._read_m1(symbol=range_.symbol, start=range_.start, end=range_.end)
        if range_.timeframe is Timeframe.M1:
            return m1_bars
        return self._resample(m1_bars, target=range_.timeframe)

    def _read_m1(self, *, symbol: str, start: datetime, end: datetime) -> list[Bar]:
        m1_dir = self.archive_root / symbol / "M1"
        if not m1_dir.exists():
            _log.warning("DukascopyArchiveSource: no M1 dir for %s", symbol)
            return []

        bars: list[Bar] = []
        # Load all relevant year files based on date range
        for year in range(start.year, end.year + 1):
            csv_path = m1_dir / f"{year}.csv"
            if not csv_path.exists():
                continue
            with csv_path.open(encoding="utf-8") as f:
                reader = csv.DictReader(f)
                for row in reader:
                    ts_ms = int(row["timestamp_ms"])
                    ts = datetime.fromtimestamp(ts_ms / 1000.0, tz=UTC)
                    if ts < start:
                        continue
                    if ts >= end:
                        break  # CSV is sorted; safe to short-circuit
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

    @staticmethod
    def _resample(m1_bars: list[Bar], *, target: Timeframe) -> list[Bar]:
        """Aggregate M1 bars into target timeframe.

        Bucket key = open_time_utc.timestamp() // (target.minutes * 60).
        Within bucket: open=first, high=max, low=min, close=last, vol=sum.
        """
        if not m1_bars:
            return []
        bucket_seconds = target.minutes * 60
        buckets: dict[int, list[Bar]] = {}
        for b in m1_bars:
            key = int(b.open_time_utc.timestamp()) // bucket_seconds
            buckets.setdefault(key, []).append(b)

        result: list[Bar] = []
        sample_symbol = m1_bars[0].symbol
        for key in sorted(buckets):
            group = buckets[key]
            ts = datetime.fromtimestamp(key * bucket_seconds, tz=UTC)
            result.append(
                Bar(
                    symbol=sample_symbol,
                    timeframe=target,
                    open_time_utc=ts,
                    open=group[0].open,
                    high=max(b.high for b in group),
                    low=min(b.low for b in group),
                    close=group[-1].close,
                    volume=sum(b.volume for b in group),
                    source=group[0].source,
                )
            )
        return result
