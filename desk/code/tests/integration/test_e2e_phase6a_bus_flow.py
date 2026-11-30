"""Phase 6a done criterium — cross-winglet bus flow.

Phase 6d.6 rewrite: replaces the old in-process flow (orchestrator hosting
PaperAccountHandle + GatedAccountHandle decorator) with the new bus-based
architecture introduced in 6d.4/6d.5:

  - OrchestratorWinglet routes candles + trade events to strategies
  - PaperTraderWinglet owns the fill engine + journal writes
  - BusAccountHandle is the thin client strategies use to publish signals

Flow under test:
  1. spawn instance via strategy.spawn_request (orchestrator builds
     BusAccountHandle, registers with strategy)
  2. drive candles on the bus → strategy.on_candle fires
  3. after 5 candles, dummy strategy fires a signal via place_order →
     BusAccountHandle publishes strategy.signal.<id>
  4. PaperTraderWinglet receives signal, fills at next bar open, writes
     Trade row, publishes strategy.trade_opened.<id>
  5. Orchestrator routes trade_opened → strategy.on_position_update →
     pending → open
  6. TP-hitting candle → PaperTrader publishes trade_closed → orchestrator
     routes → strategy advances open → None

The AccountStateProvider + PropDemoManager integration that the old test
had is now covered separately:
  - AccountStateProvider: tests/modules/account_state/test_provider.py
  - PropDemoManager bus cache: tests/modules/prop_demo_manager/test_winglet.py

A "paper account state on bus" integration (so ASP can poll
PaperTraderWinglet for live balance instead of an in-process handle) is
a Phase 6d.7 follow-up — tracked in SUGGESTIONS.md.
"""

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
from db.models import Account, Strategy, Trade
from modules.paper_trader import PaperTraderWinglet, load_default_costs
from modules.strategy_harness import TemplateLoader
from modules.strategy_harness.winglet import OrchestratorWinglet, SpawnConfig
from tests.helpers.db import make_prod_engines

_TEST_PORT = 28799
_TEST_URL = f"ws://127.0.0.1:{_TEST_PORT}"
REPO_ROOT = Path(__file__).resolve().parents[4]
DESK_ROOT = REPO_ROOT / "desk"
FIXTURE_ROOT = DESK_ROOT / "code" / "tests" / "fixtures" / "dummy_strategy"
DEFAULT_COSTS_PATH = DESK_ROOT / "paper" / "default_costs.json"


@contextlib.asynccontextmanager
async def _running_server() -> AsyncIterator[BusServer]:
    server = BusServer(host="127.0.0.1", port=_TEST_PORT)
    await server.start()
    try:
        yield server
    finally:
        await server.stop()


async def _wait_for(predicate, timeout: float = 5.0, interval: float = 0.05) -> None:
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        if predicate():
            return
        await asyncio.sleep(interval)
    raise AssertionError(f"predicate did not become true within {timeout}s")


