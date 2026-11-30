"""Gate tickets â€” proof that an order came from a handle that ran the gate (audit C3).

Two layers are tested here:
  * the ticket primitive itself (sign / verify / expiry / binding), and
  * the real bus path: a bridge with a secret refuses a signal that was not minted
    with it, and never touches the broker for that signal.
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
from modules.strategy_harness.gate_ticket import mint_ticket, verify_ticket

from .conftest import collector

_TEST_PORT = 28816
_TEST_URL = f"ws://127.0.0.1:{_TEST_PORT}"
SECRET = "unit-test-secret"
OTHER_SECRET = "someone-elses-secret"

_ORDER = {
    "account_id": "ic_demo_5",
    "instance_id": "v2-btc-simpel.18001.ic_demo_5.v10",
    "strategy_id": "v2-btc-simpel",
    "magic": 18001001,
    "instrument": "BTCUSD",
    "direction": "long",
    "lots": 0.1,
    "stop_price": 64000.0,
    "target_price": 67000.0,
    "ticket_id": 1000,
}


def _payload(over: dict | None = None) -> dict:
    payload = {
        "instance_id": _ORDER["instance_id"],
        "strategy_id": _ORDER["strategy_id"],
        "instrument": _ORDER["instrument"],
        "direction": _ORDER["direction"],
        "lots": _ORDER["lots"],
        "stop_price": _ORDER["stop_price"],
        "target_price": _ORDER["target_price"],
        "ticket_id": _ORDER["ticket_id"],
        "magic": _ORDER["magic"],
    }
    payload.update(over or {})
    return payload


def _ticket(secret: str = SECRET, *, ttl_s: float = 60.0, now: float | None = None, **over):
    fields = {**_ORDER, **over}
    return mint_ticket(secret, ttl_s=ttl_s, now=now, **fields)


# ---------- the primitive ----------


def test_a_fresh_ticket_verifies() -> None:
    check = verify_ticket(SECRET, _ticket(), _payload(), account_id="ic_demo_5")
    assert check.ok, check


def test_a_missing_ticket_is_refused() -> None:
    check = verify_ticket(SECRET, None, _payload(), account_id="ic_demo_5")
    assert check.ok is False
    assert check.reason == "gate_ticket_missing"


def test_a_ticket_signed_with_another_secret_is_refused() -> None:
    check = verify_ticket(SECRET, _ticket(OTHER_SECRET), _payload(), account_id="ic_demo_5")
    assert check.ok is False
    assert check.reason == "gate_ticket_invalid"


def test_an_escalated_size_no_longer_matches() -> None:
    """The whole point: a valid ticket cannot be replayed with a bigger order."""
    ticket = _ticket()
    check = verify_ticket(SECRET, ticket, _payload({"lots": 500.0}), account_id="ic_demo_5")
    assert check.ok is False
    assert check.reason == "gate_ticket_mismatch"
    assert "lots" in check.detail


def test_a_moved_stop_no_longer_matches() -> None:
    check = verify_ticket(SECRET, _ticket(), _payload({"stop_price": 1.0}), account_id="ic_demo_5")
    assert check.ok is False
    assert "stop_price" in check.detail


def test_a_flipped_side_no_longer_matches() -> None:
    check = verify_ticket(
        SECRET, _ticket(), _payload({"direction": "short"}), account_id="ic_demo_5"
    )
    assert check.ok is False
    assert "direction" in check.detail


def test_a_ticket_for_another_account_is_refused() -> None:
    check = verify_ticket(SECRET, _ticket(), _payload(), account_id="ic_demo_6")
    assert check.ok is False
    assert "account" in check.detail


def test_an_expired_ticket_is_refused() -> None:
    ticket = _ticket(ttl_s=5.0, now=1_000_000.0)
    check = verify_ticket(SECRET, ticket, _payload(), account_id="ic_demo_5", now=1_000_020.0)
    assert check.ok is False
    assert check.reason == "gate_ticket_expired"


def test_a_ticket_issued_in_the_future_is_refused() -> None:
    ticket = _ticket(now=2_000_000.0)
    check = verify_ticket(SECRET, ticket, _payload(), account_id="ic_demo_5", now=1_000_000.0)
    assert check.ok is False
    assert check.reason == "gate_ticket_invalid"


@pytest.mark.parametrize("token", ["garbage", "v1.only-two", "v2.abc.def", "v1.not-base64.sig"])
def test_malformed_tickets_are_refused(token: str) -> None:
    check = verify_ticket(SECRET, token, _payload(), account_id="ic_demo_5")
    assert check.ok is False
    assert check.reason == "gate_ticket_malformed"


def test_a_tampered_body_fails_the_signature() -> None:
    ticket = _ticket()
    prefix, body, signature = ticket.split(".")
    tampered = f"{prefix}.{body[:-2]}AA.{signature}"
    check = verify_ticket(SECRET, tampered, _payload(), account_id="ic_demo_5")
    assert check.ok is False
    assert check.reason in ("gate_ticket_malformed", "gate_ticket_invalid")


def test_a_ticket_from_a_previous_boot_is_worthless() -> None:
    """The secret rotates per boot: replaying yesterday's ticket must fail."""
    yesterday = _ticket(OTHER_SECRET, ttl_s=86_400.0, now=1_000_000.0)
    check = verify_ticket(SECRET, yesterday, _payload(), account_id="ic_demo_5", now=1_000_010.0)
    assert check.ok is False
    assert check.reason == "gate_ticket_invalid"


