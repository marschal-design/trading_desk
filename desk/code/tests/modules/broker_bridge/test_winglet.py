"""BrokerBridgeWinglet e2e tests (Phase 9.E step 2).

Real BusServer + MockBrokerClient. Covers: arming on spawn, the open path
(signal → order_send → trade_opened with broker ticket), and the safety
chokepoint (un-armed / magic-mismatch signals hard-blocked → trade_rejected,
broker never touched).
"""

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

_TEST_PORT = 28814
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


def _bridge(broker: MockBrokerClient) -> BrokerBridgeWinglet:
    return BrokerBridgeWinglet(account_id="ic_demo_5", broker=broker, bus_url=_TEST_URL)


async def _arm(pub: BusClient, instance_id: str, magic: int, account_id: str = "ic_demo_5") -> None:
    await pub.publish(
        f"strategy.spawn_completed.{instance_id}",
        {
            "instance_id": instance_id,
            "strategy_id": "v2-btc-simpel",
            "account_id": account_id,
            "account_type": "demo",
            "magic": magic,
        },
    )


def _signal(instance_id: str, magic: int) -> dict:
    return {
        "instance_id": instance_id,
        "instrument": "BTCUSD",
        "direction": "long",
        "lots": 0.1,
        "stop_price": 64000.0,
        "target_price": 67000.0,
        "ticket_id": 1000,
        "magic": magic,
    }


@pytest.mark.asyncio
async def test_armed_signal_sends_order_and_publishes_trade_opened() -> None:
    broker = MockBrokerClient(account_id="ic_demo_5", prices={"BTCUSD": 65000.0})
    async with _running_server():
        pub = BusClient(name="t-pub", url=_TEST_URL)
        await pub.connect()
        listener = BusClient(name="t-listen", url=_TEST_URL)
        await listener.connect()
        opened: list[MessageEnvelope] = []
        await listener.subscribe("strategy.trade_opened.**", collector(opened))

        wg = _bridge(broker)
        await wg.start()
        await asyncio.sleep(0.1)

        iid = "v2-btc-simpel.18001.ic_demo_5.v10"
        await _arm(pub, iid, magic=18001001)
        await _wait_for(lambda: wg.arming.is_armed(iid), timeout=2.0)

        await pub.publish(f"strategy.signal.v2-btc-simpel.{iid}", _signal(iid, 18001001))
        await _wait_for(lambda: len(opened) >= 1, timeout=2.0)

        # broker actually got the order, tagged with the instance magic
        assert len(broker.sent_orders) == 1
        assert broker.sent_orders[0]["magic"] == 18001001
        # trade_opened carries the BROKER ticket + fill price
        p = opened[0].payload
        assert p["instance_id"] == iid
        assert p["ticket_id"] == broker.sent_orders[0]["ticket"]
        assert p["fill_price"] == 65000.0
        assert p["direction"] == "long"

        await wg.stop()
        await pub.close()
        await listener.close()


@pytest.mark.asyncio
async def test_unarmed_signal_is_blocked_broker_untouched() -> None:
    broker = MockBrokerClient(account_id="ic_demo_5")
    async with _running_server():
        pub = BusClient(name="t-pub2", url=_TEST_URL)
        await pub.connect()
        listener = BusClient(name="t-listen2", url=_TEST_URL)
        await listener.connect()
        rejected: list[MessageEnvelope] = []
        await listener.subscribe("strategy.trade_rejected.**", collector(rejected))

        wg = _bridge(broker)
        await wg.start()
        await asyncio.sleep(0.1)

        iid = "rogue.18001.ic_demo_5.v10"
        # NO arming → signal must be blocked
        await pub.publish(f"strategy.signal.x.{iid}", _signal(iid, 18001001))
        await _wait_for(lambda: len(rejected) >= 1, timeout=2.0)

        assert rejected[0].payload["reason"] == "arming_not_armed"
        # instance_id MUST be in the payload — the orchestrator's _handle_trade_rejected
        # drops events without it, so a missing instance_id = rejection never reaches the
        # strategy → pending never clears (the 9.H stuck-pending bug).
        assert rejected[0].payload["instance_id"] == iid
        assert broker.sent_orders == []  # broker NEVER touched

        await wg.stop()
        await pub.close()
        await listener.close()


@pytest.mark.asyncio
async def test_magic_mismatch_is_blocked() -> None:
    broker = MockBrokerClient(account_id="ic_demo_5")
    async with _running_server():
        pub = BusClient(name="t-pub3", url=_TEST_URL)
        await pub.connect()
        listener = BusClient(name="t-listen3", url=_TEST_URL)
        await listener.connect()
        rejected: list[MessageEnvelope] = []
        await listener.subscribe("strategy.trade_rejected.**", collector(rejected))

        wg = _bridge(broker)
        await wg.start()
        await asyncio.sleep(0.1)

        iid = "v2-btc-simpel.18001.ic_demo_5.v10"
        await _arm(pub, iid, magic=18001001)
        await _wait_for(lambda: wg.arming.is_armed(iid), timeout=2.0)

        # signal claims a DIFFERENT magic than the one armed → blocked
        await pub.publish(f"strategy.signal.x.{iid}", _signal(iid, 999999))
        await _wait_for(lambda: len(rejected) >= 1, timeout=2.0)
        assert rejected[0].payload["reason"] == "arming_magic_mismatch"
        assert broker.sent_orders == []

        await wg.stop()
        await pub.close()
        await listener.close()


