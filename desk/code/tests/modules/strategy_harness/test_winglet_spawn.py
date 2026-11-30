"""OrchestratorWinglet spawn flow tests — strategy.spawn_request → spawn + register."""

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
from db.base import (
    AnalyticsBase,
    JournalsBase,
    PlatformBase,
    create_engine_for_db,
)
from db.models import Account, Instance, Strategy
from modules.paper_trader import load_default_costs
from modules.strategy_harness import TemplateLoader
from modules.strategy_harness.winglet import OrchestratorWinglet, SpawnConfig

_TEST_PORT = 28802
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


async def _wait_for(predicate, timeout: float = 3.0, interval: float = 0.05) -> None:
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
    # Seed strategy + account so spawn doesn't fail on FK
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


@pytest.mark.asyncio
async def test_spawn_request_creates_instance_and_starts(engines) -> None:
    p, j, _, tmp = engines
    costs = load_default_costs(DEFAULT_COSTS_PATH)

    async with _running_server():
        publisher = BusClient(name="t-pub", url=_TEST_URL)
        await publisher.connect()
        listener = BusClient(name="t-listen", url=_TEST_URL)
        await listener.connect()
        completed: list[MessageEnvelope] = []
        state_events: list[MessageEnvelope] = []

        async def on_done(env: MessageEnvelope) -> None:
            completed.append(env)

        async def on_state(env: MessageEnvelope) -> None:
            state_events.append(env)

        await listener.subscribe("strategy.spawn_completed.**", on_done)
        await listener.subscribe("strategy.state.**", on_state)

        spawn_cfg = SpawnConfig(
            template_loader=TemplateLoader(),
            template_dirs={"dummy": FIXTURE_ROOT},
            instance_root=tmp / "instances",
            platform_engine=p,
            journals_engine=j,
            cost_model=costs,
            initial_balance=10000.0,
        )
        wg = OrchestratorWinglet(
            bus_url=_TEST_URL,
            heartbeat_publish_interval_s=999.0,
            spawn_config=spawn_cfg,
        )
        await wg.start()
        await asyncio.sleep(0.15)

        await publisher.publish(
            "strategy.spawn_request",
            {
                "strategy_id": "dummy",
                "account_id": "paper_demo1",
                "run_tag": "auto-paper",
                "auto_start": True,
            },
        )

        await _wait_for(lambda: len(completed) >= 1, timeout=3.0)
        payload = completed[0].payload
        assert payload["strategy_id"] == "dummy"
        assert payload["instance_id"] == "dummy.9999.paper_demo1.auto-paper"
        assert payload["auto_started"] is True
        # Phase 9.E step 3: spawn_completed carries the real account_type
        assert payload["account_type"] == "paper"
        # Instance should now be registered + started
        assert wg.orchestrator.has(payload["instance_id"])
        # And the DB row the cockpit reads must agree that it is running
        with Session(p) as s:
            row = s.get(Instance, payload["instance_id"])
            assert row is not None and row.status == "running"
        # And we should have at least one state event ("started")
        await _wait_for(lambda: len(state_events) >= 1, timeout=2.0)

        await wg.stop()
        await publisher.close()
        await listener.close()


@pytest.mark.asyncio
async def test_spawn_request_with_overrides_bakes_them_into_config(engines) -> None:
    """UI/manifest spawn can attach bucket-B config overrides → persisted + baked into the
    instance's config.json (the mechanism behind the Strategy Manager config-variant form)."""
    import json

    p, j, _, tmp = engines
    costs = load_default_costs(DEFAULT_COSTS_PATH)

    async with _running_server():
        publisher = BusClient(name="t-pub-ov", url=_TEST_URL)
        await publisher.connect()
        listener = BusClient(name="t-listen-ov", url=_TEST_URL)
        await listener.connect()
        completed: list[MessageEnvelope] = []

        async def on_done(env: MessageEnvelope) -> None:
            completed.append(env)

        await listener.subscribe("strategy.spawn_completed.**", on_done)
        spawn_cfg = SpawnConfig(
            template_loader=TemplateLoader(),
            template_dirs={"dummy": FIXTURE_ROOT},
            instance_root=tmp / "instances",
            platform_engine=p,
            journals_engine=j,
            cost_model=costs,
            initial_balance=10000.0,
        )
        wg = OrchestratorWinglet(
            bus_url=_TEST_URL, heartbeat_publish_interval_s=999.0, spawn_config=spawn_cfg
        )
        await wg.start()
        await asyncio.sleep(0.15)

        await publisher.publish(
            "strategy.spawn_request",
            {
                "strategy_id": "dummy",
                "account_id": "paper_demo1",
                "run_tag": "variant",
                "auto_start": False,
                "overrides": {"max_trades_per_day": 3},  # bucket-B knob from the dummy fixture
            },
        )

        await _wait_for(lambda: len(completed) >= 1, timeout=3.0)
        iid = completed[0].payload["instance_id"]
        config = json.loads((tmp / "instances" / iid / "config.json").read_text())
        assert config["bucket_b_overrideable"]["max_trades_per_day"] == 3

        await wg.stop()
        await publisher.close()
        await listener.close()


