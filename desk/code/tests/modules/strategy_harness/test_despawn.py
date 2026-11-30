"""`strategy.despawn_request` removes an instance and answers the caller."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy.orm import Session

from bus.client import BusClient
from bus.message import MessageEnvelope
from bus.server import BusServer
from db.models import Account, Instance, Strategy
from modules.strategy_harness.winglet import OrchestratorWinglet
from tests.helpers.db import make_prod_engines

_TEST_PORT = 28832
_TEST_URL = f"ws://127.0.0.1:{_TEST_PORT}"
INSTANCE = "dummy.9999.paper_demo1.run1"


@contextlib.asynccontextmanager
async def _running_server() -> AsyncIterator[BusServer]:
    server = BusServer(host="127.0.0.1", port=_TEST_PORT)
    await server.start()
    try:
        yield server
    finally:
        await server.stop()


@pytest.fixture
def env(tmp_path: Path):
    engines = make_prod_engines(tmp_path)
    instance_root = tmp_path / "instances"
    with Session(engines.platform) as s:
        s.add(
            Strategy(
                strategy_id="dummy",
                name="dummy",
                magic_base=9999,
                template_path="/tmp/dummy",
                template_version="0.2.0",
                interface_version=2,
                status="ready",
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
        s.add(
            Instance(
                instance_id=INSTANCE,
                strategy_id="dummy",
                account_id="paper_demo1",
                run_tag="run1",
                magic=9999,
                instance_path=str(instance_root / INSTANCE),
                status="stopped",
                created_at=datetime(2026, 11, 23, tzinfo=UTC),
            )
        )
        s.commit()
    (instance_root / INSTANCE).mkdir(parents=True)
    (instance_root / INSTANCE / "state.json").write_text("{}", encoding="utf-8")
    cfg = SimpleNamespace(
        template_loader=None,
        template_dirs={},
        instance_root=instance_root,
        platform_engine=engines.platform,
        journals_engine=engines.journals,
        cost_model=None,
        initial_balance=100_000.0,
        cache_engine=None,
        prop_demo_manager=None,
        risk_governor=None,
    )
    yield engines, instance_root, cfg
    engines.dispose_all()


def _instance_row(engines) -> Instance | None:
    with Session(engines.platform) as s:
        return s.get(Instance, INSTANCE)


@pytest.mark.asyncio
async def test_despawn_removes_folder_and_row_then_reports_noop(env) -> None:
    engines, instance_root, cfg = env
    async with _running_server():
        client = BusClient(name="ui", url=_TEST_URL)
        await client.connect()
        wg = OrchestratorWinglet(
            bus_url=_TEST_URL, heartbeat_publish_interval_s=999.0, spawn_config=cfg
        )
        await wg.start()
        try:
            first = await client.call(f"strategy.despawn_request.{INSTANCE}", timeout_s=2.0)
            assert first.ok is True, first.raw
            assert first.result["removed"] is True
            assert first.result["was_running"] is False
            assert not (instance_root / INSTANCE).exists()
            assert _instance_row(engines) is None

            second = await client.call(f"strategy.despawn_request.{INSTANCE}", timeout_s=2.0)
            assert second.ok is True
            assert second.result["removed"] is False
        finally:
            await wg.stop()
            await client.close()


@pytest.mark.asyncio
async def test_despawn_writes_an_audit_line(env) -> None:
    engines, instance_root, cfg = env
    async with _running_server():
        listener = BusClient(name="t-lis-audit", url=_TEST_URL)
        await listener.connect()
        audits: list[MessageEnvelope] = []

        async def on_audit(envelope: MessageEnvelope) -> None:
            audits.append(envelope)

        await listener.subscribe("logs.audit", on_audit)
        client = BusClient(name="ui", url=_TEST_URL)
        await client.connect()
        wg = OrchestratorWinglet(
            bus_url=_TEST_URL, heartbeat_publish_interval_s=999.0, spawn_config=cfg
        )
        await wg.start()
        try:
            assert (await client.call(f"strategy.despawn_request.{INSTANCE}", timeout_s=2.0)).ok
            for _ in range(40):
                if any(a.payload.get("action_type") == "STRATEGY_DESPAWN" for a in audits):
                    break
                import asyncio

                await asyncio.sleep(0.05)
            assert any(a.payload.get("action_type") == "STRATEGY_DESPAWN" for a in audits)
            line = next(a for a in audits if a.payload.get("action_type") == "STRATEGY_DESPAWN")
            assert line.payload["target"] == INSTANCE
            assert line.payload["actor"] == "ui"
        finally:
            await wg.stop()
            await client.close()
            await listener.close()


@pytest.mark.asyncio
async def test_despawn_without_spawn_config_is_not_routed(env) -> None:
    """A brain started without SpawnConfig never subscribes, so the caller fails fast."""
    engines, _instance_root, _cfg = env
    async with _running_server():
        client = BusClient(name="ui", url=_TEST_URL)
        await client.connect()
        wg = OrchestratorWinglet(bus_url=_TEST_URL, heartbeat_publish_interval_s=999.0)
        await wg.start()
        try:
            result = await client.call(f"strategy.despawn_request.{INSTANCE}", timeout_s=3.0)
            assert result.ok is False
            assert result.code == "no_subscriber"
        finally:
            await wg.stop()
            await client.close()


@pytest.mark.asyncio
async def test_despawn_rejects_path_traversal_id(env) -> None:
    """An id from the bus must never become an rmtree target (audit C5)."""
    engines, instance_root, cfg = env
    victim = instance_root.parent / "victim"
    victim.mkdir()
    async with _running_server():
        client = BusClient(name="ui", url=_TEST_URL)
        await client.connect()
        wg = OrchestratorWinglet(
            bus_url=_TEST_URL, heartbeat_publish_interval_s=999.0, spawn_config=cfg
        )
        await wg.start()
        try:
            for bad in ("..\\victim", "C:\\Windows", "a/b", "x.y.z/../../victim"):
                res = await client.call(f"strategy.despawn_request.{bad}", timeout_s=2.0)
                assert res.ok is False
                assert res.code == "bad_request"
            assert victim.exists()
        finally:
            await wg.stop()
            await client.close()
