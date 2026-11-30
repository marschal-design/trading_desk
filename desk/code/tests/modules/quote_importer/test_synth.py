"""Unit tests for quote_importer.synth — pure function, no bus."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from modules.candle_importer.models import Bar, Timeframe
from modules.paper_trader.cost_model import load_default_costs
from modules.quote_importer.synth import synth_quote_from_candle

REPO_ROOT = Path(__file__).resolve().parents[5]
DESK_ROOT = REPO_ROOT / "desk"
DEFAULT_COSTS_PATH = DESK_ROOT / "paper" / "default_costs.json"


@pytest.fixture(scope="module")
def cost_model():
    return load_default_costs(DEFAULT_COSTS_PATH)


def _bar(close: float = 0.65000, symbol: str = "AUDUSD", tf: Timeframe = Timeframe.M5) -> Bar:
    return Bar(
        symbol=symbol,
        timeframe=tf,
        open_time_utc=datetime(2026, 5, 18, 10, 0, tzinfo=UTC),
        open=close - 0.0005,
        high=close + 0.0010,
        low=close - 0.0010,
        close=close,
        volume=100.0,
        source="test",
    )


class TestSynthQuote:
    def test_basic_bid_ask_around_close(self, cost_model) -> None:
        bar = _bar(close=0.65000)
        q = synth_quote_from_candle(bar, cost_model)
        assert q.instrument == "AUDUSD"
        assert q.source == "synth"
        # Bid below close, ask above close, spread = ask - bid
        assert q.bid < bar.close < q.ask
        assert q.ask - q.bid == pytest.approx(q.spread, rel=1e-6)
        assert q.spread > 0
        assert q.spread_pips > 0

    def test_timestamp_at_bar_close(self, cost_model) -> None:
        from datetime import timedelta

        bar = _bar(close=0.65000, tf=Timeframe.M5)
        q = synth_quote_from_candle(bar, cost_model)
        expected_close_time = bar.open_time_utc + timedelta(minutes=5)
        assert q.timestamp == expected_close_time

    def test_h1_timestamp(self, cost_model) -> None:
        from datetime import timedelta

        bar = _bar(close=0.65000, tf=Timeframe.H1)
        q = synth_quote_from_candle(bar, cost_model)
        assert q.timestamp == bar.open_time_utc + timedelta(minutes=60)

    def test_unknown_instrument_falls_back(self, cost_model) -> None:
        """Unknown instrument should still get a quote (fallback cost profile)."""
        bar = _bar(close=1.234, symbol="UNKNOWNPAIR")
        q = synth_quote_from_candle(bar, cost_model)
        assert q.instrument == "UNKNOWNPAIR"
        assert q.spread > 0  # fallback gives conservative spread
