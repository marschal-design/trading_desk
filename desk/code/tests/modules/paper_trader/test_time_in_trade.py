"""PaperTraderWinglet time-in-trade enforcement tests (Phase 7c P3)."""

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
from tests.helpers.db import make_prod_engines

_TEST_PORT = 28815
_TEST_URL = f"ws://127.0.0.1:{_TEST_PORT}"
REPO_ROOT = Path(__file__).resolve().parents[5]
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
    *,
    symbol: str = "AUDUSD",
    minute: int,
    open_: float,
    close: float,
    high: float | None = None,
    low: float | None = None,
) -> dict:
    return {
        "symbol": symbol,
        "timeframe": "M1",
        "open_time_utc": datetime(2026, 5, 18, 10, minute, tzinfo=UTC).isoformat(),
        "open": open_,
        "high": max(open_, close) + 0.0001 if high is None else high,
        "low": min(open_, close) - 0.0001 if low is None else low,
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
    costs = load_default_costs(DEFAULT_COSTS_PATH)
    yield engines, costs
    engines.dispose_all()


@pytest.mark.asyncio
async def test_max_bars_in_trade_force_closes_after_limit(env) -> None:
    """Order with max_bars_in_trade=3 should auto-close at bar 3 after fill."""
    engines, costs = env
    async with _running_server():
        publisher = BusClient(name="t-tit-pub", url=_TEST_URL)
        await publisher.connect()
        listener = BusClient(name="t-tit-lis", url=_TEST_URL)
        await listener.connect()
        closes: list[MessageEnvelope] = []

        async def on_close(env_: MessageEnvelope) -> None:
            closes.append(env_)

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

        # Bar 0 — pre-signal
        await publisher.publish(
            "candles.AUDUSD.M1", _bar_payload(minute=0, open_=0.65000, close=0.65000)
        )
        await asyncio.sleep(0.05)

        # Signal with max_bars_in_trade=3 + wide SL/TP so no SL/TP hits
        await publisher.publish(
            f"strategy.signal.dummy.{instance_id}",
            {
                "instance_id": instance_id,
                "strategy_id": "dummy",
                "ticket_id": 0,  # paper-trader assigns its own
                "instrument": "AUDUSD",
                "direction": "long",
                "lots": 0.01,
                "stop_price": 0.60000,  # well below
                "target_price": 0.70000,  # well above
                "max_bars_in_trade": 3,
            },
        )
        await asyncio.sleep(0.05)

        # Bar 1 — fill happens here
        await publisher.publish(
            "candles.AUDUSD.M1", _bar_payload(minute=1, open_=0.65010, close=0.65015)
        )
        await _wait_for(
            lambda: len(wg.get_instance_state(instance_id).open_positions) == 1,
            timeout=2.0,
        )

        # Bar 2: counter 1
        await publisher.publish(
            "candles.AUDUSD.M1", _bar_payload(minute=2, open_=0.65020, close=0.65015)
        )
        await asyncio.sleep(0.05)
        # Bar 3: counter 2
        await publisher.publish(
            "candles.AUDUSD.M1", _bar_payload(minute=3, open_=0.65020, close=0.65015)
        )
        await asyncio.sleep(0.05)
        # Bar 4: counter 3 → force-close
        await publisher.publish(
            "candles.AUDUSD.M1", _bar_payload(minute=4, open_=0.65020, close=0.65015)
        )
        await _wait_for(lambda: len(closes) >= 1, timeout=2.0)

        payload = closes[0].payload
        assert payload["exit_reason"] == "time_stop"
        assert payload["instance_id"] == instance_id

        await wg.stop()
        await publisher.close()
        await listener.close()


@pytest.mark.asyncio
async def test_no_max_bars_means_no_time_stop(env) -> None:
    """Order without max_bars_in_trade should NOT auto-close (backwards compat)."""
    engines, costs = env
    async with _running_server():
        publisher = BusClient(name="t-noTIT-pub", url=_TEST_URL)
        await publisher.connect()
        listener = BusClient(name="t-noTIT-lis", url=_TEST_URL)
        await listener.connect()
        closes: list[MessageEnvelope] = []

        async def on_close(env_: MessageEnvelope) -> None:
            closes.append(env_)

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

        # Setup + signal (no max_bars_in_trade)
        await publisher.publish(
            "candles.AUDUSD.M1", _bar_payload(minute=0, open_=0.65000, close=0.65000)
        )
        await asyncio.sleep(0.05)
        await publisher.publish(
            f"strategy.signal.dummy.{instance_id}",
            {
                "instance_id": instance_id,
                "instrument": "AUDUSD",
                "direction": "long",
                "lots": 0.01,
                "stop_price": 0.60000,
                "target_price": 0.70000,
            },
        )
        await asyncio.sleep(0.05)
        # Fill bar + several more bars — none should trigger close
        for minute in range(1, 8):
            await publisher.publish(
                "candles.AUDUSD.M1", _bar_payload(minute=minute, open_=0.65010, close=0.65015)
            )
            await asyncio.sleep(0.03)

        # Position still open
        st = wg.get_instance_state(instance_id)
        assert len(st.open_positions) == 1
        assert len(closes) == 0

        await wg.stop()
        await publisher.close()
        await listener.close()
