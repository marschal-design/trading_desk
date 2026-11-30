"""Mt5BrokerClient tests vs a FAKE MetaTrader5 module (Phase 9.E step 9, ladder L1).

Proves the MT5 translation layer — request-dict shaping, retcode handling, field mapping,
real-deal commission read, error wrapping — deterministically in CI, before any real
terminal (L3 in 9.G).
"""

from __future__ import annotations

from types import SimpleNamespace as NS

import pytest

from modules.broker_bridge import (
    BrokerError,
    Mt5BrokerClient,
    OrderSide,
)


class FakeMT5:
    """Minimal MetaTrader5 stand-in covering the surface Mt5BrokerClient uses."""

    # constants
    TRADE_ACTION_DEAL = 1
    TRADE_ACTION_SLTP = 2
    TRADE_ACTION_REMOVE = 3
    ORDER_TYPE_BUY = 0
    ORDER_TYPE_SELL = 1
    POSITION_TYPE_BUY = 0
    POSITION_TYPE_SELL = 1
    ORDER_TIME_GTC = 0
    ORDER_FILLING_IOC = 1
    TRADE_RETCODE_DONE = 10009

    def __init__(self, *, init_ok=True, send_retcode=10009, bid=64999.0, ask=65001.0):
        self.init_ok = init_ok
        self.send_retcode = send_retcode
        self.bid = bid
        self.ask = ask
        self._positions: dict[int, NS] = {}
        self._deals: list[NS] = []  # broker deal history (entry/close deals)
        self._next_ticket = 7_000_001
        self._next_deal = 8_000_001
        self.sent_requests: list[dict] = []
        self.shutdown_called = False
        self.deal_commission = -2.5  # broker charges a commission on the deal
        self.close_profit = 123.45  # realized PnL booked on the closing deal

    def initialize(self, **kwargs):
        return self.init_ok

    def last_error(self):
        return (1, "fake error")

    def terminal_info(self):
        return NS(connected=True)

    def shutdown(self):
        self.shutdown_called = True

    def symbol_info(self, symbol):
        return NS(name=symbol, visible=True)

    def symbol_select(self, symbol, enable):
        return True

    def symbol_info_tick(self, symbol):
        return NS(bid=self.bid, ask=self.ask)

    def order_send(self, request):
        self.sent_requests.append(request)
        if self.send_retcode != self.TRADE_RETCODE_DONE:
            return NS(retcode=self.send_retcode, comment="rejected", order=0, deal=0)
        action = request["action"]
        if action == self.TRADE_ACTION_DEAL and "position" not in request:
            # open
            ticket = self._next_ticket
            self._next_ticket += 1
            deal = self._next_deal
            self._next_deal += 1
            self._positions[ticket] = NS(
                ticket=ticket,
                magic=request["magic"],
                symbol=request["symbol"],
                type=request["type"],
                volume=request["volume"],
                price_open=request["price"],
                sl=request.get("sl", 0.0),
                tp=request.get("tp", 0.0),
                time=1_700_000_000,
            )
            # Record the entry deal: ticket=deal id, order=position id, position=position id.
            # profit=0 on an entry; realized PnL is booked on the close deal.
            self._deals.append(
                NS(
                    ticket=deal,
                    order=ticket,
                    position=ticket,
                    time=1_700_000_000,
                    commission=self.deal_commission,
                    swap=0.0,
                    profit=0.0,
                )
            )
            return NS(
                retcode=self.TRADE_RETCODE_DONE,
                order=ticket,
                deal=deal,
                price=request["price"],
                volume=request["volume"],
                comment="done",
            )
        if action == self.TRADE_ACTION_SLTP:
            pos = self._positions.get(request["position"])
            if pos:
                pos.sl = request["sl"]
                pos.tp = request["tp"]
            return NS(
                retcode=self.TRADE_RETCODE_DONE, order=request["position"], deal=0, comment="done"
            )
        if action == self.TRADE_ACTION_DEAL and "position" in request:
            # close — book a closing deal carrying realized profit + commission.
            tk = request["position"]
            self._positions.pop(tk, None)
            deal = self._next_deal
            self._next_deal += 1
            self._deals.append(
                NS(
                    ticket=deal,
                    order=tk,
                    position=tk,
                    time=1_700_000_000,
                    commission=self.deal_commission,
                    swap=0.0,
                    profit=self.close_profit,
                )
            )
            return NS(
                retcode=self.TRADE_RETCODE_DONE,
                order=tk,
                deal=deal,
                price=request["price"],
                volume=request["volume"],
                comment="done",
            )
        if action == self.TRADE_ACTION_REMOVE:
            return NS(
                retcode=self.TRADE_RETCODE_DONE, order=request["order"], deal=0, comment="done"
            )
        return NS(retcode=99999, comment="unhandled", order=0, deal=0)

    def positions_get(self, **kwargs):
        if "ticket" in kwargs:
            p = self._positions.get(kwargs["ticket"])
            return (p,) if p else ()
        return tuple(self._positions.values())

    def history_deals_get(self, *args, **kwargs):
        """Emulate real MT5 semantics:

        - ``ticket=X`` filters on the ORDER ticket (NOT the deal ticket) — this is
          the quirk that made passing a deal ticket return nothing live.
        - ``position=X`` returns the deals belonging to that position.
        - positional ``(date_from, date_to)`` returns all deals in the window.
        """
        if "ticket" in kwargs:
            return tuple(d for d in self._deals if d.order == kwargs["ticket"])
        if "position" in kwargs:
            return tuple(d for d in self._deals if d.position == kwargs["position"])
        if len(args) >= 2:  # (date_from, date_to)
            return tuple(self._deals)
        return tuple(self._deals)

    def account_info(self):
        return NS(
            balance=100_000.0,
            equity=100_120.0,
            margin=50.0,
            margin_free=99_950.0,
            margin_level=200.0,
            currency="USD",
        )


