"""StrategyGroupingWinglet tests with real bus server."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from bus.client import BusClient
from bus.message import MessageEnvelope
from bus.server import BusServer
from db.base import AnalyticsBase, PlatformBase, create_engine_for_db
from db.models import Account, Instance, InstanceOverride, Strategy
from modules.analytics import FindingsStore
from modules.strategy_grouping.winglet import StrategyGroupingWinglet

_TEST_PORT = 28797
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
def engines(tmp_path: Path):
    platform = create_engine_for_db(tmp_path / "platform.db")
    analytics = create_engine_for_db(tmp_path / "analytics.db")
    PlatformBase.metadata.create_all(platform)
    AnalyticsBase.metadata.create_all(analytics)
    with Session(platform) as s:
        s.add(
            Strategy(
                strategy_id="audusd-asia",
                name="audusd-asia",
                magic_base=1000,
                template_path="/fake",
                template_version="0.1.0",
                status="ready",
            )
        )
        s.add(
            Account(
                account_id="demo1",
                broker="ic_markets",
                account_type="demo",
                daily_dd_budget_pct=5.0,
            )
        )
        s.flush()
        # 3 instances of audusd-asia on demo1 → triggers rule A
        for i, tag in enumerate(("run1", "run2", "run3")):
            s.add(
                Instance(
                    instance_id=f"audusd-asia.1000.demo1.{tag}",
                    strategy_id="audusd-asia",
                    account_id="demo1",
                    run_tag=tag,
                    magic=1000_001 + i,
                    instance_path=f"/fake/{tag}",
                    status="running",
                )
            )
            s.add(
                InstanceOverride(
                    instance_id=f"audusd-asia.1000.demo1.{tag}",
                    param_key="risk_per_trade_pct",
                    param_value={"v": 0.5},
                )
            )
        s.commit()
    yield platform, analytics
    platform.dispose()
    analytics.dispose()


@pytest.mark.asyncio
async def test_winglet_runs_checks_on_start_and_publishes(engines) -> None:
    platform, analytics = engines
    async with _running_server():
        client = BusClient(name="t", url=_TEST_URL)
        await client.connect()
        events: list[MessageEnvelope] = []

        async def on_event(env: MessageEnvelope) -> None:
            events.append(env)

        await client.subscribe("analytics.audit_findings.created", on_event)

        wg = StrategyGroupingWinglet(
            platform_engine=platform,
            analytics_engine=analytics,
            bus_url=_TEST_URL,
            interval_s=999.0,  # disable periodic; initial run only
        )
        await wg.start()

        # Initial run triggers rule A (same-instrument concentration)
        await _wait_for(lambda: len(events) >= 1, timeout=3.0)
        body = events[0].payload
        assert body["source_module"] == "strategy-grouping"
        assert body["summary"]["same_instrument_concentration"] >= 1

        # Confirm finding actually written to DB
        store = FindingsStore(analytics)
        open_findings = store.list_open(source_module="strategy-grouping")
        assert any(f.category == "same_instrument_concentration" for f in open_findings)

        await wg.stop()
        await client.close()


@pytest.mark.asyncio
async def test_winglet_run_now_topic_triggers_check(engines) -> None:
    platform, analytics = engines
    async with _running_server():
        client = BusClient(name="t2", url=_TEST_URL)
        await client.connect()
        events: list[MessageEnvelope] = []

        async def on_event(env: MessageEnvelope) -> None:
            events.append(env)

        await client.subscribe("analytics.audit_findings.created", on_event)

        wg = StrategyGroupingWinglet(
            platform_engine=platform,
            analytics_engine=analytics,
            bus_url=_TEST_URL,
            interval_s=999.0,
        )
        await wg.start()
        # Wait for initial run
        await _wait_for(lambda: len(events) >= 1, timeout=3.0)
        initial_count = len(events)

        # Resolve all open findings so next run produces new ones
        store = FindingsStore(analytics)
        for f in store.list_open():
            store.resolve(f.id, by="test")

        # Trigger run_now
        await client.publish("strategy_grouping.run_now", {})
        await _wait_for(lambda: len(events) > initial_count, timeout=3.0)

        await wg.stop()
        await client.close()