# ---------- the bus path ----------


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


async def _arm(pub: BusClient, instance_id: str, magic: int) -> None:
    await pub.publish(
        f"strategy.spawn_completed.{instance_id}",
        {
            "instance_id": instance_id,
            "strategy_id": "v2-btc-simpel",
            "account_id": "ic_demo_5",
            "account_type": "demo",
            "magic": magic,
        },
    )


@pytest.mark.asyncio
async def test_bridge_refuses_a_signal_without_a_ticket_and_never_calls_the_broker() -> None:
    broker = MockBrokerClient(account_id="ic_demo_5", prices={"BTCUSD": 65000.0})
    iid = _ORDER["instance_id"]
    async with _running_server():
        pub = BusClient(name="t-pub", url=_TEST_URL)
        await pub.connect()
        listener = BusClient(name="t-listen", url=_TEST_URL)
        await listener.connect()
        rejected: list[MessageEnvelope] = []
        opened: list[MessageEnvelope] = []
        await listener.subscribe("strategy.trade_rejected.**", collector(rejected))
        await listener.subscribe("strategy.trade_opened.**", collector(opened))

        wg = BrokerBridgeWinglet(
            account_id="ic_demo_5", broker=broker, bus_url=_TEST_URL, gate_secret=SECRET
        )
        await wg.start()
        try:
            await _arm(pub, iid, magic=18001001)
            await _wait_for(lambda: wg.arming.is_armed(iid), timeout=2.0)

            await pub.publish(f"strategy.signal.v2-btc-simpel.{iid}", _payload())
            await _wait_for(lambda: len(rejected) >= 1, timeout=2.0)

            assert rejected[0].payload["reason"] == "gate_ticket_missing"
            assert broker.sent_orders == []
            assert opened == []
        finally:
            await wg.stop()
            await listener.close()
            await pub.close()