def _client(fake: FakeMT5, **kw) -> Mt5BrokerClient:
    return Mt5BrokerClient(account_id="ic_demo_5", mt5=fake, **kw)


class TestConnect:
    def test_connect_ok(self) -> None:
        c = _client(FakeMT5())
        c.connect()  # no raise

    def test_connect_failure_wrapped(self) -> None:
        c = _client(FakeMT5(init_ok=False))
        with pytest.raises(BrokerError, match="initialize failed"):
            c.connect()

    def test_close_calls_shutdown(self) -> None:
        f = FakeMT5()
        c = _client(f)
        c.connect()
        c.close()
        assert f.shutdown_called is True


class TestOrderSend:
    def test_buy_builds_correct_request_and_fills(self) -> None:
        f = FakeMT5()
        c = _client(f)
        r = c.order_send(
            instrument="BTCUSD",
            side=OrderSide.BUY,
            lots=0.1,
            magic=18001001,
            stop_price=64000.0,
            target_price=67000.0,
            comment="iid",
        )
        assert r.ok is True
        assert r.ticket is not None
        assert r.fill_price == f.ask  # BUY fills at ask
        assert r.filled_lots == 0.1
        req = f.sent_requests[-1]
        assert req["type"] == FakeMT5.ORDER_TYPE_BUY
        assert req["magic"] == 18001001
        assert req["sl"] == 64000.0 and req["tp"] == 67000.0
        assert req["symbol"] == "BTCUSD"

    def test_comment_capped_to_tail(self) -> None:
        # MT5 rejects comments at/over ~31 chars; we cap to the meaningful tail.
        f = FakeMT5()
        long_iid = "v2-btc-simpel.18001.ic_demo_5.v10c5"  # 35 chars
        _client(f).order_send(
            instrument="BTCUSD", side=OrderSide.BUY, lots=0.1, magic=1, comment=long_iid
        )
        sent = f.sent_requests[-1]["comment"]
        assert len(sent) <= 24
        assert sent == long_iid[-24:]
        assert sent.endswith("v10c5")  # tail keeps the run-tag

    def test_sell_fills_at_bid(self) -> None:
        f = FakeMT5()
        r = _client(f).order_send(instrument="BTCUSD", side=OrderSide.SELL, lots=0.2, magic=1)
        assert r.fill_price == f.bid

    def test_symbol_resolver_applied(self) -> None:
        f = FakeMT5()
        c = _client(f, symbol_resolver=lambda canon: f"{canon}.r")
        c.order_send(instrument="BTCUSD", side=OrderSide.BUY, lots=0.1, magic=1)
        assert f.sent_requests[-1]["symbol"] == "BTCUSD.r"

    def test_rejected_retcode_not_ok(self) -> None:
        f = FakeMT5(send_retcode=10006)  # rejected
        r = _client(f).order_send(instrument="BTCUSD", side=OrderSide.BUY, lots=0.1, magic=1)
        assert r.ok is False
        assert "retcode=10006" in r.reason

    def test_commission_read_from_deal(self) -> None:
        f = FakeMT5()
        r = _client(f).order_send(instrument="BTCUSD", side=OrderSide.BUY, lots=0.1, magic=1)
        assert r.commission == -2.5
        assert r.realized_pnl == 0.0  # no realized PnL on an entry

    def test_commission_not_found_via_order_ticket_filter(self) -> None:
        """The OLD path (history_deals_get(ticket=deal_ticket)) would read 0 here.

        Real MT5 ``ticket=`` filters on the ORDER ticket, so a deal ticket matches
        nothing — the dangerous silent-zero case. The fix looks the deal up by
        position id instead, so commission is found.
        """
        f = FakeMT5()
        # Sanity: querying by the deal ticket as `ticket=` returns no rows (the quirk).
        open_res = _client(f).order_send(instrument="BTCUSD", side=OrderSide.BUY, lots=0.1, magic=1)
        deal_id = f._deals[-1].ticket
        assert f.history_deals_get(ticket=deal_id) == ()  # quirk reproduced
        # But the client still surfaced the real commission (via position lookup).
        assert open_res.commission == -2.5

    def test_commission_falls_back_to_time_window(self) -> None:
        """If position lookup yields nothing, a wide time window finds the deal."""
        f = FakeMT5()
        orig = f.history_deals_get

        def no_position_lookup(*args, **kwargs):
            if "position" in kwargs:
                return ()  # simulate broker where position= returns nothing
            return orig(*args, **kwargs)

        f.history_deals_get = no_position_lookup
        r = _client(f).order_send(instrument="BTCUSD", side=OrderSide.BUY, lots=0.1, magic=1)
        assert r.commission == -2.5

    def test_commission_zero_when_no_deals_anywhere(self) -> None:
        f = FakeMT5()
        f.history_deals_get = lambda *a, **k: ()
        r = _client(f).order_send(instrument="BTCUSD", side=OrderSide.BUY, lots=0.1, magic=1)
        assert r.commission == 0.0
        assert r.realized_pnl == 0.0

    def test_close_reads_realized_pnl_from_deal(self) -> None:
        """A closing deal's realized profit + commission flow into the result."""
        f = FakeMT5()
        f.close_profit = 87.6
        c = _client(f)
        r = c.order_send(instrument="BTCUSD", side=OrderSide.BUY, lots=0.1, magic=1)
        cr = c.close_position(ticket=r.ticket)
        assert cr.ok is True
        assert cr.realized_pnl == 87.6
        assert cr.commission == -2.5


