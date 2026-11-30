"""Live tests against the actual research/_data archives.

Marked local_only — relies on populated research/_data/dukascopy/ +
research/_data/binance_klines/ from download_archives.py run.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime
from pathlib import Path

import pytest

from modules.candle_importer.gateway import CandleGateway
from modules.candle_importer.models import HistoricalRange, Timeframe
from modules.candle_importer.sources.binance_klines_archive import (
    BinanceKlinesArchiveSource,
)
from modules.candle_importer.sources.dukascopy_archive import DukascopyArchiveSource

_REAL = os.environ.get("INTEGRATION_TEST_REAL_ARCHIVES") == "1"

pytestmark = pytest.mark.local_only

skip_if_not_real = pytest.mark.skipif(not _REAL, reason="set INTEGRATION_TEST_REAL_ARCHIVES=1")

# Repo root: desk-platform/
REPO_ROOT = Path(__file__).resolve().parents[5]
DUKAS_ROOT = REPO_ROOT / "research" / "_data" / "dukascopy"
BINANCE_ROOT = REPO_ROOT / "research" / "_data" / "binance_klines"


@skip_if_not_real
def test_dukascopy_audusd_2024_h1() -> None:
    """Pull 1 day of AUDUSD H1 from real Dukascopy archive.

    Note: Dukascopy bi5 download had ~35% miss rate (incl. weekends),
    so coverage within a single day can be partial. We just check that
    the source returns SOMETHING and bars look sensible.
    """
    if not (DUKAS_ROOT / "AUDUSD" / "M1" / "2024.csv").exists():
        pytest.skip("Real Dukascopy archive not present")

    src = DukascopyArchiveSource(archive_root=DUKAS_ROOT)
    bars = src.pull_historical(
        HistoricalRange(
            symbol="AUDUSD",
            timeframe=Timeframe.H1,
            start=datetime(2024, 3, 15, 0, tzinfo=UTC),
            end=datetime(2024, 3, 16, 0, tzinfo=UTC),
        )
    )
    assert len(bars) > 0, "expected ≥1 H1 bar for AUDUSD on Friday 2024-03-15"
    # Sanity: prices look like AUDUSD (around 0.65 in March 2024)
    assert 0.60 < bars[0].open < 0.70
    print(f"\n  AUDUSD 2024-03-15 H1 bars: {len(bars)} (gaps expected from bi5 misses)")
    print(f"  First: {bars[0].open_time_utc} O={bars[0].open:.5f} C={bars[0].close:.5f}")


@skip_if_not_real
def test_binance_btcusdt_2024_h1() -> None:
    """Pull 1 day of BTCUSDT H1 from real Binance archive."""
    if not (BINANCE_ROOT / "BTCUSDT" / "M1" / "2024.csv").exists():
        pytest.skip("Real Binance archive not present")

    src = BinanceKlinesArchiveSource(archive_root=BINANCE_ROOT)
    bars = src.pull_historical(
        HistoricalRange(
            symbol="BTCUSDT",
            timeframe=Timeframe.H1,
            start=datetime(2024, 6, 15, 0, tzinfo=UTC),
            end=datetime(2024, 6, 16, 0, tzinfo=UTC),
        )
    )
    # 24h = 24 H1 bars (crypto trades 24/7)
    assert len(bars) == 24
    print(f"\n  BTCUSDT 2024-06-15 H1 bars: {len(bars)}")
    print(f"  First: O={bars[0].open:.2f} C={bars[0].close:.2f}")


@skip_if_not_real
def test_gateway_routing_audusd_dukas() -> None:
    """Gateway routes AUDUSD to Dukascopy archive."""
    gw = CandleGateway(
        dukascopy=DukascopyArchiveSource(archive_root=DUKAS_ROOT),
        binance=BinanceKlinesArchiveSource(archive_root=BINANCE_ROOT),
    )
    bars = gw.pull_historical(
        HistoricalRange(
            symbol="AUDUSD",
            timeframe=Timeframe.D1,
            start=datetime(2024, 3, 15, tzinfo=UTC),
            end=datetime(2024, 3, 22, tzinfo=UTC),
        )
    )
    # Week of trading: ~5 daily bars (no weekends)
    assert 4 <= len(bars) <= 7
    assert bars[0].source == "dukascopy"


@skip_if_not_real
def test_gateway_btcusd_canonical_translates_to_btcusdt() -> None:
    """Canonical 'BTCUSD' (FTMO style) → translated to BTCUSDT for Binance."""
    gw = CandleGateway(
        dukascopy=DukascopyArchiveSource(archive_root=DUKAS_ROOT),
        binance=BinanceKlinesArchiveSource(archive_root=BINANCE_ROOT),
    )
    bars = gw.pull_historical(
        HistoricalRange(
            symbol="BTCUSD",  # canonical, not BTCUSDT
            timeframe=Timeframe.H4,
            start=datetime(2024, 6, 15, tzinfo=UTC),
            end=datetime(2024, 6, 22, tzinfo=UTC),
        )
    )
    assert len(bars) > 0
    assert bars[0].source == "binance_klines"
    # Restamped to canonical, not BTCUSDT
    assert bars[0].symbol == "BTCUSD"
    print(f"\n  BTCUSD H4 bars (week): {len(bars)}")
