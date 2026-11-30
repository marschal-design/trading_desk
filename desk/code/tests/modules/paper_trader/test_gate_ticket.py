"""Paper fill engine refuses an open signal that carries no gate ticket (audit C3)."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from bus.client import BusClient
from bus.message import MessageEnvelope
from bus.server import BusServer
from db.models import Account, Strategy
from modules.paper_trader import PaperTraderWinglet, load_default_costs
from modules.strategy_harness.gate_ticket import mint_ticket
from tests.helpers.db import make_prod_engines

_TEST_PORT = 28817
_TEST_URL = f"ws://127.0.0.1:{_TEST_PORT}"
REPO_ROOT = Path(__file__).resolve().parents[5]
DEFAULT_COSTS_PATH = REPO_ROOT / "desk" / "paper" / "default_costs.json"
INSTANCE = "dummy.9999.paper_demo1.run1"
SECRET = "paper-boot-secret"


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


def _signal(*, gate_ticket: str | None = None, lots: float = 0.01) -> dict:
    payload = {
        "instance_id": INSTANCE,
        "strategy_id": "dummy",
        "instrument": "AUDUSD",
        "direction": "long",
        "lots": lots,
        "stop_price": 0.64900,
        "target_price": 0.65200,
        "ticket_id": 1000,
        "magic": 9999001,
    }
    if gate_ticket is not None:
        payload["gate_ticket"] = gate_ticket
    return payload


def _ticket(lots: float = 0.01) -> str:
    return mint_ticket(
        SECRET,
        account_id="paper_demo1",
        instance_id=INSTANCE,
        strategy_id="dummy",
        magic=9999001,
        instrument="AUDUSD",
        direction="long",
        lots=lots,
        stop_price=0.64900,
        target_price=0.65200,
        ticket_id=1000,
    )


@pytest.fixture
def env(tmp_path: Path):
    engines = make_prod_engines(tmp_path)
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
    yield engines, load_default_costs(DEFAULT_COSTS_PATH)
    engines.dispose_all()


@pytest.mark.asyncio
async def test_an_unsigned_open_is_rejected_and_never_queued(env) -> None:
    engines, costs = env
    async with _running_server():
        pub = BusClient(name="t-pub-ticket", url=_TEST_URL)
        await pub.connect()
        listener = BusClient(name="t-listen-ticket", url=_TEST_URL)
        await listener.connect()
        rejected: list[MessageEnvelope] = []

        async def on_rejected(env_: MessageEnvelope) -> None:
            rejected.append(env_)

        await listener.subscribe("strategy.trade_rejected.**", on_rejected)

        wg = PaperTraderWinglet(
            platform_engine=engines.platform,
            journals_engine=engines.journals,
            cost_model=costs,
            bus_url=_TEST_URL,
            gate_secret=SECRET,
        )
        await wg.start()
        try:
            await pub.publish(
                f"strategy.spawn_completed.{INSTANCE}",
                {"instance_id": INSTANCE, "strategy_id": "dummy", "account_id": "paper_demo1"},
            )
            await _wait_for(lambda: wg.get_instance_state(INSTANCE) is not None, timeout=2.0)
            await pub.publish(
                "candles.AUDUSD.M1",
                {
                    "symbol": "AUDUSD",
                    "timeframe": "M1",
                    "open_time_utc": datetime(2026, 5, 13, 9, 0, tzinfo=UTC).isoformat(),
                    "open": 0.64995,
                    "high": 0.65010,
                    "low": 0.64990,
                    "close": 0.65000,
                    "volume": 100.0,
                    "source": "test",
                },
            )
            await asyncio.sleep(0.1)

            await pub.publish(f"strategy.signal.dummy.{INSTANCE}", _signal())
            await _wait_for(lambda: len(rejected) >= 1, timeout=2.0)

            assert rejected[0].payload["reason"] == "gate_ticket_missing"
            assert wg.get_instance_state(INSTANCE).pending_orders == []
        finally:
            await wg.stop()
            await listener.close()
            await pub.close()


@pytest.mark.asyncio
async def test_a_signed_open_is_queued(env) -> None:
    engines, costs = env
    async with _running_server():
        pub = BusClient(name="t-pub-ticket2", url=_TEST_URL)
        await pub.connect()
        wg = PaperTraderWinglet(
            platform_engine=engines.platform,
            journals_engine=engines.journals,
            cost_model=costs,
            bus_url=_TEST_URL,
            gate_secret=SECRET,
        )
        await wg.start()
        try:
            await pub.publish(
                f"strategy.spawn_completed.{INSTANCE}",
                {"instance_id": INSTANCE, "strategy_id": "dummy", "account_id": "paper_demo1"},
            )
            await _wait_for(lambda: wg.get_instance_state(INSTANCE) is not None, timeout=2.0)
            await pub.publish(
                "candles.AUDUSD.M1",
                {
                    "symbol": "AUDUSD",
                    "timeframe": "M1",
                    "open_time_utc": datetime(2026, 5, 13, 9, 0, tzinfo=UTC).isoformat(),
                    "open": 0.64995,
                    "high": 0.65010,
                    "low": 0.64990,
                    "close": 0.65000,
                    "volume": 100.0,
                    "source": "test",
                },
            )
            await asyncio.sleep(0.1)

            await pub.publish(f"strategy.signal.dummy.{INSTANCE}", _signal(gate_ticket=_ticket()))
            await _wait_for(
                lambda: len(wg.get_instance_state(INSTANCE).pending_orders) == 1, timeout=2.0
            )
        finally:
            await wg.stop()
            await pub.close()
