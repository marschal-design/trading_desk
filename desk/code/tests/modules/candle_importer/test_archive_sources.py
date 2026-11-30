"""Tests for DukascopyArchiveSource + BinanceKlinesArchiveSource.

Uses tiny in-memory CSV fixtures to avoid coupling tests to the
actual research/_data/ archive (which has GB-scale data).
"""

from __future__ import annotations

import csv
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from modules.candle_importer.models import HistoricalRange, Timeframe
from modules.candle_importer.sources.binance_klines_archive import (
    BinanceKlinesArchiveSource,
)
from modules.candle_importer.sources.dukascopy_archive import DukascopyArchiveSource


def _write_dukas_m1_csv(
    path: Path, *, start: datetime, n_bars: int, base_price: float = 0.6500
) -> None:
    """Write n_bars consecutive M1 bars to a Dukascopy-format CSV."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["timestamp_ms", "open", "high", "low", "close", "volume", "n_ticks"])
        for i in range(n_bars):
            ts_ms = int((start + timedelta(minutes=i)).timestamp() * 1000)
            o = base_price + i * 0.0001
            w.writerow(
                [
                    ts_ms,
                    f"{o:.5f}",
                    f"{o + 0.0002:.5f}",
                    f"{o - 0.0001:.5f}",
                    f"{o + 0.0001:.5f}",
                    "100.0",
                    "10",
                ]
            )


def _write_binance_m1_csv(
    path: Path, *, start: datetime, n_bars: int, base_price: float = 70000.0
) -> None:
    """Write n_bars Binance-format M1 klines."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(
            [
                "open_time_ms",
                "open",
                "high",
                "low",
                "close",
                "volume",
                "close_time_ms",
                "quote_asset_volume",
                "num_trades",
                "taker_buy_base",
                "taker_buy_quote",
            ]
        )
        for i in range(n_bars):
            t = start + timedelta(minutes=i)
            o = base_price + i
            w.writerow(
                [
                    int(t.timestamp() * 1000),
                    f"{o:.2f}",
                    f"{o + 5:.2f}",
                    f"{o - 2:.2f}",
                    f"{o + 1:.2f}",
                    "10.5",
                    int((t + timedelta(seconds=59, microseconds=999000)).timestamp() * 1000),
                    f"{(o + 1) * 10.5:.2f}",
                    "50",
                    "5.0",
                    f"{(o + 1) * 5:.2f}",
                ]
            )


# ---------- DukascopyArchiveSource ----------


