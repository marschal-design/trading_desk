"""Tests for CandleGateway routing."""

from __future__ import annotations

import csv
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from modules.candle_importer.gateway import CandleGateway
from modules.candle_importer.models import HistoricalRange, Timeframe
from modules.candle_importer.sources.binance_klines_archive import (
    BinanceKlinesArchiveSource,
)
from modules.candle_importer.sources.dukascopy_archive import DukascopyArchiveSource


def _write_dukas_csv(path: Path, start: datetime, n: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["timestamp_ms", "open", "high", "low", "close", "volume", "n_ticks"])
        for i in range(n):
            ts_ms = int((start + timedelta(minutes=i)).timestamp() * 1000)
            w.writerow([ts_ms, "0.65", "0.66", "0.64", "0.655", "100", "10"])


def _write_binance_csv(path: Path, start: datetime, n: int) -> None:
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
        for i in range(n):
            t = start + timedelta(minutes=i)
            w.writerow(
                [
                    int(t.timestamp() * 1000),
                    "70000",
                    "70010",
                    "69990",
                    "70005",
                    "1.0",
                    int((t + timedelta(seconds=59)).timestamp() * 1000),
                    "70000",
                    "10",
                    "0.5",
                    "35000",
                ]
            )


@pytest.fixture
def gateway(tmp_path: Path):
    """Build a gateway pointed at temp archives with FX + crypto data."""
    dukas_root = tmp_path / "dukascopy"
    binance_root = tmp_path / "binance_klines"

    start = datetime(2026, 5, 9, 12, tzinfo=UTC)
    _write_dukas_csv(dukas_root / "AUDUSD" / "M1" / "2026.csv", start, 10)
    _write_binance_csv(binance_root / "BTCUSDT" / "M1" / "2026.csv", start, 10)

    gw = CandleGateway(
        dukascopy=DukascopyArchiveSource(archive_root=dukas_root),
        binance=BinanceKlinesArchiveSource(archive_root=binance_root),
    )
    return gw, start


class TestRouting:
    def test_audusd_routes_to_dukascopy(self, gateway) -> None:
        gw, start = gateway
        bars = gw.pull_historical(
            HistoricalRange(
                symbol="AUDUSD",
                timeframe=Timeframe.M1,
                start=start,
                end=start + timedelta(minutes=10),
            )
        )
        assert len(bars) == 10
        assert bars[0].source == "dukascopy"

    def test_btcusd_canonical_routes_to_binance_with_translation(self, gateway) -> None:
        """User asks for canonical 'BTCUSD'; gateway translates to BTCUSDT
        for Binance archive lookup, then restamps result back to BTCUSD."""
        gw, start = gateway
        bars = gw.pull_historical(
            HistoricalRange(
                symbol="BTCUSD",
                timeframe=Timeframe.M1,
                start=start,
                end=start + timedelta(minutes=10),
            )
        )
        assert len(bars) == 10
        assert bars[0].source == "binance_klines"
        # Restamped to canonical
        assert bars[0].symbol == "BTCUSD"

    def test_btcusdt_native_also_works(self, gateway) -> None:
        """Direct Binance pair name should also work."""
        gw, start = gateway
        bars = gw.pull_historical(
            HistoricalRange(
                symbol="BTCUSDT",
                timeframe=Timeframe.M1,
                start=start,
                end=start + timedelta(minutes=10),
            )
        )
        assert len(bars) == 10
        assert bars[0].symbol == "BTCUSDT"

    def test_unknown_symbol_returns_empty(self, gateway) -> None:
        gw, start = gateway
        bars = gw.pull_historical(
            HistoricalRange(
                symbol="UNKNOWN",
                timeframe=Timeframe.M1,
                start=start,
                end=start + timedelta(minutes=10),
            )
        )
        assert bars == []
