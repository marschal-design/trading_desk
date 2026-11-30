"""Shared fixtures for strategies._shared helper tests."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from modules.candle_importer.models import Bar, Timeframe


def make_bar(
    *,
    symbol: str = "AUDUSD",
    timeframe: Timeframe = Timeframe.M5,
    open_time: datetime | None = None,
    open: float = 0.65000,
    high: float = 0.65100,
    low: float = 0.64900,
    close: float = 0.65050,
    volume: float = 100.0,
    source: str = "test",
) -> Bar:
    """Build a Bar with sensible defaults — tests override only what matters."""
    return Bar(
        symbol=symbol,
        timeframe=timeframe,
        open_time_utc=open_time or datetime(2026, 5, 18, 10, 0, tzinfo=UTC),
        open=open,
        high=high,
        low=low,
        close=close,
        volume=volume,
        source=source,
    )


def make_bars_sequence(
    *,
    count: int,
    timeframe: Timeframe = Timeframe.M5,
    start: datetime | None = None,
    base_price: float = 0.65000,
    drift_per_bar: float = 0.0,
    spread: float = 0.00050,
    symbol: str = "AUDUSD",
) -> list[Bar]:
    """Build a sequence of `count` bars with linear drift. Each bar advances
    by `timeframe.minutes` minutes. Useful for ATR + bar_utils tests.
    """
    start = start or datetime(2026, 5, 18, 0, 0, tzinfo=UTC)
    bars: list[Bar] = []
    for i in range(count):
        center = base_price + drift_per_bar * i
        bars.append(
            Bar(
                symbol=symbol,
                timeframe=timeframe,
                open_time_utc=start + timedelta(minutes=timeframe.minutes * i),
                open=center - spread / 2,
                high=center + spread,
                low=center - spread,
                close=center + spread / 2,
                volume=100.0,
                source="test",
            )
        )
    return bars


@pytest.fixture
def bar():
    """A single default Bar."""
    return make_bar()


@pytest.fixture
def ten_bars():
    """10 sequential M5 bars with mild drift."""
    return make_bars_sequence(count=10, drift_per_bar=0.00010)


@pytest.fixture
def fifty_bars():
    """50 sequential M5 bars with mild drift — enough for ATR(14)."""
    return make_bars_sequence(count=50, drift_per_bar=0.00010)
