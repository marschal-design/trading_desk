"""QuoteImporterWinglet integration tests — bus publish + DB aggregation."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from bus.client import BusClient
from bus.message import MessageEnvelope
from bus.server import BusServer
from db.models import QuoteAggregate
from modules.paper_trader import load_default_costs
from modules.quote_importer import QuoteImporterWinglet
from tests.helpers.db import make_prod_engines

_TEST_PORT = 28825
_TEST_URL = f"ws://127.0.0.1:{_TEST_PORT}"
REPO_ROOT = Path(__file__).resolve().parents[5]
DESK_ROOT = REPO_ROOT / "desk"
DEFAULT_COSTS_PATH = DESK_ROOT / "paper" / "default_costs.json"


@contextlib.asynccontextmanager
async def _running_server() -> AsyncIterator[BusServer]:
    server = BusServer(host="127.0.0.1", port=_TEST_PORT)
    await server.start()
    try:
        yield server
    finally:
        await server.stop()


async def _wait_for(predicate, timeout: float = 3.0, interval: float = 0.05) -> None:
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        if predicate():
            return
        await asyncio.sleep(interval)
    raise AssertionError(f"predicate did not become true within {timeout}s")


def _bar_payload(*, symbol: str = "AUDUSD", minute: int, close: float) -> dict:
    return {
        "symbol": symbol,
        "timeframe": "M1",
        "open_time_utc": datetime(2026, 5, 18, 10, minute, tzinfo=UTC).isoformat(),
        "open": close - 0.0001,
        "high": close + 0.0002,
        "low": close - 0.0002,
        "close": close,
        "volume": 100.0,
        "source": "test",
    }


@pytest.fixture
def env(tmp_path: Path):
    engines = make_prod_engines(tmp_path)
    costs = load_default_costs(DEFAULT_COSTS_PATH)
    yield engines, costs
    engines.dispose_all()


@pytest.mark.asyncio
async def test_quote_published_on_each_candle(env) -> None:
    """Every candle → 1 quote published on quote.<instrument>."""
    engines, costs = env
    async with _running_server():
        publisher = BusClient(name="t-q-pub", url=_TEST_URL)
        await publisher.connect()
        listener = BusClient(name="t-q-lis", url=_TEST_URL)
        await listener.connect()
        quotes: list[MessageEnvelope] = []

        async def on_quote(env_: MessageEnvelope) -> None:
            quotes.append(env_)

        await listener.subscribe("quote.**", on_quote)

        wg = QuoteImporterWinglet(
            analytics_engine=engines.analytics,
            cost_model=costs,
            bus_url=_TEST_URL,
            flush_interval_s=999.0,  # disable auto-flush — drive explicitly
        )
        await wg.start()
        await asyncio.sleep(0.1)

        # 3 candles
        for i in range(3):
            await publisher.publish(
                "candles.AUDUSD.M1",
                _bar_payload(minute=i, close=0.65000 + i * 0.0010),
            )

        await _wait_for(lambda: len(quotes) >= 3, timeout=2.0)
        assert len(quotes) == 3
        for env_ in quotes:
            assert env_.topic == "quote.AUDUSD"
            p = env_.payload
            assert p["instrument"] == "AUDUSD"
            assert p["source"] == "synth"
            assert p["bid"] < p["ask"]
            assert "spread" in p
            assert "spread_pips" in p

        await wg.stop()
        await publisher.close()
        await listener.close()


@pytest.mark.asyncio
async def test_per_minute_aggregator_writes_row(env) -> None:
    """Three quotes in same minute → 1 QuoteAggregate row after minute boundary flush."""
    engines, costs = env
    async with _running_server():
        publisher = BusClient(name="t-q-agg", url=_TEST_URL)
        await publisher.connect()

        wg = QuoteImporterWinglet(
            analytics_engine=engines.analytics,
            cost_model=costs,
            bus_url=_TEST_URL,
            flush_interval_s=999.0,
        )
        await wg.start()
        await asyncio.sleep(0.1)

        # 3 quotes in the same minute — bar.close_time = 10:01, 10:01:5*0=10:01...
        # M1 with open_time=10:00 → close_time = 10:01
        for i in range(3):
            await publisher.publish(
                "candles.AUDUSD.M1",
                _bar_payload(minute=0, close=0.65000 + i * 0.0001),
            )
        await asyncio.sleep(0.2)

        # Bucket should be in-progress (minute 10:01 has 3 samples)
        bucket = wg.get_bucket("AUDUSD", "synth")
        assert bucket is not None
        assert len(bucket.spreads) == 3

        # Force-flush via stop (final flush)
        await wg.stop()
        # After stop: row persisted
        with Session(engines.analytics) as session:
            rows = list(session.execute(select(QuoteAggregate)).scalars())
            assert len(rows) == 1
            r = rows[0]
            assert r.instrument == "AUDUSD"
            assert r.sample_count == 3
            assert r.source == "synth"
            assert r.avg_spread > 0

        await publisher.close()


@pytest.mark.asyncio
async def test_minute_boundary_flushes_old_bucket(env) -> None:
    """When quote crosses minute boundary, old bucket gets persisted."""
    engines, costs = env
    async with _running_server():
        publisher = BusClient(name="t-q-boundary", url=_TEST_URL)
        await publisher.connect()

        wg = QuoteImporterWinglet(
            analytics_engine=engines.analytics,
            cost_model=costs,
            bus_url=_TEST_URL,
            flush_interval_s=999.0,
        )
        await wg.start()
        await asyncio.sleep(0.1)

        # Bar at minute=0 → close_time 10:01
        await publisher.publish("candles.AUDUSD.M1", _bar_payload(minute=0, close=0.65000))
        await asyncio.sleep(0.1)
        # Bar at minute=1 → close_time 10:02 (different minute)
        await publisher.publish("candles.AUDUSD.M1", _bar_payload(minute=1, close=0.65010))
        await asyncio.sleep(0.2)

        # The 10:01 bucket should have been flushed when the 10:02 quote arrived
        with Session(engines.analytics) as session:
            rows = list(session.execute(select(QuoteAggregate)).scalars())
            assert len(rows) == 1  # 10:01 row persisted
            assert rows[0].instrument == "AUDUSD"

        # Current bucket is now 10:02
        bucket = wg.get_bucket("AUDUSD", "synth")
        assert bucket is not None
        from datetime import datetime as _dt

        assert bucket.minute_utc == _dt(2026, 5, 18, 10, 2, tzinfo=UTC)

        await wg.stop()
        await publisher.close()