@pytest.mark.asyncio
async def test_other_account_instance_not_armed() -> None:
    broker = MockBrokerClient(account_id="ic_demo_5")
    async with _running_server():
        pub = BusClient(name="t-pub4", url=_TEST_URL)
        await pub.connect()
        wg = _bridge(broker)
        await wg.start()
        await asyncio.sleep(0.1)

        # spawn_completed for a DIFFERENT account → this bridge must not arm it
        iid = "v2-btc-simpel.18001.ic_demo_6.v11"
        await _arm(pub, iid, magic=18001002, account_id="ic_demo_6")
        await asyncio.sleep(0.2)
        assert wg.arming.is_armed(iid) is False

        await wg.stop()
        await pub.close()


@pytest.mark.asyncio
async def test_broker_error_yields_rejection() -> None:
    broker = MockBrokerClient(account_id="ic_demo_5")
    broker.fail_all_sends = True
    async with _running_server():
        pub = BusClient(name="t-pub5", url=_TEST_URL)
        await pub.connect()
        listener = BusClient(name="t-listen5", url=_TEST_URL)
        await listener.connect()
        rejected: list[MessageEnvelope] = []
        await listener.subscribe("strategy.trade_rejected.**", collector(rejected))

        wg = _bridge(broker)
        await wg.start()
        await asyncio.sleep(0.1)

        iid = "v2-btc-simpel.18001.ic_demo_5.v10"
        await _arm(pub, iid, magic=18001001)
        await _wait_for(lambda: wg.arming.is_armed(iid), timeout=2.0)
        await pub.publish(f"strategy.signal.x.{iid}", _signal(iid, 18001001))
        await _wait_for(lambda: len(rejected) >= 1, timeout=2.0)
        assert rejected[0].payload["reason"] == "broker_error"

        await wg.stop()
        await pub.close()
        await listener.close()


# ---------- Executor-side validation + re-arm (audit C3 / H3 / H12) ----------


@pytest.mark.asyncio
async def test_uppercase_direction_is_rejected_not_short() -> None:
    """`"LONG"` must never silently become a SELL."""
    broker = MockBrokerClient(account_id="ic_demo_5", prices={"BTCUSD": 65000.0})
    async with _running_server():
        pub = BusClient(name="t-pub", url=_TEST_URL)
        await pub.connect()
        listener = BusClient(name="t-listen", url=_TEST_URL)
        await listener.connect()
        rejected: list[MessageEnvelope] = []
        await listener.subscribe("strategy.trade_rejected.**", collector(rejected))

        wg = _bridge(broker)
        await wg.start()
        await asyncio.sleep(0.1)
        iid = "v2-btc-simpel.18001.ic_demo_5.v10"
        await _arm(pub, iid, magic=18001001)
        await _wait_for(lambda: wg.arming.is_armed(iid), timeout=2.0)

        bad = _signal(iid, 18001001) | {"direction": "LONG"}
        await pub.publish(f"strategy.signal.v2-btc-simpel.{iid}", bad)
        await _wait_for(lambda: len(rejected) >= 1, timeout=2.0)

        assert broker.sent_orders == []
        assert rejected[0].payload["reason"] == "invalid_direction"

        await wg.stop()
        await pub.close()
        await listener.close()


@pytest.mark.asyncio
async def test_inverted_stop_is_rejected() -> None:
    broker = MockBrokerClient(account_id="ic_demo_5", prices={"BTCUSD": 65000.0})
    async with _running_server():
        pub = BusClient(name="t-pub", url=_TEST_URL)
        await pub.connect()
        listener = BusClient(name="t-listen", url=_TEST_URL)
        await listener.connect()
        rejected: list[MessageEnvelope] = []
        await listener.subscribe("strategy.trade_rejected.**", collector(rejected))

        wg = _bridge(broker)
        await wg.start()
        await asyncio.sleep(0.1)
        iid = "v2-btc-simpel.18001.ic_demo_5.v10"
        await _arm(pub, iid, magic=18001001)
        await _wait_for(lambda: wg.arming.is_armed(iid), timeout=2.0)

        bad = _signal(iid, 18001001) | {"stop_price": 68000.0, "target_price": 67000.0}
        await pub.publish(f"strategy.signal.v2-btc-simpel.{iid}", bad)
        await _wait_for(lambda: len(rejected) >= 1, timeout=2.0)

        assert broker.sent_orders == []
        assert rejected[0].payload["reason"] == "invalid_order"

        await wg.stop()
        await pub.close()
        await listener.close()


@pytest.mark.asyncio
async def test_crisis_clear_rearms_instances() -> None:
    """After kill_all → cleared, the bridge must accept orders again (audit H3)."""
    broker = MockBrokerClient(account_id="ic_demo_5", prices={"BTCUSD": 65000.0})
    async with _running_server():
        pub = BusClient(name="t-pub", url=_TEST_URL)
        await pub.connect()

        wg = _bridge(broker)
        await wg.start()
        await asyncio.sleep(0.1)
        iid = "v2-btc-simpel.18001.ic_demo_5.v10"
        await _arm(pub, iid, magic=18001001)
        await _wait_for(lambda: wg.arming.is_armed(iid), timeout=2.0)

        wg._handle_crisis_kill_all()
        assert wg.arming.check(instance_id=iid, magic=18001001).allowed is False

        await pub.publish("crisis.cleared", {"prior_metadata": {"mode": "kill_all"}})
        await _wait_for(
            lambda: wg.arming.check(instance_id=iid, magic=18001001).allowed, timeout=2.0
        )

        await wg.stop()
        await pub.close()
