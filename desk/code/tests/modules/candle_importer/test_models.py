"""Tests for Bar + Timeframe + HistoricalRange dataclasses."""

from __future__ import annotations

from datetime import UTC, datetime

from modules.candle_importer.models import Bar, HistoricalRange, Timeframe


class TestTimeframe:
    def test_minutes_mapping(self) -> None:
        assert Timeframe.M1.minutes == 1
        assert Timeframe.M5.minutes == 5
        assert Timeframe.H1.minutes == 60
        assert Timeframe.H4.minutes == 240
        assert Timeframe.D1.minutes == 1440


class TestBar:
    def test_basic_construction(self) -> None:
        b = Bar(
            symbol="AUDUSD",
            timeframe=Timeframe.H1,
            open_time_utc=datetime(2026, 5, 9, 12, tzinfo=UTC),
            open=0.6500,
            high=0.6520,
            low=0.6495,
            close=0.6510,
            volume=1234.5,
            source="dukascopy",
        )
        assert b.symbol == "AUDUSD"
        assert b.timeframe is Timeframe.H1


class TestHistoricalRange:
    def test_construction(self) -> None:
        r = HistoricalRange(
            symbol="AUDUSD",
            timeframe=Timeframe.M5,
            start=datetime(2026, 5, 1, tzinfo=UTC),
            end=datetime(2026, 5, 9, tzinfo=UTC),
        )
        assert r.symbol == "AUDUSD"
