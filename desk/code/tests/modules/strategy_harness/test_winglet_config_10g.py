"""Phase 10.G config-write handlers on the OrchestratorWinglet:
config.set_instance_risk (persist override + respawn) + config.set_account (DB + publish).
"""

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
from db.base import AnalyticsBase, JournalsBase, PlatformBase, create_engine_for_db
from db.models import Account, InstanceOverride, Strategy
from modules.paper_trader import load_default_costs
from modules.strategy_harness import TemplateLoader
from modules.strategy_harness.winglet import OrchestratorWinglet, SpawnConfig

_TEST_PORT = 28803
_TEST_URL = f"ws://127.0.0.1:{_TEST_PORT}"
REPO_ROOT = Path(__file__).resolve().parents[5]
FIXTURE_ROOT = REPO_ROOT / "desk" / "code" / "tests" / "fixtures" / "dummy_strategy"
DEFAULT_COSTS_PATH = REPO_ROOT / "desk" / "paper" / "default_costs.json"


@contextlib.asynccontextmanager
async def _running_server() -> AsyncIterator[BusServer]:
    server = BusServer(host="127.0.0.1", port=_TEST_PORT)
    await server.start()
    try:
        yield server
    finally:
        await server.stop()


async def _wait_for(predicate, timeout: float = 4.0, interval: float = 0.05) -> None:
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        if predicate():
            return
        await asyncio.sleep(interval)
    raise AssertionError(f"predicate did not become true within {timeout}s")


@pytest.fixture
def engines(tmp_path: Path):
    p = create_engine_for_db(tmp_path / "platform.db")
    j = create_engine_for_db(tmp_path / "journals.db")
    a = create_engine_for_db(tmp_path / "analytics.db")
    PlatformBase.metadata.create_all(p)
    JournalsBase.metadata.create_all(j)
    AnalyticsBase.metadata.create_all(a)
    with Session(p) as s:
        s.add(
            Strategy(
                strategy_id="dummy",
                name="dummy",
                magic_base=9999,
                template_path=str(FIXTURE_ROOT),
                template_version="0.1.0",
                interface_version=1,
                status="ready",
                enabled=True,
            )
        )
        s.add(
            Account(
                account_id="paper_demo1",
                broker="paper",
                account_type="paper",
                daily_dd_budget_pct=5.0,
            )
        )
        s.commit()
    yield p, j, a, tmp_path
    for e in (p, j, a):
        e.dispose()


def _spawn_cfg(p, j, tmp) -> SpawnConfig:
    return SpawnConfig(
        template_loader=TemplateLoader(),
        template_dirs={"dummy": FIXTURE_ROOT},
        instance_root=tmp / "instances",
        platform_engine=p,
        journals_engine=j,
        cost_model=load_default_costs(DEFAULT_COSTS_PATH),
        initial_balance=10000.0,
    )


@pytest.mark.asyncio
async def test_set_instance_risk_persists_override_and_respawns(engines) -> None:
    p, j, _, tmp = engines
    iid = "dummy.9999.paper_demo1.auto-paper"
    async with _running_server():
        pub = BusClient(name="t-pub", url=_TEST_URL)
        await pub.connect()
        listener = BusClient(name="t-listen", url=_TEST_URL)
        await listener.connect()
        completed: list[MessageEnvelope] = []

        async def on_done(env: MessageEnvelope) -> None:
            completed.append(env)

        await listener.subscribe("strategy.spawn_completed.**", on_done)

        wg = OrchestratorWinglet(
            bus_url=_TEST_URL,
            heartbeat_publish_interval_s=999.0,
            spawn_config=_spawn_cfg(p, j, tmp),
        )
        await wg.start()
        await asyncio.sleep(0.15)

        # Initial spawn
        await pub.publish(
            "strategy.spawn_request",
            {
                "strategy_id": "dummy",
                "account_id": "paper_demo1",
                "run_tag": "auto-paper",
                "auto_start": True,
            },
        )
        await _wait_for(lambda: len(completed) >= 1)

        # Edit risk% → persist override + respawn (2nd spawn_completed)
        await pub.publish(f"config.set_instance_risk.{iid}", {"risk_per_trade_pct": 0.5})
        await _wait_for(lambda: len(completed) >= 2)

        # Override persisted (DB = source of truth)
        with Session(p) as s:
            row = s.get(InstanceOverride, (iid, "risk_per_trade_pct"))
            assert row is not None
            assert row.param_value.get("v") == 0.5

        await wg.stop()
        await pub.close()
        await listener.close()


@pytest.mark.asyncio
async def test_set_instance_risk_rejects_out_of_range(engines) -> None:
    p, j, _, tmp = engines
    iid = "dummy.9999.paper_demo1.auto-paper"
    async with _running_server():
        pub = BusClient(name="t-pub2", url=_TEST_URL)
        await pub.connect()
        wg = OrchestratorWinglet(
            bus_url=_TEST_URL,
            heartbeat_publish_interval_s=999.0,
            spawn_config=_spawn_cfg(p, j, tmp),
        )
        await wg.start()
        await asyncio.sleep(0.1)
        # No Instance row + out-of-range → no override written, no crash
        envelope = MessageEnvelope(
            topic=f"config.set_instance_risk.{iid}",
            sender="test",
            payload={"risk_per_trade_pct": 150.0},
            correlation_id="cfg-1",
        )
        await wg._handle_set_instance_risk(envelope)
        with Session(p) as s:
            assert s.get(InstanceOverride, (iid, "risk_per_trade_pct")) is None
        await wg.stop()
        await pub.close()


@pytest.mark.asyncio
async def test_set_account_updates_db_and_publishes(engines) -> None:
    p, j, _, tmp = engines
    async with _running_server():
        listener = BusClient(name="t-acct", url=_TEST_URL)
        await listener.connect()
        events: list[MessageEnvelope] = []

        async def on_acct(env: MessageEnvelope) -> None:
            events.append(env)

        await listener.subscribe("account.config.updated.**", on_acct)

        wg = OrchestratorWinglet(
            bus_url=_TEST_URL,
            heartbeat_publish_interval_s=999.0,
            spawn_config=_spawn_cfg(p, j, tmp),
        )
        await wg.start()
        await asyncio.sleep(0.15)

        pub = BusClient(name="t-acct-pub", url=_TEST_URL)
        await pub.connect()
        await pub.publish(
            "config.set_account.paper_demo1",
            {"initial_balance_usd": 100000, "daily_dd_budget_pct": 4.0},
        )
        await _wait_for(lambda: len(events) >= 1)

        with Session(p) as s:
            acct = s.get(Account, "paper_demo1")
            assert acct.initial_balance_usd == 100000.0
            assert acct.daily_dd_budget_pct == 4.0
        assert events[0].payload["initial_balance_usd"] == 100000

        await wg.stop()
        await pub.close()
        await listener.close()
