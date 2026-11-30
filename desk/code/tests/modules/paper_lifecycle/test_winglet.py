"""PaperLifecycleWinglet tests with real bus."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from bus.client import BusClient
from bus.message import MessageEnvelope
from bus.server import BusServer
from db.base import AnalyticsBase, create_engine_for_db
from modules.analytics import ApprovedStrategyRegistry
from modules.paper_lifecycle import PaperLifecycleWinglet

_TEST_PORT = 28801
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


@pytest.fixture
def analytics_engine(tmp_path: Path):
    e = create_engine_for_db(tmp_path / "analytics.db")
    AnalyticsBase.metadata.create_all(e)
    yield e
    e.dispose()


@pytest.mark.asyncio
async def test_winglet_spawns_unassigned_on_boot(analytics_engine) -> None:
    """Approved + unassigned strategy → spawn_request published on start."""
    registry = ApprovedStrategyRegistry(analytics_engine)
    registry.add(strategy_id="audusd-asia", version_hash="v1")

    async with _running_server():
        listener = BusClient(name="t-listen", url=_TEST_URL)
        await listener.connect()
        events: list[MessageEnvelope] = []

        async def on_spawn(env: MessageEnvelope) -> None:
            events.append(env)

        await listener.subscribe("strategy.spawn_request", on_spawn)

        wg = PaperLifecycleWinglet(analytics_engine=analytics_engine, bus_url=_TEST_URL)
        await wg.start()

        await _wait_for(lambda: len(events) >= 1, timeout=3.0)
        payload = events[0].payload
        assert payload["strategy_id"] == "audusd-asia"
        assert payload["account_id"] == "paper_demo1"
        assert payload["run_tag"] == "auto-paper"
        assert payload["auto_start"] is True

        await wg.stop()
        await listener.close()


@pytest.mark.asyncio
async def test_winglet_skips_already_assigned(analytics_engine) -> None:
    registry = ApprovedStrategyRegistry(analytics_engine)
    registry.add(strategy_id="audusd-asia", version_hash="v1")
    registry.mark_assigned(
        "audusd-asia",
        account_id="demo1",
        instance_id="audusd-asia.1000.demo1.run1",
        mode="demo",
    )

    async with _running_server():
        listener = BusClient(name="t-listen2", url=_TEST_URL)
        await listener.connect()
        events: list[MessageEnvelope] = []

        async def on_spawn(env: MessageEnvelope) -> None:
            events.append(env)

        await listener.subscribe("strategy.spawn_request", on_spawn)

        wg = PaperLifecycleWinglet(analytics_engine=analytics_engine, bus_url=_TEST_URL)
        await wg.start()
        await asyncio.sleep(0.3)
        assert events == []

        await wg.stop()
        await listener.close()


@pytest.mark.asyncio
async def test_winglet_idempotent_on_registry_changed_event(analytics_engine) -> None:
    """Two registry-changed events for same strategy → only ONE spawn_request."""
    registry = ApprovedStrategyRegistry(analytics_engine)
    registry.add(strategy_id="audusd-asia", version_hash="v1")

    async with _running_server():
        publisher = BusClient(name="t-pub", url=_TEST_URL)
        await publisher.connect()
        listener = BusClient(name="t-listen3", url=_TEST_URL)
        await listener.connect()
        events: list[MessageEnvelope] = []

        async def on_spawn(env: MessageEnvelope) -> None:
            events.append(env)

        await listener.subscribe("strategy.spawn_request", on_spawn)

        wg = PaperLifecycleWinglet(analytics_engine=analytics_engine, bus_url=_TEST_URL)
        await wg.start()
        await _wait_for(lambda: len(events) >= 1, timeout=3.0)
        initial = len(events)

        # Fire 3 more "registry changed" events — they should NOT double-spawn
        for _ in range(3):
            await publisher.publish("analytics.approved_strategies.changed", {})
        await asyncio.sleep(0.5)
        assert len(events) == initial

        await wg.stop()
        await publisher.close()
        await listener.close()


@pytest.mark.asyncio
async def test_winglet_picks_up_new_strategy_via_changed_event(analytics_engine) -> None:
    """Add a new approved strategy → publish change event → spawn fires."""
    registry = ApprovedStrategyRegistry(analytics_engine)

    async with _running_server():
        publisher = BusClient(name="t-pub2", url=_TEST_URL)
        await publisher.connect()
        listener = BusClient(name="t-listen4", url=_TEST_URL)
        await listener.connect()
        events: list[MessageEnvelope] = []

        async def on_spawn(env: MessageEnvelope) -> None:
            events.append(env)

        await listener.subscribe("strategy.spawn_request", on_spawn)

        wg = PaperLifecycleWinglet(analytics_engine=analytics_engine, bus_url=_TEST_URL)
        await wg.start()
        # No approved strategies yet → no spawns
        await asyncio.sleep(0.2)
        assert events == []

        # Now add one + fire the change event
        registry.add(strategy_id="xau-pyramid", version_hash="v1")
        await publisher.publish("analytics.approved_strategies.changed", {})

        await _wait_for(lambda: len(events) >= 1, timeout=3.0)
        assert events[0].payload["strategy_id"] == "xau-pyramid"

        await wg.stop()
        await publisher.close()
        await listener.close()
