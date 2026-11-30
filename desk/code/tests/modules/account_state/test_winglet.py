"""AccountStateProviderWinglet tests with real bus server."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from bus.client import BusClient
from bus.message import MessageEnvelope
from bus.server import BusServer
from db.base import AnalyticsBase, JournalsBase, create_engine_for_db
from modules.account_state.winglet import AccountStateProviderWinglet
from modules.strategy_harness.account_handle import AccountInfo, PositionInfo

_TEST_PORT = 28792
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


class _FakeHandle:
    """Minimal AccountHandle for winglet tests."""

    def __init__(self, account_id: str = "paper_demo1") -> None:
        self._account_id = account_id
        self._info = AccountInfo(
            account_id=account_id,
            balance=10000.0,
            equity=10000.0,
            margin=0.0,
            free_margin=10000.0,
            margin_level_pct=0.0,
            floating_pnl_usd=0.0,
            open_positions_count=0,
            snapshot_time=datetime.now(tz=UTC),
        )

    @property
    def account_id(self) -> str:
        return self._account_id

    @property
    def account_type(self) -> str:
        return "paper"

    def place_order(self, order):  # noqa: ANN001
        raise NotImplementedError

    def close_position(self, ticket, reason):  # noqa: ANN001
        raise NotImplementedError

    def get_open_positions(self) -> list[PositionInfo]:
        return []

    def get_account_state(self) -> AccountInfo:
        # Bump snapshot_time so subsequent calls have different timestamps
        self._info = AccountInfo(
            account_id=self._account_id,
            balance=self._info.balance,
            equity=self._info.equity + 1,  # nudge so peak tracking has signal
            margin=0.0,
            free_margin=self._info.equity,
            margin_level_pct=0.0,
            floating_pnl_usd=0.0,
            open_positions_count=0,
            snapshot_time=datetime.now(tz=UTC),
        )
        return self._info


@pytest.fixture
def engines(tmp_path: Path):
    """Separate journals + analytics engines per prod-config (6d.1, MUSTDO #3)."""
    journals = create_engine_for_db(tmp_path / "journals.db")
    analytics = create_engine_for_db(tmp_path / "analytics.db")
    JournalsBase.metadata.create_all(journals)
    AnalyticsBase.metadata.create_all(analytics)
    yield journals, analytics
    journals.dispose()
    analytics.dispose()


@pytest.mark.asyncio
async def test_winglet_publishes_snapshot_on_refresh(engines) -> None:
    """Subscriber on `account.state.<id>` receives a payload after a
    manual refresh trigger.
    """
    journals, analytics = engines
    async with _running_server():
        # Subscriber
        listener = BusClient(name="test-listener", url=_TEST_URL)
        await listener.connect()
        received: list[MessageEnvelope] = []

        async def on_msg(env: MessageEnvelope) -> None:
            received.append(env)

        await listener.subscribe("account.state.paper_demo1", on_msg)

        # Winglet under test
        handle = _FakeHandle("paper_demo1")
        winglet = AccountStateProviderWinglet(
            account_handle=handle,
            journals_engine=journals,
            analytics_engine=analytics,
            bus_url=_TEST_URL,
            poll_interval_s=99.0,  # disable poll for this test
        )
        await winglet.start()

        # Trigger a manual refresh via bus message
        await listener.publish("account.state.refresh.paper_demo1", {})

        await _wait_for(lambda: len(received) >= 1, timeout=3.0)

        payload = received[0].payload
        assert payload["account_id"] == "paper_demo1"
        assert payload["equity"] >= 10000.0
        assert "ts_utc" in payload
        assert "open_positions" in payload

        await winglet.stop()
        await listener.close()


@pytest.mark.asyncio
async def test_winglet_publishes_on_poll_tick(engines) -> None:
    """With a short poll interval, snapshots fire automatically and the
    winglet publishes them.
    """
    journals, analytics = engines
    async with _running_server():
        listener = BusClient(name="test-listener-2", url=_TEST_URL)
        await listener.connect()
        received: list[MessageEnvelope] = []

        async def on_msg(env: MessageEnvelope) -> None:
            received.append(env)

        await listener.subscribe("account.state.paper_demo2", on_msg)

        handle = _FakeHandle("paper_demo2")
        winglet = AccountStateProviderWinglet(
            account_handle=handle,
            journals_engine=journals,
            analytics_engine=analytics,
            bus_url=_TEST_URL,
            poll_interval_s=0.2,  # fast poll
        )
        await winglet.start()

        # Wait until at least 2 snapshots have come through
        await _wait_for(lambda: len(received) >= 2, timeout=3.0)

        await winglet.stop()
        await listener.close()
