"""PaperTraderWinglet tests (Phase 6d.4).

These tests run the new winglet end-to-end against a real BusServer + real
SQLite engines (per the 6d.1 prod-config split). They cover:

  - Lifecycle: starts up, publishes online, subscribes to expected topics
  - Spawn registration: registers instance from strategy.spawn_completed event
  - Next-bar-open semantics: signal queued at bar N close → fills at bar N+1 open
  - Gap-through fill: bar opens past stop/target → exit at bar.open ± slippage
  - SL/TP detection on subsequent candles
  - Trade row persistence to journals.db
  - trade_opened / trade_closed bus events with correct payload shape
  - State recovery: open Trades in DB → rebuilt in memory + republished
  - Crisis kill_all closes all open positions across all instances
  - Unknown-instance signal → trade_rejected event
  - Non-paper account → ignored at spawn registration
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from bus.client import BusClient
from bus.message import MessageEnvelope
from bus.server import BusServer
from db.models import Account, Strategy, Trade
from modules.paper_trader import PaperTraderWinglet, load_default_costs
from tests.helpers.db import make_prod_engines

_TEST_PORT = 28806
_TEST_URL = f"ws://127.0.0.1:{_TEST_PORT}"
REPO_ROOT = Path(__file__).resolve().parents[5]  # desk-platform/
DESK_ROOT = REPO_ROOT / "desk"
DEFAULT_COSTS_PATH = DESK_ROOT / "paper" / "default_costs.json"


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


def _bar_payload(
    *, symbol: str = "AUDUSD", close: float = 0.65000, minute: int = 0, open_: float | None = None
) -> dict:
    o = close - 0.00005 if open_ is None else open_
    return {
        "symbol": symbol,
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
    # Seed Strategy + Account so spawn_completed events resolve.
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
        s.add(
            Account(
                account_id="ftmo_demo_1",
                broker="ftmo",
                account_type="demo",
                daily_dd_budget_pct=4.5,
            )
        )
        s.commit()
    costs = load_default_costs(DEFAULT_COSTS_PATH)
    yield engines, costs
    engines.dispose_all()


# ---------- Lifecycle ----------


@pytest.mark.asyncio
async def test_winglet_starts_and_publishes_online(env) -> None:
    engines, costs = env
    async with _running_server():
        listener = BusClient(name="t-listen", url=_TEST_URL)
        await listener.connect()
        online: list[MessageEnvelope] = []

        async def on_online(env_: MessageEnvelope) -> None:
            online.append(env_)

        await listener.subscribe("winglet.paper-trader.online", on_online)

        wg = PaperTraderWinglet(
            platform_engine=engines.platform,
            journals_engine=engines.journals,
            cost_model=costs,
            bus_url=_TEST_URL,
        )
        await wg.start()
        await _wait_for(lambda: len(online) >= 1, timeout=2.0)
        # BaseWinglet publishes `online` while state == STARTING; transitions to
        # RUNNING immediately after. Either value is correct in this lifecycle.
        assert online[0].payload["state"] in ("starting", "running")
        assert online[0].payload["name"] == "paper-trader"

        await wg.stop()
        await listener.close()


# ---------- Instance registration ----------


@pytest.mark.asyncio
async def test_winglet_registers_instance_on_spawn_completed(env) -> None:
    engines, costs = env
    async with _running_server():
        publisher = BusClient(name="t-pub", url=_TEST_URL)
        await publisher.connect()

        wg = PaperTraderWinglet(
            platform_engine=engines.platform,
            journals_engine=engines.journals,
            cost_model=costs,
            bus_url=_TEST_URL,
        )
        await wg.start()
        await asyncio.sleep(0.1)

        await publisher.publish(
            "strategy.spawn_completed.dummy.9999.paper_demo1.run1",
            {
                "instance_id": "dummy.9999.paper_demo1.run1",
                "strategy_id": "dummy",
                "account_id": "paper_demo1",
                "run_tag": "run1",
                "magic": 9999,
                "auto_started": True,
            },
        )
        await _wait_for(
            lambda: wg.get_instance_state("dummy.9999.paper_demo1.run1") is not None,
            timeout=2.0,
        )
        st = wg.get_instance_state("dummy.9999.paper_demo1.run1")
        assert st is not None
        assert st.account_id == "paper_demo1"
        assert st.magic == 9999
        assert st.balance == 10000.0  # default initial_balance

        await wg.stop()
        await publisher.close()


@pytest.mark.asyncio
async def test_winglet_publishes_account_state_on_candle(env) -> None:
    """Phase 9.C: a registered paper instance → account.state.<account_id> is
    published on each candle, with BAR TIME as ts_utc (gap A fix — feeds the gate).
    """
    engines, costs = env
    async with _running_server():
        publisher = BusClient(name="t-pub-as", url=_TEST_URL)
        await publisher.connect()
        listener = BusClient(name="t-listen-as", url=_TEST_URL)
        await listener.connect()
        states: list[MessageEnvelope] = []

        async def on_state(env_: MessageEnvelope) -> None:
            states.append(env_)

        await listener.subscribe("account.state.paper_demo1", on_state)

        wg = PaperTraderWinglet(
            platform_engine=engines.platform,
            journals_engine=engines.journals,
            cost_model=costs,
            bus_url=_TEST_URL,
        )
        await wg.start()
        await asyncio.sleep(0.1)
        await publisher.publish(
            "strategy.spawn_completed.dummy.9999.paper_demo1.run1",
            {
                "instance_id": "dummy.9999.paper_demo1.run1",
                "strategy_id": "dummy",
                "account_id": "paper_demo1",
                "run_tag": "run1",
                "magic": 9999,
            },
        )
        await _wait_for(
            lambda: wg.get_instance_state("dummy.9999.paper_demo1.run1") is not None, timeout=2.0
        )

        # Feed a candle (no signal needed) → account state should publish
        await publisher.publish("candles.AUDUSD.M1", _bar_payload(minute=0))
        await _wait_for(lambda: len(states) >= 1, timeout=2.0)

        snap = states[0].payload
        assert snap["account_id"] == "paper_demo1"
        assert snap["equity"] == 10000.0  # no positions yet → equity == balance
        # ts_utc is the BAR time, not wall-clock
        assert snap["ts_utc"] == datetime(2026, 5, 13, 9, 0, tzinfo=UTC).isoformat()

        await wg.stop()
        await listener.close()
        await publisher.close()


@pytest.mark.asyncio
async def test_winglet_ignores_non_paper_account_at_spawn(env) -> None:
    engines, costs = env
    async with _running_server():
        publisher = BusClient(name="t-pub2", url=_TEST_URL)
        await publisher.connect()
        wg = PaperTraderWinglet(
            platform_engine=engines.platform,
            journals_engine=engines.journals,
            cost_model=costs,
            bus_url=_TEST_URL,
        )
        await wg.start()
        await asyncio.sleep(0.1)

        await publisher.publish(
            "strategy.spawn_completed.dummy.9999.ftmo_demo_1.run1",
            {
                "instance_id": "dummy.9999.ftmo_demo_1.run1",
                "strategy_id": "dummy",
                "account_id": "ftmo_demo_1",
                "run_tag": "run1",
            },
        )
        # Allow the message to flow
        await asyncio.sleep(0.3)
        # Demo accounts go through broker bridge, NOT paper-trader
        assert wg.get_instance_state("dummy.9999.ftmo_demo_1.run1") is None

        await wg.stop()
        await publisher.close()


# ---------- Next-bar-open fill semantics ----------


@pytest.mark.asyncio
async def test_signal_fills_at_next_bar_open(env) -> None:
    engines, costs = env
    async with _running_server():
        publisher = BusClient(name="t-pub3", url=_TEST_URL)
        await publisher.connect()
        listener = BusClient(name="t-listen3", url=_TEST_URL)
        await listener.connect()
        trade_opened: list[MessageEnvelope] = []

        async def on_open(env_: MessageEnvelope) -> None:
            trade_opened.append(env_)

        await listener.subscribe("strategy.trade_opened.**", on_open)

        wg = PaperTraderWinglet(
            platform_engine=engines.platform,
            journals_engine=engines.journals,
            cost_model=costs,
            bus_url=_TEST_URL,
        )
        await wg.start()
        await asyncio.sleep(0.1)

        # Register the instance
        instance_id = "dummy.9999.paper_demo1.run1"
        await publisher.publish(
            f"strategy.spawn_completed.{instance_id}",
            {
                "instance_id": instance_id,
                "strategy_id": "dummy",
                "account_id": "paper_demo1",
            },
        )
        await _wait_for(lambda: wg.get_instance_state(instance_id) is not None, timeout=2.0)

        # Bar 1 — signal bar (no fill yet, just sets market data)
        await publisher.publish("candles.AUDUSD.M1", _bar_payload(close=0.65000, minute=0))
        await asyncio.sleep(0.1)

        # Signal — should be queued, NOT filled immediately (no fill at signal-bar close)
        await publisher.publish(
            "strategy.signal.dummy.dummy.9999.paper_demo1.run1",
            {
                "instance_id": instance_id,
                "instrument": "AUDUSD",
                "direction": "long",
                "lots": 0.01,
                "stop_price": 0.64900,
                "target_price": 0.65200,
            },
        )
        await asyncio.sleep(0.2)
        # No fill yet — pending only
        assert len(trade_opened) == 0
        st = wg.get_instance_state(instance_id)
        assert len(st.pending_orders) == 1
        assert len(st.open_positions) == 0

        # Bar 2 — next bar arrives → pending order fills at this bar's open
        await publisher.publish(
            "candles.AUDUSD.M1", _bar_payload(close=0.65050, minute=1, open_=0.65010)
        )
        await _wait_for(lambda: len(trade_opened) >= 1, timeout=2.0)
        payload = trade_opened[0].payload
        assert payload["instance_id"] == instance_id
        # Fill should be at bar.open + half-spread + slippage, NOT bar.close
        assert payload["fill_price"] > 0.65010
        assert payload["fill_price"] < 0.65050  # not at bar.close
        assert payload["instrument"] == "AUDUSD"
        assert payload["direction"] == "long"

        # State: pending → open
        st = wg.get_instance_state(instance_id)
        assert len(st.pending_orders) == 0
        assert len(st.open_positions) == 1

        # Trade row written to journals.db
        with Session(engines.journals) as session:
            trades = session.query(Trade).all()
        assert len(trades) == 1
        assert trades[0].status == "open"
        assert trades[0].account_type == "paper"
        assert trades[0].account_id == "paper_demo1"

        await wg.stop()
        await publisher.close()
        await listener.close()


# ---------- SL/TP hits ----------


@pytest.mark.asyncio
async def test_tp_hit_closes_position_and_publishes_trade_closed(env) -> None:
    engines, costs = env
    async with _running_server():
        publisher = BusClient(name="t-pub4", url=_TEST_URL)
        await publisher.connect()
        listener = BusClient(name="t-listen4", url=_TEST_URL)
        await listener.connect()
        trade_closed: list[MessageEnvelope] = []

        async def on_close(env_: MessageEnvelope) -> None:
            trade_closed.append(env_)

        await listener.subscribe("strategy.trade_closed.**", on_close)

        wg = PaperTraderWinglet(
            platform_engine=engines.platform,
            journals_engine=engines.journals,
            cost_model=costs,
            bus_url=_TEST_URL,
        )
        await wg.start()
        await asyncio.sleep(0.1)

        instance_id = "dummy.9999.paper_demo1.run1"
        await publisher.publish(
            f"strategy.spawn_completed.{instance_id}",
            {"instance_id": instance_id, "strategy_id": "dummy", "account_id": "paper_demo1"},
        )
        await _wait_for(lambda: wg.get_instance_state(instance_id) is not None, timeout=2.0)

        # Bar 0 establishes market data
        await publisher.publish("candles.AUDUSD.M1", _bar_payload(close=0.65000, minute=0))
        await asyncio.sleep(0.1)
        # Submit signal
        await publisher.publish(
            "strategy.signal.dummy.dummy.9999.paper_demo1.run1",
            {
                "instance_id": instance_id,
                "instrument": "AUDUSD",
                "direction": "long",
                "lots": 0.01,
                "stop_price": 0.64900,
                "target_price": 0.65200,
            },
        )
        await asyncio.sleep(0.1)
        # Bar 1 — fills the pending order at bar.open
        await publisher.publish(
            "candles.AUDUSD.M1", _bar_payload(close=0.65050, minute=1, open_=0.65010)
        )
        await asyncio.sleep(0.2)
        # Bar 2 — TP hit (high >= target 0.65200)
        await publisher.publish(
            "candles.AUDUSD.M1",
            {
                "symbol": "AUDUSD",
                "timeframe": "M1",
                "open_time_utc": datetime(2026, 5, 13, 9, 2, tzinfo=UTC).isoformat(),
                "open": 0.65100,
                "high": 0.65300,
                "low": 0.65080,
                "close": 0.65250,
                "volume": 100.0,
                "source": "test",
            },
        )
        await _wait_for(lambda: len(trade_closed) >= 1, timeout=2.0)
        payload = trade_closed[0].payload
        assert payload["exit_reason"] == "tp_hit"
        assert payload["pnl_usd"] > 0  # profitable close
        # Open positions cleared
        st = wg.get_instance_state(instance_id)
        assert len(st.open_positions) == 0
        # Trade row marked closed
        with Session(engines.journals) as session:
            trade = session.query(Trade).first()
        assert trade.status == "closed"
        assert trade.exit_reason == "tp_hit"

        await wg.stop()
        await publisher.close()
        await listener.close()


@pytest.mark.asyncio
async def test_sl_hit_closes_with_loss(env) -> None:
    engines, costs = env
    async with _running_server():
        publisher = BusClient(name="t-pub5", url=_TEST_URL)
        await publisher.connect()
        listener = BusClient(name="t-listen5", url=_TEST_URL)
        await listener.connect()
        trade_closed: list[MessageEnvelope] = []

        await listener.subscribe(
            "strategy.trade_closed.**",
            lambda e: trade_closed.append(e),  # type: ignore[arg-type,misc]
        )

        wg = PaperTraderWinglet(
            platform_engine=engines.platform,
            journals_engine=engines.journals,
            cost_model=costs,
            bus_url=_TEST_URL,
        )
        await wg.start()
        await asyncio.sleep(0.1)

        instance_id = "dummy.9999.paper_demo1.run1"
        await publisher.publish(
            f"strategy.spawn_completed.{instance_id}",
            {"instance_id": instance_id, "strategy_id": "dummy", "account_id": "paper_demo1"},
        )
        await _wait_for(lambda: wg.get_instance_state(instance_id) is not None, timeout=2.0)

        await publisher.publish("candles.AUDUSD.M1", _bar_payload(close=0.65000, minute=0))
        await asyncio.sleep(0.1)
        await publisher.publish(
            "strategy.signal.dummy.dummy.9999.paper_demo1.run1",
            {
                "instance_id": instance_id,
                "instrument": "AUDUSD",
                "direction": "long",
                "lots": 0.01,
                "stop_price": 0.64900,
                "target_price": 0.65200,
            },
        )
        await asyncio.sleep(0.1)
        # Fill bar
        await publisher.publish(
            "candles.AUDUSD.M1", _bar_payload(close=0.64950, minute=1, open_=0.64980)
        )
        await asyncio.sleep(0.2)
        # SL hit bar
        await publisher.publish(
            "candles.AUDUSD.M1",
            {
                "symbol": "AUDUSD",
                "timeframe": "M1",
                "open_time_utc": datetime(2026, 5, 13, 9, 2, tzinfo=UTC).isoformat(),
                "open": 0.64920,
                "high": 0.64940,
                "low": 0.64850,
                "close": 0.64870,
                "volume": 100.0,
                "source": "test",
            },
        )
        await _wait_for(lambda: len(trade_closed) >= 1, timeout=2.0)
        payload = trade_closed[0].payload
        assert payload["exit_reason"] == "sl_hit"
        assert payload["pnl_usd"] < 0

        await wg.stop()
        await publisher.close()
        await listener.close()


# ---------- Unknown instance ----------


@pytest.mark.asyncio
async def test_signal_for_unknown_instance_publishes_rejected(env) -> None:
    engines, costs = env
    async with _running_server():
        publisher = BusClient(name="t-pub6", url=_TEST_URL)
        await publisher.connect()
        listener = BusClient(name="t-listen6", url=_TEST_URL)
        await listener.connect()
        rejected: list[MessageEnvelope] = []

        async def on_rej(env_: MessageEnvelope) -> None:
            rejected.append(env_)

        await listener.subscribe("strategy.trade_rejected.**", on_rej)

        wg = PaperTraderWinglet(
            platform_engine=engines.platform,
            journals_engine=engines.journals,
            cost_model=costs,
            bus_url=_TEST_URL,
        )
        await wg.start()
        await asyncio.sleep(0.1)

        await publisher.publish(
            "strategy.signal.dummy.dummy.9999.does-not-exist.run1",
            {
                "instance_id": "dummy.9999.does-not-exist.run1",
                "instrument": "AUDUSD",
                "direction": "long",
                "lots": 0.01,
                "stop_price": 0.64900,
                "target_price": 0.65200,
                "ticket_id": 7777,
            },
        )
        await _wait_for(lambda: len(rejected) >= 1, timeout=2.0)
        assert rejected[0].payload["reason"] == "unknown_instance"
        assert rejected[0].payload["ticket_id"] == 7777

        await wg.stop()
        await publisher.close()
        await listener.close()


# ---------- State recovery ----------


@pytest.mark.asyncio
async def test_state_recovery_restores_open_trades_and_republishes(env) -> None:
    engines, costs = env
    # Pre-seed an open Trade in journals — simulating a winglet restart
    with Session(engines.journals) as session:
        session.add(
            Trade(
                trade_id="paper_recovered_1",
                instance_id="dummy.9999.paper_demo1.run1",
                account_id="paper_demo1",
                account_type="paper",
                magic=9999,
                instrument="AUDUSD",
                direction="long",
                entry_time=datetime(2026, 5, 13, 8, tzinfo=UTC),
                entry_price=0.65010,
                entry_size_lots=0.01,
                stop_price=0.64900,
                target_price=0.65200,
                risk_at_entry_usd=11.0,
                target_at_entry_usd=19.0,
                rr_at_entry=1.73,
                costs_usd=0.5,
                status="open",
            )
        )
        session.commit()

    async with _running_server():
        listener = BusClient(name="t-listen7", url=_TEST_URL)
        await listener.connect()
        opened: list[MessageEnvelope] = []

        async def on_open(env_: MessageEnvelope) -> None:
            opened.append(env_)

        await listener.subscribe("strategy.trade_opened.**", on_open)

        wg = PaperTraderWinglet(
            platform_engine=engines.platform,
            journals_engine=engines.journals,
            cost_model=costs,
            bus_url=_TEST_URL,
        )
        await wg.start()

        # State recovery should have rebuilt the instance + republished trade_opened
        await _wait_for(lambda: len(opened) >= 1, timeout=2.0)
        payload = opened[0].payload
        assert payload["instance_id"] == "dummy.9999.paper_demo1.run1"
        assert payload["trade_id"] == "paper_recovered_1"
        assert payload.get("recovered") is True

        st = wg.get_instance_state("dummy.9999.paper_demo1.run1")
        assert st is not None
        assert len(st.open_positions) == 1

        await wg.stop()
        await listener.close()


# ---------- Crisis ----------


@pytest.mark.asyncio
async def test_crisis_kill_all_closes_open_positions(env) -> None:
    engines, costs = env
    async with _running_server():
        publisher = BusClient(name="t-pub8", url=_TEST_URL)
        await publisher.connect()
        listener = BusClient(name="t-listen8", url=_TEST_URL)
        await listener.connect()
        closed: list[MessageEnvelope] = []

        async def on_close(env_: MessageEnvelope) -> None:
            closed.append(env_)

        await listener.subscribe("strategy.trade_closed.**", on_close)

        wg = PaperTraderWinglet(
            platform_engine=engines.platform,
            journals_engine=engines.journals,
            cost_model=costs,
            bus_url=_TEST_URL,
        )
        await wg.start()
        await asyncio.sleep(0.1)

        instance_id = "dummy.9999.paper_demo1.run1"
        await publisher.publish(
            f"strategy.spawn_completed.{instance_id}",
            {"instance_id": instance_id, "strategy_id": "dummy", "account_id": "paper_demo1"},
        )
        await _wait_for(lambda: wg.get_instance_state(instance_id) is not None, timeout=2.0)

        # Open a position
        await publisher.publish("candles.AUDUSD.M1", _bar_payload(close=0.65000, minute=0))
        await asyncio.sleep(0.1)
        await publisher.publish(
            "strategy.signal.dummy.dummy.9999.paper_demo1.run1",
            {
                "instance_id": instance_id,
                "instrument": "AUDUSD",
                "direction": "long",
                "lots": 0.01,
                "stop_price": 0.64900,
                "target_price": 0.65200,
            },
        )
        await asyncio.sleep(0.1)
        await publisher.publish(
            "candles.AUDUSD.M1", _bar_payload(close=0.65050, minute=1, open_=0.65010)
        )
        await _wait_for(
            lambda: len(wg.get_instance_state(instance_id).open_positions) >= 1, timeout=2.0
        )

        # Fire crisis.kill_all
        await publisher.publish("crisis.kill_all", {"source": "test", "user_id": 42})
        await _wait_for(lambda: len(closed) >= 1, timeout=2.0)
        assert closed[0].payload["exit_reason"] == "crisis_kill"

        st = wg.get_instance_state(instance_id)
        assert len(st.open_positions) == 0

        await wg.stop()
        await publisher.close()
        await listener.close()


# ---------- Gap-through fill ----------


@pytest.mark.asyncio
async def test_gap_through_sl_fills_at_bar_open(env) -> None:
    engines, costs = env
    async with _running_server():
        publisher = BusClient(name="t-pub9", url=_TEST_URL)
        await publisher.connect()
        listener = BusClient(name="t-listen9", url=_TEST_URL)
        await listener.connect()
        closed: list[MessageEnvelope] = []

        async def on_close(env_: MessageEnvelope) -> None:
            closed.append(env_)

        await listener.subscribe("strategy.trade_closed.**", on_close)

        wg = PaperTraderWinglet(
            platform_engine=engines.platform,
            journals_engine=engines.journals,
            cost_model=costs,
            bus_url=_TEST_URL,
        )
        await wg.start()
        await asyncio.sleep(0.1)

        instance_id = "dummy.9999.paper_demo1.run1"
        await publisher.publish(
            f"strategy.spawn_completed.{instance_id}",
            {"instance_id": instance_id, "strategy_id": "dummy", "account_id": "paper_demo1"},
        )
        await _wait_for(lambda: wg.get_instance_state(instance_id) is not None, timeout=2.0)

        await publisher.publish("candles.AUDUSD.M1", _bar_payload(close=0.65000, minute=0))
        await asyncio.sleep(0.1)
        await publisher.publish(
            "strategy.signal.dummy.dummy.9999.paper_demo1.run1",
            {
                "instance_id": instance_id,
                "instrument": "AUDUSD",
                "direction": "long",
                "lots": 0.01,
                "stop_price": 0.64900,
                "target_price": 0.65200,
            },
        )
        await asyncio.sleep(0.1)
        # Fill bar
        await publisher.publish(
            "candles.AUDUSD.M1", _bar_payload(close=0.65010, minute=1, open_=0.65005)
        )
        await asyncio.sleep(0.2)
        # Gap DOWN through SL — bar opens at 0.64800 (way below 0.64900 stop)
        await publisher.publish(
            "candles.AUDUSD.M1",
            {
                "symbol": "AUDUSD",
                "timeframe": "M1",
                "open_time_utc": datetime(2026, 5, 13, 9, 2, tzinfo=UTC).isoformat(),
                "open": 0.64800,
                "high": 0.64900,
                "low": 0.64750,
                "close": 0.64820,
                "volume": 100.0,
                "source": "test",
            },
        )
        await _wait_for(lambda: len(closed) >= 1, timeout=2.0)
        payload = closed[0].payload
        assert payload["exit_reason"] == "sl_hit"
        # Critical: exit at bar.open - slippage, NOT at stop_price
        # (worst-case gap-through fill per doctrine §17.7)
        assert payload["exit_price"] < 0.64900  # below stop_price = bar.open territory

        await wg.stop()
        await publisher.close()
        await listener.close()


# ---------- Multi-instance multiplexer ----------


@pytest.mark.asyncio
async def test_two_instances_share_winglet_independently(env) -> None:
    engines, costs = env
    # Add a second paper account for the second instance
    with Session(engines.platform) as s:
        s.add(
            Account(
                account_id="paper_demo2",
                broker="paper",
                account_type="paper",
                daily_dd_budget_pct=5.0,
            )
        )
        s.commit()

    async with _running_server():
        publisher = BusClient(name="t-pub10", url=_TEST_URL)
        await publisher.connect()

        wg = PaperTraderWinglet(
            platform_engine=engines.platform,
            journals_engine=engines.journals,
            cost_model=costs,
            bus_url=_TEST_URL,
        )
        await wg.start()
        await asyncio.sleep(0.1)

        for inst_suffix, account in (("run1", "paper_demo1"), ("run2", "paper_demo2")):
            inst_id = f"dummy.9999.{account}.{inst_suffix}"
            await publisher.publish(
                f"strategy.spawn_completed.{inst_id}",
                {"instance_id": inst_id, "strategy_id": "dummy", "account_id": account},
            )
        await _wait_for(
            lambda: (
                wg.get_instance_state("dummy.9999.paper_demo1.run1") is not None
                and wg.get_instance_state("dummy.9999.paper_demo2.run2") is not None
            ),
            timeout=2.0,
        )

        # Both instances should have independent state (separate balance)
        s1 = wg.get_instance_state("dummy.9999.paper_demo1.run1")
        s2 = wg.get_instance_state("dummy.9999.paper_demo2.run2")
        assert s1.balance == s2.balance == 10000.0
        assert s1 is not s2

        await wg.stop()
        await publisher.close()


# ---------- Idempotent registration ----------


@pytest.mark.asyncio
async def test_duplicate_spawn_completed_is_idempotent(env) -> None:
    engines, costs = env
    async with _running_server():
        publisher = BusClient(name="t-pub11", url=_TEST_URL)
        await publisher.connect()

        wg = PaperTraderWinglet(
            platform_engine=engines.platform,
            journals_engine=engines.journals,
            cost_model=costs,
            bus_url=_TEST_URL,
        )
        await wg.start()
        await asyncio.sleep(0.1)

        instance_id = "dummy.9999.paper_demo1.run1"
        for _ in range(3):
            await publisher.publish(
                f"strategy.spawn_completed.{instance_id}",
                {"instance_id": instance_id, "strategy_id": "dummy", "account_id": "paper_demo1"},
            )
        await _wait_for(lambda: wg.get_instance_state(instance_id) is not None, timeout=2.0)
        # Allow further messages to flow
        await asyncio.sleep(0.3)

        # Still exactly one instance state — idempotent
        st = wg.get_instance_state(instance_id)
        assert st.balance == 10000.0  # not multiplied or reset

        await wg.stop()
        await publisher.close()


# ---------- Online publishes via BaseWinglet ----------


@pytest.mark.asyncio
async def test_winglet_subscribes_expected_topics_at_start(env) -> None:
    engines, costs = env
    async with _running_server():
        publisher = BusClient(name="t-pub12", url=_TEST_URL)
        await publisher.connect()

        wg = PaperTraderWinglet(
            platform_engine=engines.platform,
            journals_engine=engines.journals,
            cost_model=costs,
            bus_url=_TEST_URL,
        )
        await wg.start()
        await asyncio.sleep(0.2)

        # Smoke: publish on each subscribed topic + verify no handler crash by
        # checking the winglet is still running after a brief delay.
        instance_id = "dummy.9999.paper_demo1.run1"
        await publisher.publish(
            f"strategy.spawn_completed.{instance_id}",
            {"instance_id": instance_id, "strategy_id": "dummy", "account_id": "paper_demo1"},
        )
        await asyncio.sleep(0.1)
        await publisher.publish("candles.AUDUSD.M1", _bar_payload(close=0.65000, minute=0))
        await publisher.publish("crisis.kill_all", {"source": "test"})
        # Allow a poll
        await asyncio.sleep(0.3)

        # Still healthy — the publisher_task should be alive
        assert wg._publisher_task is not None
        assert not wg._publisher_task.done()

        await wg.stop()
        await publisher.close()


# ---------- Lookback / windowing edge case ----------


@pytest.mark.asyncio
async def test_signal_for_same_bar_does_not_fill_same_bar(env) -> None:
    """Strict next-bar-open: a signal queued at bar N's close (or before)
    must wait for bar N+1's open. If bar N+1 hasn't arrived yet, no fill.
    """
    engines, costs = env
    async with _running_server():
        publisher = BusClient(name="t-pub13", url=_TEST_URL)
        await publisher.connect()
        listener = BusClient(name="t-listen13", url=_TEST_URL)
        await listener.connect()
        opened: list[MessageEnvelope] = []

        async def on_open(env_: MessageEnvelope) -> None:
            opened.append(env_)

        await listener.subscribe("strategy.trade_opened.**", on_open)

        wg = PaperTraderWinglet(
            platform_engine=engines.platform,
            journals_engine=engines.journals,
            cost_model=costs,
            bus_url=_TEST_URL,
        )
        await wg.start()
        await asyncio.sleep(0.1)

        instance_id = "dummy.9999.paper_demo1.run1"
        await publisher.publish(
            f"strategy.spawn_completed.{instance_id}",
            {"instance_id": instance_id, "strategy_id": "dummy", "account_id": "paper_demo1"},
        )
        await _wait_for(lambda: wg.get_instance_state(instance_id) is not None, timeout=2.0)

        # Establish bar 0
        await publisher.publish("candles.AUDUSD.M1", _bar_payload(close=0.65000, minute=0))
        await asyncio.sleep(0.1)
        # Signal queued after bar 0 close
        await publisher.publish(
            "strategy.signal.dummy.dummy.9999.paper_demo1.run1",
            {
                "instance_id": instance_id,
                "instrument": "AUDUSD",
                "direction": "long",
                "lots": 0.01,
                "stop_price": 0.64900,
                "target_price": 0.65200,
            },
        )
        await asyncio.sleep(0.3)
        # No new bar after signal → no fill
        assert len(opened) == 0
        st = wg.get_instance_state(instance_id)
        assert len(st.pending_orders) == 1
        assert len(st.open_positions) == 0

        await wg.stop()
        await publisher.close()
        await listener.close()


# ---------- Multi-instrument fill independence ----------


@pytest.mark.asyncio
async def test_pending_order_for_other_instrument_not_filled_by_unrelated_bar(env) -> None:
    """A pending AUDUSD order should NOT fill on an EURUSD candle."""
    engines, costs = env
    async with _running_server():
        publisher = BusClient(name="t-pub14", url=_TEST_URL)
        await publisher.connect()
        listener = BusClient(name="t-listen14", url=_TEST_URL)
        await listener.connect()
        opened: list[MessageEnvelope] = []

        async def on_open(env_: MessageEnvelope) -> None:
            opened.append(env_)

        await listener.subscribe("strategy.trade_opened.**", on_open)

        wg = PaperTraderWinglet(
            platform_engine=engines.platform,
            journals_engine=engines.journals,
            cost_model=costs,
            bus_url=_TEST_URL,
        )
        await wg.start()
        await asyncio.sleep(0.1)

        instance_id = "dummy.9999.paper_demo1.run1"
        await publisher.publish(
            f"strategy.spawn_completed.{instance_id}",
            {"instance_id": instance_id, "strategy_id": "dummy", "account_id": "paper_demo1"},
        )
        await _wait_for(lambda: wg.get_instance_state(instance_id) is not None, timeout=2.0)

        # Establish AUDUSD bar 0
        await publisher.publish(
            "candles.AUDUSD.M1", _bar_payload(symbol="AUDUSD", close=0.65000, minute=0)
        )
        await asyncio.sleep(0.05)
        # Queue AUDUSD order
        await publisher.publish(
            "strategy.signal.dummy.dummy.9999.paper_demo1.run1",
            {
                "instance_id": instance_id,
                "instrument": "AUDUSD",
                "direction": "long",
                "lots": 0.01,
                "stop_price": 0.64900,
                "target_price": 0.65200,
            },
        )
        await asyncio.sleep(0.05)
        # Push an EURUSD bar — must NOT fill the AUDUSD pending order
        await publisher.publish(
            "candles.EURUSD.M1",
            _bar_payload(symbol="EURUSD", close=1.0500, minute=1, open_=1.0490),
        )
        await asyncio.sleep(0.3)
        assert len(opened) == 0
        st = wg.get_instance_state(instance_id)
        assert len(st.pending_orders) == 1  # still pending

        # Now an AUDUSD bar → fills
        await publisher.publish(
            "candles.AUDUSD.M1",
            _bar_payload(symbol="AUDUSD", close=0.65050, minute=2, open_=0.65010),
        )
        await _wait_for(lambda: len(opened) >= 1, timeout=2.0)

        await wg.stop()
        await publisher.close()
        await listener.close()


# ---------- close_request next-bar-open symmetry (A6, 6e.2) ----------


@pytest.mark.asyncio
async def test_close_request_fills_at_next_bar_open(env) -> None:
    """A6: strategy.close_request queues, fills at next bar's open — NOT
    at the request-bar's close. Mirrors `strategy.signal` semantics for opens.
    """
    engines, costs = env
    async with _running_server():
        publisher = BusClient(name="t-pub-close", url=_TEST_URL)
        await publisher.connect()
        listener = BusClient(name="t-listen-close", url=_TEST_URL)
        await listener.connect()
        trade_closed: list[MessageEnvelope] = []

        await listener.subscribe(
            "strategy.trade_closed.**",
            lambda e: trade_closed.append(e),  # type: ignore[arg-type,misc]
        )

        wg = PaperTraderWinglet(
            platform_engine=engines.platform,
            journals_engine=engines.journals,
            cost_model=costs,
            bus_url=_TEST_URL,
        )
        await wg.start()
        await asyncio.sleep(0.1)

        instance_id = "dummy.9999.paper_demo1.run1"
        await publisher.publish(
            f"strategy.spawn_completed.{instance_id}",
            {"instance_id": instance_id, "strategy_id": "dummy", "account_id": "paper_demo1"},
        )
        await _wait_for(lambda: wg.get_instance_state(instance_id) is not None, timeout=2.0)

        # Bar 0 — open the position via the standard signal → next-bar-open flow
        await publisher.publish("candles.AUDUSD.M1", _bar_payload(close=0.65000, minute=0))
        await asyncio.sleep(0.05)
        await publisher.publish(
            "strategy.signal.dummy.dummy.9999.paper_demo1.run1",
            {
                "instance_id": instance_id,
                "instrument": "AUDUSD",
                "direction": "long",
                "lots": 0.01,
                "stop_price": 0.60000,  # far from market — won't SL/TP-trigger
                "target_price": 0.70000,
            },
        )
        await asyncio.sleep(0.1)
        # Bar 1 fills the open
        await publisher.publish(
            "candles.AUDUSD.M1", _bar_payload(close=0.65020, minute=1, open_=0.65010)
        )
        await _wait_for(
            lambda: len(wg.get_instance_state(instance_id).open_positions) == 1, timeout=2.0
        )
        st = wg.get_instance_state(instance_id)
        ticket = next(iter(st.open_positions.keys()))

        # close_request issued AT bar 1 — should queue, not fill on bar 1
        await publisher.publish(
            f"strategy.close_request.{instance_id}",
            {"instance_id": instance_id, "ticket": ticket, "reason": "manual_close"},
        )
        await asyncio.sleep(0.2)
        assert len(trade_closed) == 0
        st = wg.get_instance_state(instance_id)
        assert len(st.pending_closes) == 1
        assert len(st.open_positions) == 1  # still open

        # Idempotency: duplicate close_request for same ticket is a no-op
        await publisher.publish(
            f"strategy.close_request.{instance_id}",
            {"instance_id": instance_id, "ticket": ticket, "reason": "manual_close"},
        )
        await asyncio.sleep(0.1)
        st = wg.get_instance_state(instance_id)
        assert len(st.pending_closes) == 1  # still just one

        # Bar 2 — pending close fills at this bar's OPEN, not bar 1's close
        await publisher.publish(
            "candles.AUDUSD.M1", _bar_payload(close=0.65040, minute=2, open_=0.65025)
        )
        await _wait_for(lambda: len(trade_closed) >= 1, timeout=2.0)
        payload = trade_closed[0].payload
        assert payload["exit_reason"] == "manual_close"
        # Exit price = bar 2's open ± half-spread ± slippage. For a long close
        # (sells bid) the exit should sit just BELOW the mid, never at bar.close.
        assert payload["exit_price"] < 0.65025  # below the mid (long-close uses bid)
        assert payload["exit_price"] != 0.65020  # NOT bar 1's close

        st = wg.get_instance_state(instance_id)
        assert len(st.pending_closes) == 0
        assert len(st.open_positions) == 0

        # Trade row marked closed in journals.db
        with Session(engines.journals) as session:
            trade = session.query(Trade).first()
        assert trade.status == "closed"
        assert trade.exit_reason == "manual_close"

        await wg.stop()
        await publisher.close()
        await listener.close()


# Mark a helper imported above unused-suppress (mirrors winglet.py pattern)
_ = timedelta
