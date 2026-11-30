"""BrokerAccountStateWinglet tests (Phase 9.H) — demo/live account.state source."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from datetime import UTC, datetime

import pytest

from bus.client import BusClient
from bus.message import MessageEnvelope
from bus.server import BusServer
from modules.broker_bridge import BrokerAccountStateWinglet, MockBrokerClient

from .conftest import collector

_PORT = 28840
_URL = f"ws://127.0.0.1:{_PORT}"


@contextlib.asynccontextmanager
async def _server() -> AsyncIterator[BusServer]:
    s = BusServer(host="127.0.0.1", port=_PORT)
    await s.start()
    try:
        yield s
    finally:
        await s.stop()


async def _wait_for(predicate, timeout: float = 3.0, interval: float = 0.05) -> None:
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        if predicate():
            return
        await asyncio.sleep(interval)
    raise AssertionError("predicate not true in time")


@pytest.mark.asyncio
async def test_publishes_account_state_on_start() -> None:
    broker = MockBrokerClient(account_id="ic_demo_5", balance=100_000.0)
    async with _server():
        listener = BusClient(name="l", url=_URL)
        await listener.connect()
        states: list[MessageEnvelope] = []
        await listener.subscribe("account.state.ic_demo_5", collector(states))
        await asyncio.sleep(0.1)

        wg = BrokerAccountStateWinglet(
            account_id="ic_demo_5", broker=broker, bus_url=_URL, poll_interval_s=0.2
        )
        await wg.start()
        await _wait_for(lambda: len(states) >= 1)
        p = states[0].payload
        assert p["account_id"] == "ic_demo_5"
        assert p["balance"] == 100_000.0
        assert p["equity"] == 100_000.0
        assert p["dd_today_pct"] == 0.0  # fresh account, no drawdown
        assert p["dd_total_pct"] == 0.0
        await wg.stop()
        await listener.close()


@pytest.mark.asyncio
async def test_drawdown_reflects_equity_drop() -> None:
    broker = MockBrokerClient(account_id="ic_demo_6", balance=100_000.0)
    async with _server():
        listener = BusClient(name="l2", url=_URL)
        await listener.connect()
        states: list[MessageEnvelope] = []
        await listener.subscribe("account.state.ic_demo_6", collector(states))
        await asyncio.sleep(0.1)

        # clock fixed so peak (first poll) and the dropped poll are the same UTC day
        fixed = datetime(2026, 6, 3, 12, 0, tzinfo=UTC)
        wg = BrokerAccountStateWinglet(
            account_id="ic_demo_6",
            broker=broker,
            bus_url=_URL,
            poll_interval_s=0.1,
            clock=lambda: fixed,
        )
        await wg.start()
        await _wait_for(lambda: len(states) >= 1)  # peak captured at 100k

        broker.set_equity(98_000.0)  # 2% drop from peak
        await wg.on_message(_refresh_env("ic_demo_6"))
        await _wait_for(lambda: any(s.payload["equity"] == 98_000.0 for s in states))
        dropped = next(s.payload for s in states if s.payload["equity"] == 98_000.0)
        assert abs(dropped["dd_total_pct"] - 2.0) < 1e-6  # (100k-98k)/100k = 2%
        await wg.stop()
        await listener.close()


def _refresh_env(account_id: str) -> MessageEnvelope:
    return MessageEnvelope(
        topic=f"account.state.refresh.{account_id}",
        payload={},
        sender="test",
        correlation_id=None,
    )


@pytest.mark.asyncio
async def test_reference_survives_a_restart(tmp_path) -> None:
    """A restart must not reset the DD anchors (audit C6)."""
    broker = MockBrokerClient(account_id="ic_demo_7", balance=100_000.0)
    fixed = datetime(2026, 6, 3, 12, 0, tzinfo=UTC)
    async with _server():
        listener = BusClient(name="l3", url=_URL)
        await listener.connect()
        states: list[MessageEnvelope] = []
        await listener.subscribe("account.state.ic_demo_7", collector(states))
        await asyncio.sleep(0.1)

        first = BrokerAccountStateWinglet(
            account_id="ic_demo_7",
            broker=broker,
            bus_url=_URL,
            poll_interval_s=0.1,
            clock=lambda: fixed,
            reference_dir=tmp_path,
        )
        await first.start()
        await _wait_for(lambda: len(states) >= 1)  # peak = 100k
        await first.stop()

        # Restart with the account already 3% down: the persisted reference must
        # keep the 100k peak, so dd_total is 3% — not 0%.
        broker.set_equity(97_000.0)
        second = BrokerAccountStateWinglet(
            account_id="ic_demo_7",
            broker=broker,
            bus_url=_URL,
            poll_interval_s=0.1,
            clock=lambda: fixed,
            reference_dir=tmp_path,
        )
        await second.start()
        await _wait_for(lambda: any(s.payload["equity"] == 97_000.0 for s in states))
        after = next(s.payload for s in states if s.payload["equity"] == 97_000.0)
        assert abs(after["dd_total_pct"] - 3.0) < 1e-6
        assert abs(after["dd_today_pct"] - 3.0) < 1e-6
        assert after["initial_balance"] == 100_000.0
        await second.stop()
        await listener.close()