@pytest.mark.asyncio
async def test_spawn_on_demo_account_routes_demo_type(engines) -> None:
    """Phase 9.E step 3: spawning on a demo account stamps account_type='demo'
    in spawn_completed (so the broker-bridge — not paper-trader — picks it up).
    """
    p, j, _, tmp = engines
    costs = load_default_costs(DEFAULT_COSTS_PATH)
    # Add a demo account alongside the seeded paper one
    with Session(p) as s:
        s.add(
            Account(
                account_id="ic_demo_5",
                broker="ic_markets",
                account_type="demo",
                daily_dd_budget_pct=5.0,
            )
        )
        s.commit()

    async with _running_server():
        publisher = BusClient(name="t-pub-demo", url=_TEST_URL)
        await publisher.connect()
        listener = BusClient(name="t-listen-demo", url=_TEST_URL)
        await listener.connect()
        completed: list[MessageEnvelope] = []

        async def on_done(env: MessageEnvelope) -> None:
            completed.append(env)

        await listener.subscribe("strategy.spawn_completed.**", on_done)

        spawn_cfg = SpawnConfig(
            template_loader=TemplateLoader(),
            template_dirs={"dummy": FIXTURE_ROOT},
            instance_root=tmp / "instances",
            platform_engine=p,
            journals_engine=j,
            cost_model=costs,
            initial_balance=10000.0,
        )
        wg = OrchestratorWinglet(
            bus_url=_TEST_URL, heartbeat_publish_interval_s=999.0, spawn_config=spawn_cfg
        )
        await wg.start()
        await asyncio.sleep(0.15)

        await publisher.publish(
            "strategy.spawn_request",
            {
                "strategy_id": "dummy",
                "account_id": "ic_demo_5",
                "run_tag": "v10",
                "auto_start": True,
            },
        )
        await _wait_for(lambda: len(completed) >= 1, timeout=3.0)
        payload = completed[0].payload
        assert payload["account_id"] == "ic_demo_5"
        assert payload["account_type"] == "demo"  # routed on real type, not hardcoded paper
        # the in-process handle also reflects demo
        handle = wg._handles[payload["instance_id"]]
        assert handle.account_type == "demo"

        await wg.stop()
        await publisher.close()
        await listener.close()


@pytest.mark.asyncio
async def test_spawn_request_missing_field_publishes_failure(engines) -> None:
    p, j, _, tmp = engines
    costs = load_default_costs(DEFAULT_COSTS_PATH)

    async with _running_server():
        publisher = BusClient(name="t-pub2", url=_TEST_URL)
        await publisher.connect()
        listener = BusClient(name="t-listen2", url=_TEST_URL)
        await listener.connect()
        failures: list[MessageEnvelope] = []

        async def on_fail(env: MessageEnvelope) -> None:
            failures.append(env)

        await listener.subscribe("strategy.spawn_failed.**", on_fail)

        spawn_cfg = SpawnConfig(
            template_loader=TemplateLoader(),
            template_dirs={"dummy": FIXTURE_ROOT},
            instance_root=tmp / "instances",
            platform_engine=p,
            journals_engine=j,
            cost_model=costs,
        )
        wg = OrchestratorWinglet(
            bus_url=_TEST_URL, heartbeat_publish_interval_s=999.0, spawn_config=spawn_cfg
        )
        await wg.start()
        await asyncio.sleep(0.1)

        # Missing account_id
        await publisher.publish(
            "strategy.spawn_request",
            {"strategy_id": "dummy", "run_tag": "x", "correlation_id": "abc123"},
        )

        await _wait_for(lambda: len(failures) >= 1, timeout=3.0)
        assert "missing required field" in failures[0].payload["reason"]

        await wg.stop()
        await publisher.close()
        await listener.close()


