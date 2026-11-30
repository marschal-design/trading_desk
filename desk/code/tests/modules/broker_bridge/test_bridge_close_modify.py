"""BrokerBridgeWinglet close/modify/cancel tests (Phase 9.E step 6)."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator

import pytest

from bus.client import BusClient
from bus.message import MessageEnvelope
from bus.server import BusServer
from modules.broker_bridge import BrokerBridgeWinglet, MockBrokerClient

from .conftest import collector

_TEST_PORT = 28819
_TEST_URL = f"ws://127.0.0.1:{_TEST_PORT}"
_IID = "v2-btc-simpel.18001.ic_demo_5.v10"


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
    raise AssertionError("predicate not true in time")


async def _open_one(pub, wg, broker_price=65000.0) -> int:
    """Arm + open one position; return its broker ticket."""
    await pub.publish(
        f"strategy.spawn_completed.{_IID}",
        {
            "instance_id": _IID,
            "strategy_id": "s",
            "account_id": "ic_demo_5",
            "account_type": "demo",
            "magic": 18001001,
        },
    )
    await _wait_for(lambda: wg.arming.is_armed(_IID))
    await pub.publish(
        f"strategy.signal.s.{_IID}",
        {
            "instance_id": _IID,
            "instrument": "BTCUSD",
            "direction": "long",
            "lots": 1.0,
            "stop_price": 64000.0,
            "target_price": 67000.0,
            "ticket_id": 1000,
            "magic": 18001001,
        },
    )
    await _wait_for(lambda: len(wg._open) >= 1)
    return next(iter(wg._open))


@pytest.mark.asyncio
async def test_full_close_publishes_trade_closed() -> None:
    broker = MockBrokerClient(account_id="ic_demo_5", prices={"BTCUSD": 65000.0})
    async with _running_server():
        pub = BusClient(name="p", url=_TEST_URL)
        await pub.connect()
        listener = BusClient(name="l", url=_TEST_URL)
        await listener.connect()
        closed: list[MessageEnvelope] = []
        await listener.subscribe("strategy.trade_closed.**", collector(closed))
        wg = BrokerBridgeWinglet(account_id="ic_demo_5", broker=broker, bus_url=_TEST_URL)
        await wg.start()
        await asyncio.sleep(0.1)
        ticket = await _open_one(pub, wg)

        await pub.publish(
            f"strategy.close_request.{_IID}",
            {"instance_id": _IID, "ticket": ticket, "reason": "tp_hit"},
        )
        await _wait_for(lambda: len(closed) >= 1)
        assert closed[0].payload["exit_reason"] == "tp_hit"
        assert ticket not in wg._open
        assert broker.positions_get() == []  # broker really closed it
        await wg.stop()
        await pub.close()
        await listener.close()


@pytest.mark.asyncio
async def test_close_forwards_real_pnl_commission_and_r() -> None:
    """9.G.1 + 9.H: real commission (open), realized PnL + R (close) reach the events.

    Risk-at-entry is COMPUTED from the actual fill + stop (entry 65000, stop 64000,
    1 lot → risk 1000), not taken from the signal. R is relative to that fixed risk.
    """
    broker = MockBrokerClient(
        account_id="ic_demo_5", prices={"BTCUSD": 65000.0}, commission_per_order=-3.0
    )
    async with _running_server():
        pub = BusClient(name="pe", url=_TEST_URL)
        await pub.connect()
        listener = BusClient(name="le", url=_TEST_URL)
        await listener.connect()
        opened: list[MessageEnvelope] = []
        closed: list[MessageEnvelope] = []
        await listener.subscribe("strategy.trade_opened.**", collector(opened))
        await listener.subscribe("strategy.trade_closed.**", collector(closed))
        wg = BrokerBridgeWinglet(account_id="ic_demo_5", broker=broker, bus_url=_TEST_URL)
        await wg.start()
        await asyncio.sleep(0.1)

        # Open with an explicit risk-at-entry so R is well-defined.
        await pub.publish(
            f"strategy.spawn_completed.{_IID}",
            {
                "instance_id": _IID,
                "strategy_id": "s",
                "account_id": "ic_demo_5",
                "account_type": "demo",
                "magic": 18001001,
            },
        )
        await _wait_for(lambda: wg.arming.is_armed(_IID))
        await pub.publish(
            f"strategy.signal.s.{_IID}",
            {
                "instance_id": _IID,
                "instrument": "BTCUSD",
                "direction": "long",
                "lots": 1.0,
                "stop_price": 64000.0,
                "target_price": 67000.0,
                "ticket_id": 1000,
                "magic": 18001001,
            },
        )
        await _wait_for(lambda: len(opened) >= 1)
        assert opened[0].payload["commission_usd"] == -3.0  # real entry commission
        # risk computed from fill (65000) + stop (64000) × 1 lot = 1000
        assert abs(opened[0].payload["risk_at_entry_usd"] - 1000.0) < 1e-9

        ticket = next(iter(wg._open))
        # Price moves up 500 → a 1.0-lot long realizes +500 (mock: no multiplier).
        broker._prices["BTCUSD"] = 65500.0
        await pub.publish(
            f"strategy.close_request.{_IID}",
            {"instance_id": _IID, "ticket": ticket, "reason": "tp_hit"},
        )
        await _wait_for(lambda: len(closed) >= 1)
        c = closed[0].payload
        assert abs(c["pnl_usd"] - 500.0) < 1e-9
        assert abs(c["r_multiple"] - 0.5) < 1e-9  # 500 pnl / 1000 risk-at-entry
        assert c["commission_usd"] == -3.0
        await wg.stop()
        await pub.close()
        await listener.close()


@pytest.mark.asyncio
async def test_partial_close_keeps_remainder() -> None:
    broker = MockBrokerClient(account_id="ic_demo_5", prices={"BTCUSD": 65000.0})
    async with _running_server():
        pub = BusClient(name="p2", url=_TEST_URL)
        await pub.connect()
        listener = BusClient(name="l2", url=_TEST_URL)
        await listener.connect()
        partials: list[MessageEnvelope] = []
        await listener.subscribe("strategy.trade_partial_closed.**", collector(partials))
        wg = BrokerBridgeWinglet(account_id="ic_demo_5", broker=broker, bus_url=_TEST_URL)
        await wg.start()
        await asyncio.sleep(0.1)
        ticket = await _open_one(pub, wg)

        await pub.publish(
            f"strategy.close_request.{_IID}",
            {"instance_id": _IID, "ticket": ticket, "reason": "partial_tp1", "fraction": 0.4},
        )
        await _wait_for(lambda: len(partials) >= 1)
        p = partials[0].payload
        assert abs(p["closed_lots"] - 0.4) < 1e-9
        assert abs(p["remaining_lots"] - 0.6) < 1e-9
        assert ticket in wg._open  # still open
        await wg.stop()
        await pub.close()
        await listener.close()


@pytest.mark.asyncio
async def test_registered_partial_tp_triggers_on_candle_and_moves_be() -> None:
    """MUSTDO #13 Impl 1: register a partial-TP via modify_position(partial_tp_price=...),
    then a candle that touches it MARKET-closes the fraction + moves SL→BE. Hedging
    account → the bridge owns the trigger at candle granularity (no closing-limit)."""
    broker = MockBrokerClient(account_id="ic_demo_5", prices={"BTCUSD": 65000.0})
    async with _running_server():
        pub = BusClient(name="pptp", url=_TEST_URL)
        await pub.connect()
        listener = BusClient(name="lptp", url=_TEST_URL)
        await listener.connect()
        partials: list[MessageEnvelope] = []
        modified: list[MessageEnvelope] = []
        await listener.subscribe("strategy.trade_partial_closed.**", collector(partials))
        await listener.subscribe("strategy.trade_modified.**", collector(modified))
        wg = BrokerBridgeWinglet(account_id="ic_demo_5", broker=broker, bus_url=_TEST_URL)
        await wg.start()
        await asyncio.sleep(0.1)
        ticket = await _open_one(pub, wg)  # long 1.0 @ 65000, stop 64000

        # Register the partial-TP (no broker call — stored on the mirror)
        await pub.publish(
            f"strategy.modify_request.{_IID}",
            {
                "instance_id": _IID,
                "ticket": ticket,
                "reason": "fill_anchor",
                "stop_price": 64000.0,
                "target_price": 67000.0,
                "partial_tp_price": 65500.0,
                "partial_tp_fraction": 0.5,
                "move_sl_to_be_after_partial": True,
            },
        )
        await _wait_for(lambda: wg._open[ticket].partial_tp_price == 65500.0)
        assert wg._open[ticket].partial_taken is False

        # A candle whose high stays below 65500 must NOT trigger.
        await pub.publish(
            "candles.BTCUSD.M15",
            {"symbol": "BTCUSD", "high": 65400.0, "low": 65100.0, "close": 65300.0},
        )
        await asyncio.sleep(0.2)
        assert wg._open[ticket].partial_taken is False
        assert len(partials) == 0

        # Price runs to 65500 (market-close fills here) + a candle that touches it.
        broker._prices["BTCUSD"] = 65500.0
        await pub.publish(
            "candles.BTCUSD.M15",
            {"symbol": "BTCUSD", "high": 65600.0, "low": 65450.0, "close": 65550.0},
        )
        await _wait_for(lambda: len(partials) >= 1)

        p = partials[0].payload
        assert abs(p["closed_lots"] - 0.5) < 1e-9
        assert abs(p["remaining_lots"] - 0.5) < 1e-9
        assert p["reason"] == "partial_tp1"
        assert p["partial_r_multiple"] > 0  # +500 on half / 1000 risk
        assert ticket in wg._open  # remainder still open
        assert wg._open[ticket].partial_taken is True

        # SL moved to BE (entry 65000) — mirror + broker reflect it.
        await _wait_for(lambda: len(modified) >= 1)
        assert wg._open[ticket].stop_price == pytest.approx(65000.0)
        assert broker.positions_get(magic=18001001)[0].stop_price == pytest.approx(65000.0)

        # A further candle does not double-trigger.
        await pub.publish(
            "candles.BTCUSD.M15",
            {"symbol": "BTCUSD", "high": 65800.0, "low": 65500.0, "close": 65700.0},
        )
        await asyncio.sleep(0.2)
        assert len(partials) == 1
        await wg.stop()
        await pub.close()
        await listener.close()


@pytest.mark.asyncio
async def test_modify_publishes_trade_modified() -> None:
    broker = MockBrokerClient(account_id="ic_demo_5", prices={"BTCUSD": 65000.0})
    async with _running_server():
        pub = BusClient(name="p3", url=_TEST_URL)
        await pub.connect()
        listener = BusClient(name="l3", url=_TEST_URL)
        await listener.connect()
        modified: list[MessageEnvelope] = []
        await listener.subscribe("strategy.trade_modified.**", collector(modified))
        wg = BrokerBridgeWinglet(account_id="ic_demo_5", broker=broker, bus_url=_TEST_URL)
        await wg.start()
        await asyncio.sleep(0.1)
        ticket = await _open_one(pub, wg)

        await pub.publish(
            f"strategy.modify_request.{_IID}",
            {"instance_id": _IID, "ticket": ticket, "reason": "be_move", "stop_price": 65000.0},
        )
        await _wait_for(lambda: len(modified) >= 1)
        assert modified[0].payload["new_stop_price"] == 65000.0
        assert wg._open[ticket].stop_price == 65000.0
        # broker reflects it
        assert broker.positions_get(magic=18001001)[0].stop_price == 65000.0
        await wg.stop()
        await pub.close()
        await listener.close()


@pytest.mark.asyncio
async def test_margin_precheck_blocks_unaffordable_order() -> None:
    """Gatekeeper last chokepoint: an order whose margin > free_margin is rejected
    (fail closed) with a clean alert, before it hits the broker."""
    broker = MockBrokerClient(account_id="ic_demo_5", balance=100_000.0, prices={"BTCUSD": 65000.0})
    async with _running_server():
        pub = BusClient(name="pm", url=_TEST_URL)
        await pub.connect()
        listener = BusClient(name="lm", url=_TEST_URL)
        await listener.connect()
        rejected: list[MessageEnvelope] = []
        alerts: list[MessageEnvelope] = []
        await listener.subscribe("strategy.trade_rejected.**", collector(rejected))
        await listener.subscribe("notify.send", collector(alerts))
        wg = BrokerBridgeWinglet(account_id="ic_demo_5", broker=broker, bus_url=_TEST_URL)
        await wg.start()
        await asyncio.sleep(0.1)
        await pub.publish(
            f"strategy.spawn_completed.{_IID}",
            {
                "instance_id": _IID,
                "strategy_id": "s",
                "account_id": "ic_demo_5",
                "account_type": "demo",
                "magic": 18001001,
            },
        )
        await _wait_for(lambda: wg.arming.is_armed(_IID))
        # 5 lots BTC @ 65000 → mock margin 325k > 100k free → blocked.
        await pub.publish(
            f"strategy.signal.s.{_IID}",
            {
                "instance_id": _IID,
                "instrument": "BTCUSD",
                "direction": "long",
                "lots": 5.0,
                "stop_price": 64000.0,
                "target_price": 67000.0,
                "ticket_id": 1000,
                "magic": 18001001,
            },
        )
        await _wait_for(lambda: len(rejected) >= 1)
        assert rejected[-1].payload["reason"] == "insufficient_margin"
        assert not wg._open  # nothing opened
        assert broker.positions_get() == []
        assert any(a.payload.get("source") == "broker-bridge" for a in alerts)
        await wg.stop()
        await pub.close()
        await listener.close()


@pytest.mark.asyncio
async def test_close_unknown_ticket_noop() -> None:
    broker = MockBrokerClient(account_id="ic_demo_5")
    async with _running_server():
        pub = BusClient(name="p4", url=_TEST_URL)
        await pub.connect()
        wg = BrokerBridgeWinglet(account_id="ic_demo_5", broker=broker, bus_url=_TEST_URL)
        await wg.start()
        await asyncio.sleep(0.1)
        # no open position; close should be a silent no-op (no crash)
        await pub.publish(
            f"strategy.close_request.{_IID}", {"instance_id": _IID, "ticket": 999, "reason": "x"}
        )
        await asyncio.sleep(0.2)
        assert broker.closed == []
        await wg.stop()
        await pub.close()
