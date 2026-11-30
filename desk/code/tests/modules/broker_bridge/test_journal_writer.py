"""Tests for JournalWriter — brain-side demo/live journal persistence (Phase 9.E step 4)."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from bus.client import BusClient
from bus.server import BusServer
from db.base import JournalsBase, create_engine_for_db
from db.models import Leg, Trade
from modules.broker_bridge import JournalWriter

_TEST_PORT = 28817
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
    raise AssertionError(f"predicate not true within {timeout}s")


@pytest.fixture
def journals_engine(tmp_path: Path):
    e = create_engine_for_db(tmp_path / "journals.db")
    JournalsBase.metadata.create_all(e)
    yield e
    e.dispose()


def _opened(account_type: str, *, trade_id: str = "live_i_5000001", ticket: int = 5000001) -> dict:
    return {
        "instance_id": "v2-btc-simpel.18001.ic_demo_5.v10",
        "account_id": "ic_demo_5",
        "account_type": account_type,
        "magic": 18001001,
        "ticket_id": ticket,
        "trade_id": trade_id,
        "instrument": "BTCUSD",
        "direction": "long",
        "lots": 0.1,
        "fill_price": 65000.0,
        "fill_time": "2026-06-01T12:00:00+00:00",
        "stop_price": 64000.0,
        "target_price": 67000.0,
        "risk_at_entry_usd": 100.0,
        "target_at_entry_usd": 200.0,
        "rr_at_entry": 2.0,
        "commission_usd": 0.0,
        "slippage_pips": 0.0,
    }


def _count_trades(engine) -> int:
    from sqlalchemy import func, select

    with Session(engine) as s:
        return s.scalar(select(func.count()).select_from(Trade)) or 0


async def _run_writer(engine, publishes) -> None:
    """Start a writer, run the publishes() coroutine against a publisher, stop."""
    async with _running_server():
        pub = BusClient(name="t-pub", url=_TEST_URL)
        await pub.connect()
        wg = JournalWriter(journals_engine=engine, bus_url=_TEST_URL)
        await wg.start()
        await asyncio.sleep(0.1)
        await publishes(pub)
        await wg.stop()
        await pub.close()


@pytest.mark.asyncio
async def test_writes_demo_trade(journals_engine) -> None:
    async def go(pub):
        iid = "v2-btc-simpel.18001.ic_demo_5.v10"
        await pub.publish(f"strategy.trade_opened.{iid}", _opened("demo"))
        await _wait_for(lambda: _count_trades(journals_engine) >= 1, timeout=2.0)

    await _run_writer(journals_engine, go)
    with Session(journals_engine) as s:
        t = s.get(Trade, "live_i_5000001")
        assert t is not None
        assert t.account_type == "demo"
        assert t.account_id == "ic_demo_5"
        assert t.magic == 18001001
        assert t.ticket_id == 5000001
        assert t.entry_price == 65000.0
        assert t.status == "open"
        leg = s.get(Leg, "live_i_5000001_l1")
        assert leg is not None
        assert leg.leg_type == "initial"


@pytest.mark.asyncio
async def test_ignores_paper_trade(journals_engine) -> None:
    """Paper trades are journaled by PaperTraderWinglet (R1 atomic) — the writer
    must NOT double-write them.
    """

    async def go(pub):
        iid = "v2-btc-simpel.18001.ic_demo_5.v10"
        await pub.publish(f"strategy.trade_opened.{iid}", _opened("paper", trade_id="paper_x"))
        await asyncio.sleep(0.3)  # give it a chance to (wrongly) write

    await _run_writer(journals_engine, go)
    assert _count_trades(journals_engine) == 0


@pytest.mark.asyncio
async def test_idempotent_on_republish(journals_engine) -> None:
    async def go(pub):
        iid = "v2-btc-simpel.18001.ic_demo_5.v10"
        await pub.publish(f"strategy.trade_opened.{iid}", _opened("demo"))
        await _wait_for(lambda: _count_trades(journals_engine) >= 1, timeout=2.0)
        # republish same trade_id (recovery scenario) → still exactly one row
        await pub.publish(f"strategy.trade_opened.{iid}", _opened("demo"))
        await asyncio.sleep(0.3)

    await _run_writer(journals_engine, go)
    assert _count_trades(journals_engine) == 1


@pytest.mark.asyncio
async def test_close_updates_trade(journals_engine) -> None:
    async def go(pub):
        iid = "v2-btc-simpel.18001.ic_demo_5.v10"
        await pub.publish(f"strategy.trade_opened.{iid}", _opened("demo"))
        await _wait_for(lambda: _count_trades(journals_engine) >= 1, timeout=2.0)
        await pub.publish(
            f"strategy.trade_closed.{iid}",
            {
                "instance_id": iid,
                "account_type": "demo",
                "trade_id": "live_i_5000001",
                "exit_time": "2026-06-01T14:00:00+00:00",
                "exit_price": 66000.0,
                "exit_reason": "tp_hit",
                "r_multiple": 1.0,
                "pnl_usd": 100.0,
                "commission_usd": 0.0,
            },
        )
        await _wait_for(
            lambda: _trade_status(journals_engine, "live_i_5000001") == "closed", timeout=2.0
        )

    await _run_writer(journals_engine, go)
    with Session(journals_engine) as s:
        t = s.get(Trade, "live_i_5000001")
        assert t.status == "closed"
        assert t.exit_price == 66000.0
        assert t.exit_reason == "tp_hit"
        assert t.r_multiple == 1.0


def _trade_status(engine, trade_id: str) -> str | None:
    with Session(engine) as s:
        t = s.get(Trade, trade_id)
        return t.status if t is not None else None