@pytest.mark.asyncio
async def test_spawn_request_unknown_strategy_id_fails(engines) -> None:
    p, j, _, tmp = engines
    costs = load_default_costs(DEFAULT_COSTS_PATH)

    async with _running_server():
        publisher = BusClient(name="t-pub3", url=_TEST_URL)
        await publisher.connect()
        listener = BusClient(name="t-listen3", url=_TEST_URL)
        await listener.connect()
        failures: list[MessageEnvelope] = []

        async def on_fail(env: MessageEnvelope) -> None:
            failures.append(env)

        await listener.subscribe("strategy.spawn_failed.**", on_fail)

        spawn_cfg = SpawnConfig(
            template_loader=TemplateLoader(),
            template_dirs={"dummy": FIXTURE_ROOT},
            instance_root=tmp / "instances",
            platform_engine=p,
            journals_engine=j,
            cost_model=costs,
        )
        wg = OrchestratorWinglet(
            bus_url=_TEST_URL, heartbeat_publish_interval_s=999.0, spawn_config=spawn_cfg
        )
        await wg.start()
        await asyncio.sleep(0.1)

        await publisher.publish(
            "strategy.spawn_request",
            {
                "strategy_id": "does-not-exist",
                "account_id": "paper_demo1",
                "run_tag": "run1",
                "correlation_id": "xyz",
            },
        )

        await _wait_for(lambda: len(failures) >= 1, timeout=3.0)
        assert "unknown strategy_id" in failures[0].payload["reason"]

        await wg.stop()
        await publisher.close()
        await listener.close()


@pytest.mark.asyncio
async def test_stop_request_via_bus_stops_instance(engines) -> None:
    p, j, _, tmp = engines
    costs = load_default_costs(DEFAULT_COSTS_PATH)

    async with _running_server():
        publisher = BusClient(name="t-pub4", url=_TEST_URL)
        await publisher.connect()

        spawn_cfg = SpawnConfig(
            template_loader=TemplateLoader(),
            template_dirs={"dummy": FIXTURE_ROOT},
            instance_root=tmp / "instances",
            platform_engine=p,
            journals_engine=j,
            cost_model=costs,
        )
        wg = OrchestratorWinglet(
            bus_url=_TEST_URL, heartbeat_publish_interval_s=999.0, spawn_config=spawn_cfg
        )
        await wg.start()
        await asyncio.sleep(0.1)

        # Spawn + start
        await publisher.publish(
            "strategy.spawn_request",
            {
                "strategy_id": "dummy",
                "account_id": "paper_demo1",
                "run_tag": "run1",
                "auto_start": True,
            },
        )
        instance_id = "dummy.9999.paper_demo1.run1"
        await _wait_for(lambda: wg.orchestrator.has(instance_id), timeout=3.0)

        # Stop via bus
        await publisher.publish(f"strategy.stop_request.{instance_id}", {})
        await _wait_for(lambda: not wg.orchestrator.has(instance_id), timeout=3.0)
        with Session(p) as s:
            row = s.get(Instance, instance_id)
            assert row is not None and row.status == "stopped"

        await wg.stop()
        await publisher.close()


def test_a_spawned_handle_signs_its_orders(engines) -> None:
    """The wiring that matters for audit C3: orchestrator -> handle -> ticket.

    `build_account_handle` must take the boot secret from the SpawnConfig, otherwise
    every executor rejects the handle's own orders as unverified.
    """
    from modules.strategy_harness.account_handle import Direction, OrderRequest
    from modules.strategy_harness.gate_ticket import verify_ticket

    p, j, _, tmp = engines
    published: list[tuple[str, dict]] = []
    wg = OrchestratorWinglet(bus_url=_TEST_URL, heartbeat_publish_interval_s=999.0)
    wg.spawn_config = SpawnConfig(
        template_loader=TemplateLoader(),
        template_dirs={},
        instance_root=tmp / "instances",
        platform_engine=p,
        journals_engine=j,
        cost_model=load_default_costs(DEFAULT_COSTS_PATH),
        gate_secret="boot-secret",
    )
    wg._enqueue_publish = lambda topic, payload: published.append((topic, payload))  # type: ignore[method-assign]

    handle = wg.build_account_handle(
        instance_id="dummy.9999.paper_demo1.run1",
        account_id="paper_demo1",
        strategy_id="dummy",
        account_type="paper",
        magic=9999001,
    )
    handle.place_order(
        OrderRequest(
            instrument="AUDUSD",
            direction=Direction.LONG,
            lots=0.01,
            stop_price=0.64900,
            target_price=0.65200,
        )
    )

    assert len(published) == 1
    payload = published[0][1]
    check = verify_ticket("boot-secret", payload["gate_ticket"], payload, account_id="paper_demo1")
    assert check.ok, check
