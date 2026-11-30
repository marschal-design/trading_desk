"""Tests for the BrokerClient seam + MockBrokerClient (Phase 9.E step 1)."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from modules.broker_bridge import (
    BrokerClient,
    BrokerError,
    MockBrokerClient,
    OrderSide,
)

T0 = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)


def _client(**kw) -> MockBrokerClient:
    return MockBrokerClient(account_id="ic_demo_5", clock=lambda: T0, **kw)


class TestProtocolConformance:
    def test_mock_satisfies_protocol(self) -> None:
        # runtime_checkable Protocol: isinstance verifies method presence
        assert isinstance(_client(), BrokerClient)

    def test_account_id_exposed(self) -> None:
        assert _client().account_id == "ic_demo_5"


class TestOrderSend:
    def test_market_send_fills_immediately(self) -> None:
        c = _client(prices={"BTCUSD": 65000.0})
        r = c.order_send(
            instrument="BTCUSD",
            side=OrderSide.BUY,
            lots=0.1,
            magic=18001001,
            stop_price=64000.0,
            target_price=67000.0,
        )
        assert r.ok is True
        assert r.ticket is not None and r.ticket >= 5_000_000
        assert r.fill_price == 65000.0
        assert r.fill_time == T0
        assert r.filled_lots == 0.1

    def test_send_records_magic_for_attribution(self) -> None:
        c = _client()
        c.order_send(instrument="BTCUSD", side=OrderSide.BUY, lots=0.1, magic=18001001)
        c.order_send(instrument="BTCUSD", side=OrderSide.SELL, lots=0.2, magic=18001002)
        magics = {o["magic"] for o in c.sent_orders}
        assert magics == {18001001, 18001002}
        # distinct broker tickets per send
        tickets = {o["ticket"] for o in c.sent_orders}
        assert len(tickets) == 2

    def test_fail_next_send_raises_then_recovers(self) -> None:
        c = _client()
        c.fail_next_send = True
        with pytest.raises(BrokerError):
            c.order_send(instrument="BTCUSD", side=OrderSide.BUY, lots=0.1, magic=1)
        # next call succeeds (one-shot injection)
        r = c.order_send(instrument="BTCUSD", side=OrderSide.BUY, lots=0.1, magic=1)
        assert r.ok is True

    def test_fail_all_sends(self) -> None:
        c = _client()
        c.fail_all_sends = True
        for _ in range(3):
            with pytest.raises(BrokerError):
                c.order_send(instrument="BTCUSD", side=OrderSide.BUY, lots=0.1, magic=1)


class TestPositionsAndReconcile:
    def test_positions_get_filters_by_magic(self) -> None:
        c = _client()
        c.order_send(instrument="BTCUSD", side=OrderSide.BUY, lots=0.1, magic=111)
        c.order_send(instrument="BTCUSD", side=OrderSide.BUY, lots=0.1, magic=222)
        assert len(c.positions_get()) == 2
        only = c.positions_get(magic=111)
        assert len(only) == 1
        assert only[0].magic == 111

    def test_close_removes_position(self) -> None:
        c = _client()
        r = c.order_send(instrument="BTCUSD", side=OrderSide.BUY, lots=0.1, magic=111)
        cr = c.close_position(ticket=r.ticket)
        assert cr.ok is True
        assert c.positions_get() == []

    def test_partial_close_keeps_remainder(self) -> None:
        c = _client()
        r = c.order_send(instrument="BTCUSD", side=OrderSide.BUY, lots=1.0, magic=111)
        cr = c.close_position(ticket=r.ticket, lots=0.4)
        assert cr.filled_lots == 0.4
        pos = c.positions_get()
        assert len(pos) == 1
        assert abs(pos[0].lots - 0.6) < 1e-9

    def test_modify_updates_sl_tp(self) -> None:
        c = _client()
        r = c.order_send(
            instrument="BTCUSD",
            side=OrderSide.BUY,
            lots=0.1,
            magic=111,
            stop_price=100.0,
            target_price=200.0,
        )
        c.modify_position(ticket=r.ticket, stop_price=150.0)
        pos = c.positions_get(magic=111)[0]
        assert pos.stop_price == 150.0
        assert pos.target_price == 200.0  # unchanged

    def test_modify_unknown_ticket_not_ok(self) -> None:
        c = _client()
        r = c.modify_position(ticket=999, stop_price=1.0)
        assert r.ok is False
        assert r.reason == "unknown_ticket"

    def test_cancel_order(self) -> None:
        c = _client()
        r = c.order_send(instrument="BTCUSD", side=OrderSide.BUY, lots=0.1, magic=111)
        cr = c.cancel_order(ticket=r.ticket)
        assert cr.ok is True
        assert c.positions_get() == []


class TestAccountInfo:
    def test_account_info_reflects_equity(self) -> None:
        c = _client(balance=50_000.0)
        info = c.account_info()
        assert info.account_id == "ic_demo_5"
        assert info.balance == 50_000.0
        assert info.equity == 50_000.0
        c.set_equity(48_000.0)
        assert c.account_info().equity == 48_000.0


class TestConnectLifecycle:
    def test_connect_close_idempotent(self) -> None:
        c = _client()
        c.connect()
        c.connect()
        c.close()
        c.close()  # no raise