class TestDukascopyArchive:
    def test_supports_symbol_when_dir_exists(self, tmp_path: Path) -> None:
        (tmp_path / "AUDUSD" / "M1").mkdir(parents=True)
        src = DukascopyArchiveSource(archive_root=tmp_path)
        assert src.supports_symbol("AUDUSD") is True
        assert src.supports_symbol("EURUSD") is False

    def test_pull_m1_full_year(self, tmp_path: Path) -> None:
        start = datetime(2026, 5, 9, 12, tzinfo=UTC)
        _write_dukas_m1_csv(tmp_path / "AUDUSD" / "M1" / "2026.csv", start=start, n_bars=60)
        src = DukascopyArchiveSource(archive_root=tmp_path)
        bars = src.pull_historical(
            HistoricalRange(
                symbol="AUDUSD",
                timeframe=Timeframe.M1,
                start=start,
                end=start + timedelta(hours=1),
            )
        )
        assert len(bars) == 60
        assert bars[0].open_time_utc == start
        assert bars[-1].open_time_utc == start + timedelta(minutes=59)
        assert bars[0].symbol == "AUDUSD"
        assert bars[0].source == "dukascopy"

    def test_pull_filters_by_range(self, tmp_path: Path) -> None:
        start = datetime(2026, 5, 9, 12, tzinfo=UTC)
        _write_dukas_m1_csv(tmp_path / "AUDUSD" / "M1" / "2026.csv", start=start, n_bars=120)
        src = DukascopyArchiveSource(archive_root=tmp_path)
        # Pull only middle 30 mins
        bars = src.pull_historical(
            HistoricalRange(
                symbol="AUDUSD",
                timeframe=Timeframe.M1,
                start=start + timedelta(minutes=30),
                end=start + timedelta(minutes=60),
            )
        )
        assert len(bars) == 30

    def test_resample_m1_to_h1(self, tmp_path: Path) -> None:
        # 60 M1 bars from 12:00 UTC → one H1 bar at 12:00
        start = datetime(2026, 5, 9, 12, tzinfo=UTC)
        _write_dukas_m1_csv(tmp_path / "AUDUSD" / "M1" / "2026.csv", start=start, n_bars=60)
        src = DukascopyArchiveSource(archive_root=tmp_path)
        bars = src.pull_historical(
            HistoricalRange(
                symbol="AUDUSD",
                timeframe=Timeframe.H1,
                start=start,
                end=start + timedelta(hours=1),
            )
        )
        assert len(bars) == 1
        h1 = bars[0]
        assert h1.timeframe is Timeframe.H1
        assert h1.open_time_utc == start
        # Open = first M1's open, Close = last M1's close
        assert h1.open == 0.6500
        # n_bars=60 starting at base 0.6500 with +0.0001 per bar → close[-1] = 0.6500 + 59*0.0001 + 0.0001
        assert h1.close == pytest.approx(0.6500 + 59 * 0.0001 + 0.0001)
        # Volume = sum
        assert h1.volume == 60 * 100.0

    def test_resample_m1_to_m5(self, tmp_path: Path) -> None:
        start = datetime(2026, 5, 9, 12, tzinfo=UTC)
        _write_dukas_m1_csv(tmp_path / "AUDUSD" / "M1" / "2026.csv", start=start, n_bars=60)
        src = DukascopyArchiveSource(archive_root=tmp_path)
        bars = src.pull_historical(
            HistoricalRange(
                symbol="AUDUSD",
                timeframe=Timeframe.M5,
                start=start,
                end=start + timedelta(hours=1),
            )
        )
        # 60 M1 → 12 M5
        assert len(bars) == 12

    def test_no_csv_returns_empty(self, tmp_path: Path) -> None:
        (tmp_path / "AUDUSD" / "M1").mkdir(parents=True)
        src = DukascopyArchiveSource(archive_root=tmp_path)
        bars = src.pull_historical(
            HistoricalRange(
                symbol="AUDUSD",
                timeframe=Timeframe.M1,
                start=datetime(2026, 5, 9, tzinfo=UTC),
                end=datetime(2026, 5, 10, tzinfo=UTC),
            )
        )
        assert bars == []


# ---------- BinanceKlinesArchiveSource ----------


class TestBinanceKlinesArchive:
    def test_pull_m1(self, tmp_path: Path) -> None:
        start = datetime(2026, 5, 9, 12, tzinfo=UTC)
        _write_binance_m1_csv(tmp_path / "BTCUSDT" / "M1" / "2026.csv", start=start, n_bars=10)
        src = BinanceKlinesArchiveSource(archive_root=tmp_path)
        bars = src.pull_historical(
            HistoricalRange(
                symbol="BTCUSDT",
                timeframe=Timeframe.M1,
                start=start,
                end=start + timedelta(minutes=10),
            )
        )
        assert len(bars) == 10
        assert bars[0].symbol == "BTCUSDT"
        assert bars[0].source == "binance_klines"

    def test_resample_m1_to_h1(self, tmp_path: Path) -> None:
        start = datetime(2026, 5, 9, 12, tzinfo=UTC)
        _write_binance_m1_csv(
            tmp_path / "BTCUSDT" / "M1" / "2026.csv",
            start=start,
            n_bars=120,
            base_price=70000.0,
        )
        src = BinanceKlinesArchiveSource(archive_root=tmp_path)
        bars = src.pull_historical(
            HistoricalRange(
                symbol="BTCUSDT",
                timeframe=Timeframe.H1,
                start=start,
                end=start + timedelta(hours=2),
            )
        )
        assert len(bars) == 2
        # First H1 high = max of bars 0-59 highs
        assert bars[0].high > bars[0].open
