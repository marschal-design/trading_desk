"""OrchestratorWinglet tests against real bus server.

Phase 6d.6: rewritten for the post-6d.5 architecture. Orchestrator no
longer owns the fill engine — it only routes:
  - candles.<instr>.<tf>          → strategy.on_candle
  - strategy.trade_opened.<id>    → strategy.on_position_update(FillEvent)
                                    + BusAccountHandle._apply_fill (cache)
  - strategy.trade_closed.<id>    → strategy.on_position_update(CloseEvent)
                                    + BusAccountHandle._apply_close (cache)
  - strategy.trade_rejected.<id>  → strategy.on_position_update(RejectedSignal)
  - crisis.*                      → strategy.on_crisis

PaperTraderWinglet integration tests live in tests/modules/paper_trader/.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import sys
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from bus.client import BusClient
from bus.server import BusServer
from db.base import PlatformBase, create_engine_for_db
from db.models import Account, Strategy
from modules.strategy_harness import (
    Direction,
    TemplateLoader,
    spawn_instance,
)
from modules.strategy_harness.winglet import OrchestratorWinglet

_TEST_PORT = 28795
_TEST_URL = f"ws://127.0.0.1:{_TEST_PORT}"
REPO_ROOT = Path(__file__).resolve().parents[5]
FIXTURE_ROOT = REPO_ROOT / "desk" / "code" / "tests" / "fixtures" / "dummy_strategy"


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


def _bar_payload(close: float = 0.65000, minute: int = 0) -> dict:
    return {
        "symbol": "AUDUSD",
        "timeframe": "M1",
        "open_time_utc": datetime(2026, 5, 11, 9, minute, tzinfo=UTC).isoformat(),
        "open": close - 0.00005,
        "high": close + 0.00010,
        "low": close - 0.00010,
        "close": close,
        "volume": 100.0,
        "source": "test",
    }


@pytest.fixture
def platform_engine(tmp_path: Path):
    engine = create_engine_for_db(tmp_path / "platform.db")
    PlatformBase.metadata.create_all(engine)
    with Session(engine) as s:
        s.add(
            Strategy(
                strategy_id="dummy",
                name="dummy",
                magic_base=9999,
                template_path=str(FIXTURE_ROOT),
                template_version="0.2.0",
                interface_version=2,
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
    yield engine
    engine.dispose()


def _build_instance(tmp_path: Path, platform_engine):
    """Spawn an instance + return (SpawnedInstance, DummyStrategy class instance).

    Phase 6d.6: no more PaperAccountHandle creation here — the handle is
    built by the OrchestratorWinglet's build_account_handle helper at
    register_instance time.
    """
    loaded = TemplateLoader().load(FIXTURE_ROOT)
    spawned = spawn_instance(
        loaded_template=loaded,
        instance_root=tmp_path / "instances",
        account_id="paper_demo1",
        run_tag="run1",
        engine=platform_engine,
    )
    unique = f"_orch_test_{spawned.instance_id.replace('.', '_')}"
    spec = importlib.util.spec_from_file_location(unique, spawned.instance_path / "strategy.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[unique] = mod
    spec.loader.exec_module(mod)
    strategy = mod.DummyStrategy(instance_path=spawned.instance_path)
    return spawned, strategy


# ---------- Candle dispatch ----------


@pytest.mark.asyncio
async def test_winglet_dispatches_candle_to_strategy_on_candle(
    tmp_path: Path, platform_engine
) -> None:
    """A candle published on the bus reaches strategy.on_candle.

    Verified by observing the dummy strategy's candles_seen counter.
    """
    async with _running_server():
        publisher = BusClient(name="t-pub", url=_TEST_URL)
        await publisher.connect()

        spawned, strategy = _build_instance(tmp_path, platform_engine)
        wg = OrchestratorWinglet(bus_url=_TEST_URL, heartbeat_publish_interval_s=999.0)
        await wg.start()

        # Build a v2 BusAccountHandle through the winglet helper.
        handle = wg.build_account_handle(
            instance_id=spawned.instance_id,
            account_id="paper_demo1",
            strategy_id="dummy",
        )
        wg.register_instance(
            instance_id=spawned.instance_id,
            strategy=strategy,
            account_handle=handle,
            state_path=spawned.instance_path / "state.json",
            instruments=["AUDUSD"],
        )
        await asyncio.sleep(0.1)

        await publisher.publish("candles.AUDUSD.M1", _bar_payload(close=0.65000, minute=0))
        await _wait_for(lambda: strategy.state.get("candles_seen", 0) >= 1, timeout=2.0)
        assert strategy.state["candles_seen"] == 1

        # Driving 4 more bars — on the 5th, dummy fires a signal (no broker is
        # running, so the signal is published on the bus but no fill comes
        # back). Strategy goes into "pending" state.
        for i in range(1, 5):
            await publisher.publish("candles.AUDUSD.M1", _bar_payload(close=0.65000, minute=i))
        await _wait_for(lambda: strategy.state["candles_seen"] >= 5, timeout=3.0)
        assert (
            strategy.state.get("pending") is True
            or strategy.state.get("pending_ticket") is not None
        )

        await wg.stop()
        await publisher.close()


# ---------- account.state → handle balance routing (Phase 10 #15) ----------


@pytest.mark.asyncio
async def test_winglet_routes_account_state_to_handle_balance(
    tmp_path: Path, platform_engine
) -> None:
    """account.state.<id> on the bus updates the matching handle's cached balance
    (so the RiskGovernor sizes off the real balance, not the seed)."""
    async with _running_server():
        publisher = BusClient(name="t-pub-as", url=_TEST_URL)
        await publisher.connect()

        spawned, strategy = _build_instance(tmp_path, platform_engine)
        wg = OrchestratorWinglet(bus_url=_TEST_URL, heartbeat_publish_interval_s=999.0)
        await wg.start()
        handle = wg.build_account_handle(
            instance_id=spawned.instance_id,
            account_id="paper_demo1",
            strategy_id="dummy",
            initial_balance=10_000.0,
        )
        wg.register_instance(
            instance_id=spawned.instance_id,
            strategy=strategy,
            account_handle=handle,
            state_path=spawned.instance_path / "state.json",
            instruments=["AUDUSD"],
        )
        await asyncio.sleep(0.1)
        # Before any snapshot: seed balance, not "real".
        assert handle.get_account_state().balance == 10_000.0
        assert handle._has_real_account_state is False

        await publisher.publish(
            "account.state.paper_demo1",
            {
                "account_id": "paper_demo1",
                "balance": 98_765.0,
                "equity": 99_000.0,
                "open_positions": [],
            },
        )
        await _wait_for(lambda: handle._has_real_account_state, timeout=2.0)
        assert handle.get_account_state().balance == 98_765.0
        # A snapshot for a DIFFERENT account must not touch this handle.
        await publisher.publish(
            "account.state.ic_demo_9",
            {"account_id": "ic_demo_9", "balance": 1.0, "equity": 1.0, "open_positions": []},
        )
        await asyncio.sleep(0.2)
        assert handle.get_account_state().balance == 98_765.0

        await wg.stop()
        await publisher.close()


# ---------- Trade event routing ----------


@pytest.mark.asyncio
async def test_winglet_routes_trade_opened_to_strategy_on_position_update(
    tmp_path: Path, platform_engine
) -> None:
    """Bus event strategy.trade_opened.<id> → strategy.on_position_update(FillEvent)."""
    async with _running_server():
        publisher = BusClient(name="t-pub2", url=_TEST_URL)
        await publisher.connect()

        spawned, strategy = _build_instance(tmp_path, platform_engine)
        wg = OrchestratorWinglet(bus_url=_TEST_URL, heartbeat_publish_interval_s=999.0)
        await wg.start()
        handle = wg.build_account_handle(
            instance_id=spawned.instance_id,
            account_id="paper_demo1",
            strategy_id="dummy",
        )
        wg.register_instance(
            instance_id=spawned.instance_id,
            strategy=strategy,
            account_handle=handle,
            state_path=spawned.instance_path / "state.json",
            instruments=["AUDUSD"],
        )
        await asyncio.sleep(0.1)

        # Drive 5 candles so the strategy submits a signal (pending state)
        for i in range(5):
            await publisher.publish("candles.AUDUSD.M1", _bar_payload(close=0.65000, minute=i))
        await _wait_for(
            lambda: (
                strategy.state.get("pending") is True
                or strategy.state.get("pending_ticket") is not None
            ),
            timeout=3.0,
        )
        ticket_id = strategy.state.get("pending_ticket") or 1000

        # Publish a synthetic strategy.trade_opened (simulates PaperTraderWinglet)
        await publisher.publish(
            f"strategy.trade_opened.{spawned.instance_id}",
            {
                "instance_id": spawned.instance_id,
                "ticket_id": ticket_id,
                "trade_id": f"t_{ticket_id}",
                "instrument": "AUDUSD",
                "direction": "long",
                "lots": 0.01,
                "fill_price": 0.65010,
                "fill_time": datetime(2026, 5, 11, 9, 5, tzinfo=UTC).isoformat(),
                "stop_price": 0.64900,
                "target_price": 0.65200,
                "risk_at_entry_usd": 11.0,
                "target_at_entry_usd": 19.0,
                "rr_at_entry": 1.73,
                "commission_usd": 0.5,
                "slippage_pips": 0.1,
            },
        )

        # Strategy state should advance: pending → open
        await _wait_for(lambda: strategy.state.get("open_ticket") == ticket_id, timeout=2.0)

        # BusAccountHandle cache should also reflect the new position
        positions = handle.get_open_positions()
        assert len(positions) == 1
        assert positions[0].ticket == ticket_id

        await wg.stop()
        await publisher.close()


@pytest.mark.asyncio
async def test_winglet_routes_trade_closed_to_strategy_on_position_update(
    tmp_path: Path, platform_engine
) -> None:
    """Bus event strategy.trade_closed.<id> → strategy.on_position_update(CloseEvent)
    + position cleared from BusAccountHandle cache.
    """
    async with _running_server():
        publisher = BusClient(name="t-pub3", url=_TEST_URL)
        await publisher.connect()

        spawned, strategy = _build_instance(tmp_path, platform_engine)
        wg = OrchestratorWinglet(bus_url=_TEST_URL, heartbeat_publish_interval_s=999.0)
        await wg.start()
        handle = wg.build_account_handle(
            instance_id=spawned.instance_id,
            account_id="paper_demo1",
            strategy_id="dummy",
        )
        wg.register_instance(
            instance_id=spawned.instance_id,
            strategy=strategy,
            account_handle=handle,
            state_path=spawned.instance_path / "state.json",
            instruments=["AUDUSD"],
        )
        await asyncio.sleep(0.1)

        # Drive to pending + simulate fill
        for i in range(5):
            await publisher.publish("candles.AUDUSD.M1", _bar_payload(close=0.65000, minute=i))
        await _wait_for(lambda: strategy.state.get("pending") is True, timeout=3.0)
        ticket_id = strategy.state.get("pending_ticket") or 1000

        await publisher.publish(
            f"strategy.trade_opened.{spawned.instance_id}",
            {
                "instance_id": spawned.instance_id,
                "ticket_id": ticket_id,
                "trade_id": f"t_{ticket_id}",
                "instrument": "AUDUSD",
                "direction": "long",
                "lots": 0.01,
                "fill_price": 0.65010,
                "fill_time": datetime(2026, 5, 11, 9, 5, tzinfo=UTC).isoformat(),
                "stop_price": 0.64900,
                "target_price": 0.65200,
                "risk_at_entry_usd": 11.0,
                "target_at_entry_usd": 19.0,
                "rr_at_entry": 1.73,
                "commission_usd": 0.5,
                "slippage_pips": 0.1,
            },
        )
        await _wait_for(lambda: strategy.state.get("open_ticket") == ticket_id, timeout=2.0)

        # Now publish trade_closed
        await publisher.publish(
            f"strategy.trade_closed.{spawned.instance_id}",
            {
                "instance_id": spawned.instance_id,
                "ticket_id": ticket_id,
                "trade_id": f"t_{ticket_id}",
                "instrument": "AUDUSD",
                "exit_price": 0.65200,
                "exit_time": datetime(2026, 5, 11, 9, 10, tzinfo=UTC).isoformat(),
                "exit_reason": "tp_hit",
                "r_multiple": 1.73,
                "pnl_usd": 19.0,
            },
        )
        await _wait_for(lambda: strategy.state.get("open_ticket") is None, timeout=2.0)
        assert strategy.state["last_action"] == "closed_tp_hit"

        # Cache cleared
        assert handle.get_open_positions() == []

        await wg.stop()
        await publisher.close()


# ---------- Crisis propagation ----------


@pytest.mark.asyncio
async def test_winglet_propagates_crisis_to_strategies(tmp_path: Path, platform_engine) -> None:
    """crisis.kill_all on bus → strategy.on_crisis("kill_all") on each instance."""
    async with _running_server():
        publisher = BusClient(name="t-pub4", url=_TEST_URL)
        await publisher.connect()

        spawned, strategy = _build_instance(tmp_path, platform_engine)
        wg = OrchestratorWinglet(bus_url=_TEST_URL, heartbeat_publish_interval_s=999.0)
        await wg.start()
        handle = wg.build_account_handle(
            instance_id=spawned.instance_id,
            account_id="paper_demo1",
            strategy_id="dummy",
        )
        wg.register_instance(
            instance_id=spawned.instance_id,
            strategy=strategy,
            account_handle=handle,
            state_path=spawned.instance_path / "state.json",
            instruments=["AUDUSD"],
        )
        await asyncio.sleep(0.1)

        # Crisis with no open positions — strategy state goes to "killed" via on_crisis
        await publisher.publish("crisis.kill_all", {"source": "test"})
        await _wait_for(lambda: strategy.state.get("last_action") == "killed", timeout=2.0)

        await wg.stop()
        await publisher.close()


# Silence unused-import linter for Direction (re-exported for clarity in topic
# payloads even though not directly referenced here).
_ = Direction