def _bar_payload(close: float = 0.65000, minute: int = 0, open_: float | None = None) -> dict:
    o = close - 0.00005 if open_ is None else open_
    return {
        "symbol": "AUDUSD",
        "timeframe": "M1",
        "open_time_utc": datetime(2026, 5, 11, 9, minute, tzinfo=UTC).isoformat(),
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
    yield engines, tmp_path
    engines.dispose_all()


@pytest.mark.asyncio
async def test_phase6a_cross_winglet_signal_flow(env) -> None:
    """End-to-end bus flow with new architecture: spawn → candle → signal
    → paper fill → trade_closed, all via bus events.
    """
    engines, tmp_path = env
    costs = load_default_costs(DEFAULT_COSTS_PATH)

    async with _running_server():
        publisher = BusClient(name="e2e-pub", url=_TEST_URL)
        await publisher.connect()
        listener = BusClient(name="e2e-listen", url=_TEST_URL)
        await listener.connect()

        spawn_completed: list[MessageEnvelope] = []
        trade_opened: list[MessageEnvelope] = []
        trade_closed: list[MessageEnvelope] = []

        async def on_spawn(env_: MessageEnvelope) -> None:
            spawn_completed.append(env_)

        async def on_open(env_: MessageEnvelope) -> None:
            trade_opened.append(env_)

        async def on_close(env_: MessageEnvelope) -> None:
            trade_closed.append(env_)

        await listener.subscribe("strategy.spawn_completed.**", on_spawn)
        await listener.subscribe("strategy.trade_opened.**", on_open)
        await listener.subscribe("strategy.trade_closed.**", on_close)

        # Start the two winglets that together implement the paper flow.
        spawn_cfg = SpawnConfig(
            template_loader=TemplateLoader(),
            template_dirs={"dummy": FIXTURE_ROOT},
            instance_root=tmp_path / "instances",
            platform_engine=engines.platform,
            journals_engine=engines.journals,
            cost_model=costs,
            initial_balance=10000.0,
        )
        orch_wg = OrchestratorWinglet(
            bus_url=_TEST_URL,
            heartbeat_publish_interval_s=999.0,
            spawn_config=spawn_cfg,
        )
        await orch_wg.start()

        paper_wg = PaperTraderWinglet(
            platform_engine=engines.platform,
            journals_engine=engines.journals,
            cost_model=costs,
            initial_balance=10000.0,
            bus_url=_TEST_URL,
        )
        await paper_wg.start()
        await asyncio.sleep(0.15)

        # ---------- Spawn via bus ----------
        await publisher.publish(
            "strategy.spawn_request",
            {
                "strategy_id": "dummy",
                "account_id": "paper_demo1",
                "run_tag": "e2e",
                "auto_start": True,
                "correlation_id": "phase6a-1",
            },
        )
        await _wait_for(lambda: len(spawn_completed) >= 1, timeout=5.0)
        instance_id = spawn_completed[0].payload["instance_id"]
        assert orch_wg.orchestrator.has(instance_id)

        # Verify the PaperTraderWinglet registered the instance via the same
        # spawn_completed event (both winglets subscribe to it).
        await _wait_for(lambda: paper_wg.get_instance_state(instance_id) is not None, timeout=2.0)

        # ---------- Drive 5 candles → strategy signals on the 5th ----------
        for i in range(5):
            await publisher.publish("candles.AUDUSD.M1", _bar_payload(close=0.65000, minute=i))

        # Wait for strategy to enter pending state (signal published)
        await _wait_for(
            lambda: orch_wg.orchestrator.get(instance_id).strategy.state.get("pending") is True,
            timeout=3.0,
        )

        # ---------- Next bar fills the pending order ----------
        await publisher.publish(
            "candles.AUDUSD.M1", _bar_payload(close=0.65050, minute=5, open_=0.65010)
        )
        await _wait_for(lambda: len(trade_opened) >= 1, timeout=3.0)
        # Strategy state advanced: pending → open
        await _wait_for(
            lambda: (
                orch_wg.orchestrator.get(instance_id).strategy.state.get("open_ticket") is not None
            ),
            timeout=2.0,
        )

        # Trade row written to journals
        with Session(engines.journals) as s:
            trades = s.query(Trade).all()
        assert len(trades) == 1
        assert trades[0].status == "open"
        assert trades[0].account_type == "paper"

        # ---------- Gap up → TP hit on next candle ----------
        await publisher.publish(
            "candles.AUDUSD.M1",
            {
                "symbol": "AUDUSD",
                "timeframe": "M1",
                "open_time_utc": datetime(2026, 5, 11, 9, 6, tzinfo=UTC).isoformat(),
                "open": 0.65300,
                "high": 0.65400,
                "low": 0.65250,
                "close": 0.65350,
                "volume": 100.0,
                "source": "test",
            },
        )
        await _wait_for(lambda: len(trade_closed) >= 1, timeout=3.0)
        assert trade_closed[0].payload["exit_reason"] == "tp_hit"

        # Strategy advanced: open → None (closed)
        await _wait_for(
            lambda: orch_wg.orchestrator.get(instance_id).strategy.state.get("open_ticket") is None,
            timeout=2.0,
        )

        # Trade row marked closed
        with Session(engines.journals) as s:
            trades = s.query(Trade).all()
        assert len(trades) == 1
        assert trades[0].status == "closed"
        assert trades[0].exit_reason == "tp_hit"

        await paper_wg.stop()
        await orch_wg.stop()
        await publisher.close()
        await listener.close()