class TestPositionsAndModifyClose:
    def test_positions_get_maps_fields_and_filters_magic(self) -> None:
        f = FakeMT5()
        c = _client(f)
        c.order_send(instrument="BTCUSD", side=OrderSide.BUY, lots=0.1, magic=111)
        c.order_send(instrument="BTCUSD", side=OrderSide.BUY, lots=0.1, magic=222)
        allp = c.positions_get()
        assert len(allp) == 2
        assert allp[0].side == OrderSide.BUY
        only = c.positions_get(magic=111)
        assert len(only) == 1 and only[0].magic == 111

    def test_modify_updates_sl_tp(self) -> None:
        f = FakeMT5()
        c = _client(f)
        r = c.order_send(
            instrument="BTCUSD",
            side=OrderSide.BUY,
            lots=0.1,
            magic=1,
            stop_price=100.0,
            target_price=200.0,
        )
        mr = c.modify_position(ticket=r.ticket, stop_price=150.0)
        assert mr.ok is True
        assert c.positions_get()[0].stop_price == 150.0

    def test_close_removes_position(self) -> None:
        f = FakeMT5()
        c = _client(f)
        r = c.order_send(instrument="BTCUSD", side=OrderSide.BUY, lots=0.1, magic=1)
        cr = c.close_position(ticket=r.ticket)
        assert cr.ok is True
        assert c.positions_get() == []

    def test_modify_unknown_ticket(self) -> None:
        r = _client(FakeMT5()).modify_position(ticket=999, stop_price=1.0)
        assert r.ok is False and r.reason == "unknown_ticket"

    def test_cancel_order(self) -> None:
        r = _client(FakeMT5()).cancel_order(ticket=5)
        assert r.ok is True


class TestAccountInfo:
    def test_account_info_maps(self) -> None:
        info = _client(FakeMT5()).account_info()
        assert info.balance == 100_000.0
        assert info.equity == 100_120.0
        assert info.currency == "USD"

    def test_account_info_none_raises(self) -> None:
        f = FakeMT5()
        f.account_info = lambda: None
        with pytest.raises(BrokerError, match="account_info returned None"):
            _client(f).account_info()
