"""CandleImporterWinglet tests with a stubbed live source."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime

import pytest

from bus.client import BusClient
from bus.message import MessageEnvelope
from bus.server import BusServer
from modules.candle_importer.models import Bar, Timeframe
from modules.candle_importer.winglet import (
    CandleImporterWinglet,
    CandleSubscription,
)

_TEST_PORT = 28793
_TEST_URL = f"ws://127.0.0.1:{_TEST_PORT}"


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


class _StubLiveSource:
    """Test double for MT5LiveBridge. Records subscriptions; tests push
    synthetic bars via emit().
    """

    def __init__(self) -> None:
        self._callbacks: dict[tuple[str, Timeframe], list[Callable[[Bar], Awaitable[None]]]] = {}
        self.ensure_connected_called = False
        self.closed = False

    def ensure_connected(self) -> None:
        self.ensure_connected_called = True

    async def subscribe_live(
        self,
        *,
        symbol: str,
        timeframe: Timeframe,
        callback: Callable[[Bar], Awaitable[None]],
    ) -> None:
        self._callbacks.setdefault((symbol, timeframe), []).append(callback)

    async def stop_polling(self) -> None:
        pass

    def close(self) -> None:
        self.closed = True

    async def emit(self, bar: Bar) -> None:
        """Test helper — push a bar through registered callbacks."""
        callbacks = self._callbacks.get((bar.symbol, bar.timeframe), [])
        for cb in callbacks:
            await cb(bar)


def _bar(symbol: str = "AUDUSD", close: float = 0.65000, minute: int = 0) -> Bar:
    return Bar(
        symbol=symbol,
        timeframe=Timeframe.M1,
        open_time_utc=datetime(2026, 5, 11, 9, minute, tzinfo=UTC),
        open=close - 0.00005,
        high=close + 0.00010,
        low=close - 0.00010,
        close=close,
        volume=100.0,
        source="test",
    )


@pytest.mark.asyncio
async def test_winglet_publishes_bar_on_subscription() -> None:
    async with _running_server():
        listener = BusClient(name="test-cli", url=_TEST_URL)
        await listener.connect()
        received: list[MessageEnvelope] = []

        async def on_msg(env: MessageEnvelope) -> None:
            received.append(env)

        await listener.subscribe("candles.AUDUSD.M1", on_msg)

        source = _StubLiveSource()
        winglet = CandleImporterWinglet(
            live_source=source,  # type: ignore[arg-type]
            subscriptions=[CandleSubscription("AUDUSD", Timeframe.M1)],
            broker_id="ic-markets",
            bus_url=_TEST_URL,
        )
        await winglet.start()
        assert source.ensure_connected_called is True

        # Push a synthetic bar
        await source.emit(_bar(close=0.65010, minute=1))

        await _wait_for(lambda: len(received) >= 1, timeout=2.0)
        payload = received[0].payload
        assert payload["symbol"] == "AUDUSD"
        assert payload["timeframe"] == "M1"
        assert payload["close"] == 0.65010
        assert "open_time_utc" in payload

        await winglet.stop()
        assert source.closed is True
        await listener.close()


@pytest.mark.asyncio
async def test_winglet_routes_multiple_instruments_to_distinct_topics() -> None:
    async with _running_server():
        listener = BusClient(name="test-cli-2", url=_TEST_URL)
        await listener.connect()
        audusd: list[MessageEnvelope] = []
        eurusd: list[MessageEnvelope] = []

        async def on_aud(env: MessageEnvelope) -> None:
            audusd.append(env)

        async def on_eur(env: MessageEnvelope) -> None:
            eurusd.append(env)

        await listener.subscribe("candles.AUDUSD.M1", on_aud)
        await listener.subscribe("candles.EURUSD.M1", on_eur)

        source = _StubLiveSource()
        winglet = CandleImporterWinglet(
            live_source=source,  # type: ignore[arg-type]
            subscriptions=[
                CandleSubscription("AUDUSD", Timeframe.M1),
                CandleSubscription("EURUSD", Timeframe.M1),
            ],
            broker_id="ic-markets",
            bus_url=_TEST_URL,
        )
        await winglet.start()

        await source.emit(_bar(symbol="AUDUSD", close=0.65, minute=1))
        await source.emit(_bar(symbol="EURUSD", close=1.10, minute=1))

        await _wait_for(lambda: len(audusd) >= 1 and len(eurusd) >= 1, timeout=2.0)
        assert audusd[0].payload["symbol"] == "AUDUSD"
        assert eurusd[0].payload["symbol"] == "EURUSD"

        await winglet.stop()
        await listener.close()