@pytest.mark.asyncio
async def test_bridge_refuses_a_ticket_that_does_not_cover_the_size() -> None:
    broker = MockBrokerClient(account_id="ic_demo_5", prices={"BTCUSD": 65000.0})
    iid = _ORDER["instance_id"]
    async with _running_server():
        pub = BusClient(name="t-pub", url=_TEST_URL)
        await pub.connect()
        listener = BusClient(name="t-listen", url=_TEST_URL)
        await listener.connect()
        rejected: list[MessageEnvelope] = []
        await listener.subscribe("strategy.trade_rejected.**", collector(rejected))

        wg = BrokerBridgeWinglet(
            account_id="ic_demo_5", broker=broker, bus_url=_TEST_URL, gate_secret=SECRET
        )
        await wg.start()
        try:
            await _arm(pub, iid, magic=18001001)
            await _wait_for(lambda: wg.arming.is_armed(iid), timeout=2.0)

            # Signed for 0.1 lots, published with 500 â€” a stray publisher escalating.
            escalated = _payload({"lots": 500.0, "gate_ticket": _ticket()})
            await pub.publish(f"strategy.signal.v2-btc-simpel.{iid}", escalated)
            await _wait_for(lambda: len(rejected) >= 1, timeout=2.0)

            assert rejected[0].payload["reason"] == "gate_ticket_mismatch"
            assert broker.sent_orders == []
        finally:
            await wg.stop()
            await listener.close()
            await pub.close()


@pytest.mark.asyncio
async def test_bridge_accepts_a_properly_signed_signal() -> None:
    broker = MockBrokerClient(account_id="ic_demo_5", prices={"BTCUSD": 65000.0})
    iid = _ORDER["instance_id"]
    async with _running_server():
        pub = BusClient(name="t-pub", url=_TEST_URL)
        await pub.connect()
        listener = BusClient(name="t-listen", url=_TEST_URL)
        await listener.connect()
        opened: list[MessageEnvelope] = []
        await listener.subscribe("strategy.trade_opened.**", collector(opened))

        wg = BrokerBridgeWinglet(
            account_id="ic_demo_5", broker=broker, bus_url=_TEST_URL, gate_secret=SECRET
        )
        await wg.start()
        try:
            await _arm(pub, iid, magic=18001001)
            await _wait_for(lambda: wg.arming.is_armed(iid), timeout=2.0)

            signed = _payload({"gate_ticket": _ticket()})
            await pub.publish(f"strategy.signal.v2-btc-simpel.{iid}", signed)
            await _wait_for(lambda: len(opened) >= 1, timeout=2.0)

            assert len(broker.sent_orders) == 1
            assert broker.sent_orders[0]["lots"] == 0.1
        finally:
            await wg.stop()
            await listener.close()
            await pub.close()


@pytest.mark.asyncio
async def test_a_limit_signal_is_rejected_instead_of_becoming_a_market_fill() -> None:
    """The broker seam has no pending orders: a limit/stop entry must not silently
    execute at the current price (it would be a different trade)."""
    broker = MockBrokerClient(account_id="ic_demo_5", prices={"BTCUSD": 65000.0})
    iid = _ORDER["instance_id"]
    async with _running_server():
        pub = BusClient(name="t-pub-limit", url=_TEST_URL)
        await pub.connect()
        listener = BusClient(name="t-listen-limit", url=_TEST_URL)
        await listener.connect()
        rejected: list[MessageEnvelope] = []
        await listener.subscribe("strategy.trade_rejected.**", collector(rejected))

        wg = BrokerBridgeWinglet(
            account_id="ic_demo_5", broker=broker, bus_url=_TEST_URL, gate_secret=SECRET
        )
        await wg.start()
        try:
            await _arm(pub, iid, magic=18001001)
            await _wait_for(lambda: wg.arming.is_armed(iid), timeout=2.0)

            limit_signal = _payload(
                {
                    "order_type": "buy_limit",
                    "limit_price": 60000.0,
                    "gate_ticket": _ticket(),
                }
            )
            await pub.publish(f"strategy.signal.v2-btc-simpel.{iid}", limit_signal)
            await _wait_for(lambda: len(rejected) >= 1, timeout=2.0)

            assert rejected[0].payload["reason"] == "unsupported_order_type"
            assert broker.sent_orders == []
        finally:
            await wg.stop()
            await listener.close()
            await pub.close()
