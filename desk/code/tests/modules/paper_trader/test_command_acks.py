"""Close/modify commands answer the caller (canonical contract, bus/rpc.py)."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from bus.client import BusClient
from bus.server import BusServer
from db.models import Account, Strategy
from modules.paper_trader import PaperTraderWinglet, load_default_costs
from tests.helpers.db import make_prod_engines

_TEST_PORT = 28831
_TEST_URL = f"ws://127.0.0.1:{_TEST_PORT}"
REPO_ROOT = Path(__file__).resolve().parents[5]
DEFAULT_COSTS_PATH = REPO_ROOT / "desk" / "paper" / "default_costs.json"
INSTANCE = "dummy.9999.paper_demo1.run1"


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


def _bar_payload(*, close: float, minute: int, open_: float | None = None) -> dict:
    o = close - 0.00005 if open_ is None else open_
    return {
        "symbol": "AUDUSD",
        "timeframe": "M1",
        "open_time_utc": datetime(2026, 5, 13, 9, minute, tzinfo=UTC).isoformat(),
        "open": o,
        "high": max(o, close) + 0.00010,
        "low": min(o, close) - 0.00010,
        "close": close,
        "volume": 100.0,
        "source": "test",
    }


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


async def _open_position(wg: PaperTraderWinglet, publisher: BusClient) -> int:
    await publisher.publish(
        f"strategy.spawn_completed.{INSTANCE}",
        {"instance_id": INSTANCE, "strategy_id": "dummy", "account_id": "paper_demo1"},
    )
    await _wait_for(lambda: wg.get_instance_state(INSTANCE) is not None, timeout=2.0)
    await publisher.publish("candles.AUDUSD.M1", _bar_payload(close=0.65000, minute=0))
    await asyncio.sleep(0.1)
    await publisher.publish(
        f"strategy.signal.dummy.{INSTANCE}",
        {
            "instance_id": INSTANCE,
            "instrument": "AUDUSD",
            "direction": "long",
            "lots": 0.10,
            "stop_price": 0.64900,
            "target_price": 0.65200,
        },
    )
    await asyncio.sleep(0.1)
    await publisher.publish(
        "candles.AUDUSD.M1", _bar_payload(close=0.65050, minute=1, open_=0.65010)
    )
    await _wait_for(lambda: len(wg.get_instance_state(INSTANCE).open_positions) == 1, timeout=2.0)
    return next(iter(wg.get_instance_state(INSTANCE).open_positions))


@pytest.mark.asyncio
async def test_close_request_acks_with_the_queued_ticket(env) -> None:
    engines, costs = env
    async with _running_server():
        publisher = BusClient(name="t-pub-ack", url=_TEST_URL)
        await publisher.connect()
        wg = PaperTraderWinglet(
            platform_engine=engines.platform,
            journals_engine=engines.journals,
            cost_model=costs,
            bus_url=_TEST_URL,
        )
        await wg.start()
        try:
            ticket = await _open_position(wg, publisher)
            result = await publisher.call(
                f"strategy.close_request.{INSTANCE}", {"ticket": ticket, "reason": "manual"}
            )
            assert result.ok is True, result.raw
            assert result.result["queued"] is True
            assert result.result["ticket"] == ticket
            assert result.result["fraction"] == 1.0
        finally:
            await wg.stop()
            await publisher.close()


@pytest.mark.asyncio
async def test_close_request_for_an_unknown_ticket_is_rejected(env) -> None:
    engines, costs = env
    async with _running_server():
        publisher = BusClient(name="t-pub-ack2", url=_TEST_URL)
        await publisher.connect()
        wg = PaperTraderWinglet(
            platform_engine=engines.platform,
            journals_engine=engines.journals,
            cost_model=costs,
            bus_url=_TEST_URL,
        )
        await wg.start()
        try:
            ticket = await _open_position(wg, publisher)
            result = await publisher.call(
                f"strategy.close_request.{INSTANCE}", {"ticket": ticket + 999}
            )
            assert result.ok is False
            assert result.code == "not_found"
            assert result.error["detail"]["open_tickets"] == [ticket]
        finally:
            await wg.stop()
            await publisher.close()


@pytest.mark.asyncio
async def test_modify_without_any_price_is_rejected(env) -> None:
    engines, costs = env
    async with _running_server():
        publisher = BusClient(name="t-pub-ack3", url=_TEST_URL)
        await publisher.connect()
        wg = PaperTraderWinglet(
            platform_engine=engines.platform,
            journals_engine=engines.journals,
            cost_model=costs,
            bus_url=_TEST_URL,
        )
        await wg.start()
        try:
            ticket = await _open_position(wg, publisher)
            result = await publisher.call(f"strategy.modify_request.{INSTANCE}", {"ticket": ticket})
            assert result.ok is False
            assert result.code == "bad_request"
            assert "breakeven" in (result.message or "")
        finally:
            await wg.stop()
            await publisher.close()


@pytest.mark.asyncio
async def test_breakeven_moves_the_stop_to_the_entry_price(env) -> None:
    """The engine derives the price — the UI never sends one (gatekeeper doctrine)."""
    engines, costs = env
    async with _running_server():
        publisher = BusClient(name="t-pub-ack4", url=_TEST_URL)
        await publisher.connect()
        wg = PaperTraderWinglet(
            platform_engine=engines.platform,
            journals_engine=engines.journals,
            cost_model=costs,
            bus_url=_TEST_URL,
        )
        await wg.start()
        try:
            ticket = await _open_position(wg, publisher)
            state = wg.get_instance_state(INSTANCE)
            entry = state.open_positions[ticket].entry_price

            result = await publisher.call(
                f"strategy.modify_request.{INSTANCE}", {"ticket": ticket, "breakeven": True}
            )
            assert result.ok is True, result.raw
            assert result.result["stop_price"] == entry
            assert state.pending_modifies[0].new_stop_price == entry
        finally:
            await wg.stop()
            await publisher.close()


@pytest.mark.asyncio
async def test_breakeven_never_widens_the_stop(env) -> None:
    engines, costs = env
    async with _running_server():
        publisher = BusClient(name="t-pub-ack5", url=_TEST_URL)
        await publisher.connect()
        wg = PaperTraderWinglet(
            platform_engine=engines.platform,
            journals_engine=engines.journals,
            cost_model=costs,
            bus_url=_TEST_URL,
        )
        await wg.start()
        try:
            ticket = await _open_position(wg, publisher)
            # Tighten the stop above the entry first, then let it apply on a candle.
            assert (
                await publisher.call(
                    f"strategy.modify_request.{INSTANCE}",
                    {"ticket": ticket, "stop_price": 0.65030},
                )
            ).ok
            await publisher.publish("candles.AUDUSD.M1", _bar_payload(close=0.65060, minute=2))
            await _wait_for(
                lambda: (
                    wg.get_instance_state(INSTANCE).open_positions[ticket].stop_price == 0.65030
                ),
                timeout=2.0,
            )

            result = await publisher.call(
                f"strategy.modify_request.{INSTANCE}", {"ticket": ticket, "breakeven": True}
            )
            assert result.ok is False
            assert result.code == "bad_request"
            assert "widen" in (result.message or "")
        finally:
            await wg.stop()
            await publisher.close()
