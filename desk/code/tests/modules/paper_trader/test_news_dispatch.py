"""PaperTraderWinglet news event auto-close + cancel pending tests (P1)."""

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
from db.models import Account, Strategy
from modules.paper_trader import PaperTraderWinglet, load_default_costs
from tests.helpers.db import make_prod_engines

_TEST_PORT = 28818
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


def _bar_payload(*, symbol: str, minute: int, open_: float, close: float) -> dict:
    return {
        "symbol": symbol,
        "timeframe": "M1",
        "open_time_utc": datetime(2026, 5, 18, 10, minute, tzinfo=UTC).isoformat(),
        "open": open_,
        "high": max(open_, close) + 0.0001,
        "low": min(open_, close) - 0.0001,
        "close": close,
        "volume": 100.0,
        "source": "test",
    }


def _news_payload(currencies: list[str], event_id: str = "evt_123") -> dict:
    now = datetime.now(tz=UTC)
    return {
        "event_id": event_id,
        "event_name": "Test Event",
        "impact": "high",
        "currencies": currencies,
        "scheduled_at": (now + timedelta(minutes=70)).isoformat(),
        "restriction_window_start": now.isoformat(),
        "restriction_window_end": (now + timedelta(minutes=100)).isoformat(),
        "is_restricted": True,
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


async def _open_position(
    *, publisher: BusClient, wg: PaperTraderWinglet, instance_id: str, instrument: str = "AUDUSD"
) -> int:
    """Helper: register instance, open position, return ticket_id."""
    await publisher.publish(
        f"strategy.spawn_completed.{instance_id}",
        {"instance_id": instance_id, "strategy_id": "dummy", "account_id": "paper_demo1"},
    )
    await _wait_for(lambda: wg.get_instance_state(instance_id) is not None, timeout=2.0)
    # Setup + signal
    await publisher.publish(
        f"candles.{instrument}.M1",
        _bar_payload(symbol=instrument, minute=0, open_=0.65000, close=0.65000),
    )
    await asyncio.sleep(0.05)
    await publisher.publish(
        f"strategy.signal.dummy.{instance_id}",
        {
            "instance_id": instance_id,
            "instrument": instrument,
            "direction": "long",
            "lots": 0.01,
            "stop_price": 0.60000,
            "target_price": 0.70000,
        },
    )
    await asyncio.sleep(0.05)
    # Fill bar
    await publisher.publish(
        f"candles.{instrument}.M1",
        _bar_payload(symbol=instrument, minute=1, open_=0.65010, close=0.65015),
    )
    await _wait_for(
        lambda: len(wg.get_instance_state(instance_id).open_positions) == 1, timeout=2.0
    )
    st = wg.get_instance_state(instance_id)
    return next(iter(st.open_positions.keys()))


@pytest.mark.asyncio
async def test_news_force_closes_affected_position(env) -> None:
    """USD news event → AUDUSD position force-closes with reason='news_force_close'."""
    engines, costs = env
    async with _running_server():
        publisher = BusClient(name="t-news-1", url=_TEST_URL)
        await publisher.connect()
        listener = BusClient(name="t-news-1-lis", url=_TEST_URL)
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
        await _open_position(
            publisher=publisher, wg=wg, instance_id=instance_id, instrument="AUDUSD"
        )

        # Fire USD news event — AUDUSD contains "USD" → should force-close
        await publisher.publish(
            "news.event_imminent.evt_123", _news_payload(["USD"], event_id="evt_123")
        )
        await _wait_for(lambda: len(closes) >= 1, timeout=2.0)

        payload = closes[0].payload
        assert payload["exit_reason"] == "news_force_close"
        assert payload["instance_id"] == instance_id

        await wg.stop()
        await publisher.close()
        await listener.close()


@pytest.mark.asyncio
async def test_news_does_not_affect_unrelated_instrument(env) -> None:
    """JPY news event → AUDUSD position UNAFFECTED."""
    engines, costs = env
    async with _running_server():
        publisher = BusClient(name="t-news-2", url=_TEST_URL)
        await publisher.connect()
        listener = BusClient(name="t-news-2-lis", url=_TEST_URL)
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
        await _open_position(
            publisher=publisher, wg=wg, instance_id=instance_id, instrument="AUDUSD"
        )

        # JPY news — AUDUSD does NOT contain "JPY" → no action
        await publisher.publish(
            "news.event_imminent.evt_456", _news_payload(["JPY"], event_id="evt_456")
        )
        await asyncio.sleep(0.3)

        st = wg.get_instance_state(instance_id)
        assert len(st.open_positions) == 1  # still open
        assert len(closes) == 0

        await wg.stop()
        await publisher.close()
        await listener.close()


@pytest.mark.asyncio
async def test_news_cancels_pending_orders(env) -> None:
    """USD news event → pending AUDUSD order rejected with reason='news_cancelled'."""
    engines, costs = env
    async with _running_server():
        publisher = BusClient(name="t-news-3", url=_TEST_URL)
        await publisher.connect()
        listener = BusClient(name="t-news-3-lis", url=_TEST_URL)
        await listener.connect()
        rejections: list[MessageEnvelope] = []

        async def on_reject(env_: MessageEnvelope) -> None:
            rejections.append(env_)

        await listener.subscribe("strategy.trade_rejected.**", on_reject)

        wg = PaperTraderWinglet(
            platform_engine=engines.platform,
            journals_engine=engines.journals,
            cost_model=costs,
            bus_url=_TEST_URL,
        )
        await wg.start()
        await asyncio.sleep(0.1)

        instance_id = "dummy.9999.paper_demo1.run1"
        # Register
        await publisher.publish(
            f"strategy.spawn_completed.{instance_id}",
            {"instance_id": instance_id, "strategy_id": "dummy", "account_id": "paper_demo1"},
        )
        await _wait_for(lambda: wg.get_instance_state(instance_id) is not None, timeout=2.0)

        # Setup market data + signal (but DON'T provide next bar — so order
        # stays pending — fill happens at next bar's open which we won't send)
        await publisher.publish(
            "candles.AUDUSD.M1",
            _bar_payload(symbol="AUDUSD", minute=0, open_=0.65000, close=0.65000),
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
        await asyncio.sleep(0.1)

        # Verify pending exists
        st = wg.get_instance_state(instance_id)
        assert len(st.pending_orders) == 1

        # Fire USD news — pending should be cancelled
        await publisher.publish(
            "news.event_imminent.evt_789", _news_payload(["USD"], event_id="evt_789")
        )
        await _wait_for(lambda: len(rejections) >= 1, timeout=2.0)

        payload = rejections[0].payload
        assert payload["reason"] == "news_cancelled"
        st = wg.get_instance_state(instance_id)
        assert len(st.pending_orders) == 0

        await wg.stop()
        await publisher.close()
        await listener.close()
