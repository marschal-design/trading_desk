"""Mt5BrokerClient — the real MetaTrader5 implementation of the BrokerClient seam
(Phase 9.E step 9).

This is the ONLY place the MetaTrader5 package is touched for execution. It maps our
broker-neutral types ↔ MT5's request dicts / named-tuples / retcodes, and reads REAL
fill price + commission + swap + realized PnL from the broker deal (decision #6 — never
self-computed).

CI-testability (Stijn's choice, L1 of the validation ladder): the MT5 module is INJECTED.
By default it's a lazy `import MetaTrader5`; tests pass a fake module exposing the same
surface (initialize / order_send / positions_get / account_info / history_deals_get /
symbol_info_tick / last_error / constants). So field-mapping / retcode-handling / error-
wrapping are proven deterministically before any real terminal (that's L3, in 9.G).

Symbol mapping: strategies use canonical names (BTCUSD); MT5 wants the broker name. A
`symbol_resolver(canonical) -> broker_name` callback is injected (default: identity), so
the catalog mapping plugs in without coupling this client to symbol_catalog.

One Mt5BrokerClient == one account × terminal == one mt5.initialize() per PROCESS — it
lives in the per-account execution subprocess (ExecutionSupervisor), honouring MT5's
one-connection-per-process rule.
"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from .broker_client import (
    BrokerAccountInfo,
    BrokerError,
    BrokerOrderResult,
    BrokerPosition,
    OrderSide,
)

_log = logging.getLogger(__name__)


class Mt5BrokerClient:
    """Real MT5 BrokerClient. SDK injected for CI (default: lazy `import MetaTrader5`)."""

    def __init__(
        self,
        *,
        account_id: str,
        exe_path: str | None = None,
        login: int | None = None,
        password: str | None = None,
        server: str | None = None,
        mt5: Any = None,  # noqa: ANN401 — the MetaTrader5 module or a fake
        symbol_resolver: Callable[[str], str] | None = None,
        deviation: int = 20,  # max price slippage in points for order_send
    ) -> None:
        self._account_id = account_id
        self._exe_path = exe_path
        self._login = login
        self._password = password
        self._server = server
        self._mt5 = mt5  # if None, resolved lazily in connect()
        self._resolve = symbol_resolver or (lambda s: s)
        self._deviation = deviation
        self._connected = False

    @property
    def account_id(self) -> str:
        return self._account_id

    # ---------- Connection ----------

    def _sdk(self) -> Any:  # noqa: ANN401
        if self._mt5 is None:
            try:
                import MetaTrader5 as mt5  # local import — only when really needed
            except ImportError as e:  # pragma: no cover
                raise BrokerError(
                    "MetaTrader5 package not installed",
                    context={"account_id": self._account_id},
                    cause=e,
                ) from e
            self._mt5 = mt5
        return self._mt5

    def connect(self) -> None:
        mt5 = self._sdk()
        if self._connected and mt5.terminal_info() is not None:
            return
        kwargs: dict = {"portable": True, "timeout": 30000}
        if self._exe_path:
            kwargs["path"] = self._exe_path
        if self._login is not None:
            kwargs.update(login=self._login, password=self._password, server=self._server)
        if not mt5.initialize(**kwargs):
            raise BrokerError(
                f"mt5.initialize failed: {mt5.last_error()}",
                context={"account_id": self._account_id, "server": self._server},
            )
        self._connected = True
        _log.info("Mt5BrokerClient connected: account=%s server=%s", self._account_id, self._server)

    def close(self) -> None:
        if self._mt5 is not None:
            with contextlib.suppress(Exception):
                self._mt5.shutdown()
        self._connected = False

    # ---------- Orders ----------

    def order_send(
        self,
        *,
        instrument: str,
        side: OrderSide,
        lots: float,
        magic: int,
        stop_price: float | None = None,
        target_price: float | None = None,
        comment: str = "",
    ) -> BrokerOrderResult:
        mt5 = self._sdk()
        symbol = self._resolve(instrument)
        self._ensure_symbol(mt5, symbol)  # add to Market Watch so ticks/orders work
        order_type = mt5.ORDER_TYPE_BUY if side == OrderSide.BUY else mt5.ORDER_TYPE_SELL
        tick = mt5.symbol_info_tick(symbol)
        if tick is None:
            raise BrokerError(
                f"no tick for {symbol}: {mt5.last_error()}",
                context={"account_id": self._account_id, "symbol": symbol},
            )
        price = tick.ask if side == OrderSide.BUY else tick.bid
        request = {
            "action": mt5.TRADE_ACTION_DEAL,
            "symbol": symbol,
            "volume": float(lots),
            "type": order_type,
            "price": price,
            "deviation": self._deviation,
            "magic": int(magic),
            # MT5's effective comment limit is < 31 on this IC Markets build (31 → "Invalid
            # comment argument", 24 is fine). Keep the meaningful TAIL (account + run_tag) —
            # the magic is the real attribution, the comment is for human eyes in the terminal.
            "comment": comment[-24:],
            "type_time": mt5.ORDER_TIME_GTC,
            "type_filling": mt5.ORDER_FILLING_IOC,
        }
        if stop_price is not None:
            request["sl"] = float(stop_price)
        if target_price is not None:
            request["tp"] = float(target_price)
        result = mt5.order_send(request)
        return self._result_from_send(mt5, result, fallback_price=price, lots=lots)

    def modify_position(
        self, *, ticket: int, stop_price: float | None = None, target_price: float | None = None
    ) -> BrokerOrderResult:
        mt5 = self._sdk()
        pos = self._find_position(mt5, ticket)
        if pos is None:
            return BrokerOrderResult(ok=False, ticket=ticket, reason="unknown_ticket")
        request = {
            "action": mt5.TRADE_ACTION_SLTP,
            "symbol": pos.symbol,
            "position": ticket,
            "sl": float(stop_price) if stop_price is not None else pos.sl,
            "tp": float(target_price) if target_price is not None else pos.tp,
        }
        result = mt5.order_send(request)
        ok = result is not None and result.retcode == mt5.TRADE_RETCODE_DONE
        return BrokerOrderResult(ok=ok, ticket=ticket, reason="" if ok else _retmsg(result))

    def close_position(self, *, ticket: int, lots: float | None = None) -> BrokerOrderResult:
        mt5 = self._sdk()
        pos = self._find_position(mt5, ticket)
        if pos is None:
            return BrokerOrderResult(ok=False, ticket=ticket, reason="unknown_ticket")
        # Closing side is the opposite of the position side.
        close_type = (
            mt5.ORDER_TYPE_SELL if pos.type == mt5.POSITION_TYPE_BUY else mt5.ORDER_TYPE_BUY
        )
        tick = mt5.symbol_info_tick(pos.symbol)
        price = tick.bid if pos.type == mt5.POSITION_TYPE_BUY else tick.ask
        volume = float(lots) if lots is not None else float(pos.volume)
        request = {
            "action": mt5.TRADE_ACTION_DEAL,
            "symbol": pos.symbol,
            "volume": volume,
            "type": close_type,
            "position": ticket,
            "price": price,
            "deviation": self._deviation,
            "magic": int(pos.magic),
            "type_time": mt5.ORDER_TIME_GTC,
            "type_filling": mt5.ORDER_FILLING_IOC,
        }
        result = mt5.order_send(request)
        # The realized PnL of a CLOSE lives on the closing deal of THIS position —
        # pass the position id (not result.order, which is the closing-order id).
        return self._result_from_send(
            mt5, result, fallback_price=price, lots=volume, position_id=ticket
        )

    def cancel_order(self, *, ticket: int) -> BrokerOrderResult:
        mt5 = self._sdk()
        request = {"action": mt5.TRADE_ACTION_REMOVE, "order": ticket}
        result = mt5.order_send(request)
        ok = result is not None and result.retcode == mt5.TRADE_RETCODE_DONE
        return BrokerOrderResult(ok=ok, ticket=ticket, reason="" if ok else _retmsg(result))

    # ---------- Reads ----------

    def positions_get(self, *, magic: int | None = None) -> list[BrokerPosition]:
        mt5 = self._sdk()
        raw = mt5.positions_get()
        if raw is None:
            return []
        out: list[BrokerPosition] = []
        for p in raw:
            if magic is not None and p.magic != magic:
                continue
            side = OrderSide.BUY if p.type == mt5.POSITION_TYPE_BUY else OrderSide.SELL
            opened = _epoch_to_dt(getattr(p, "time", None))
            out.append(
                BrokerPosition(
                    ticket=p.ticket,
                    magic=p.magic,
                    instrument=p.symbol,
                    side=side,
                    lots=p.volume,
                    entry_price=p.price_open,
                    stop_price=p.sl,
                    target_price=p.tp,
                    opened_at=opened,
                )
            )
        return out

    def account_info(self) -> BrokerAccountInfo:
        mt5 = self._sdk()
        info = mt5.account_info()
        if info is None:
            raise BrokerError(
                f"account_info returned None: {mt5.last_error()}",
                context={"account_id": self._account_id},
            )
        return BrokerAccountInfo(
            account_id=self._account_id,
            balance=info.balance,
            equity=info.equity,
            margin=getattr(info, "margin", 0.0),
            free_margin=getattr(info, "margin_free", 0.0),
            margin_level_pct=getattr(info, "margin_level", 0.0),
            currency=getattr(info, "currency", "USD"),
        )

    def margin_required(self, *, instrument: str, side: OrderSide, lots: float) -> float | None:
        mt5 = self._sdk()
        self._ensure_symbol(mt5, instrument)
        tick = mt5.symbol_info_tick(instrument)
        if tick is None:
            return None
        price = tick.ask if side == OrderSide.BUY else tick.bid
        order_type = mt5.ORDER_TYPE_BUY if side == OrderSide.BUY else mt5.ORDER_TYPE_SELL
        margin = mt5.order_calc_margin(order_type, instrument, lots, price)
        return float(margin) if margin is not None else None

    # ---------- Internals ----------

    def _result_from_send(
        self,
        mt5: Any,
        result: Any,
        *,
        fallback_price: float,
        lots: float,  # noqa: ANN401
        position_id: int | None = None,
    ) -> BrokerOrderResult:
        if result is None:
            return BrokerOrderResult(
                ok=False, ticket=None, reason=f"order_send None: {mt5.last_error()}"
            )
        if result.retcode != mt5.TRADE_RETCODE_DONE:
            return BrokerOrderResult(
                ok=False, ticket=getattr(result, "order", None), reason=_retmsg(result)
            )
        # Real fill data: prefer the deal's price/volume; fall back to request price.
        deal_ticket = getattr(result, "deal", 0)
        fill_price = getattr(result, "price", None) or fallback_price
        filled = getattr(result, "volume", None) or lots
        # Position ticket: for an OPEN, the new position id == result.order; for a CLOSE the
        # caller passes the existing position_id (result.order is the closing-order id, which
        # history_deals_get(position=...) would not match → realized PnL read as 0).
        ticket = getattr(result, "order", None) or deal_ticket
        pos_id = position_id if position_id is not None else ticket
        commission, realized = (
            self._deal_economics(mt5, deal_ticket=deal_ticket, position_id=pos_id)
            if deal_ticket
            else (0.0, 0.0)
        )
        return BrokerOrderResult(
            ok=True,
            ticket=int(ticket) if ticket else None,
            fill_price=fill_price,
            fill_time=datetime.now(tz=UTC),
            filled_lots=filled,
            commission=commission,
            realized_pnl=realized,
        )

    def _ensure_symbol(self, mt5: Any, symbol: str) -> None:  # noqa: ANN401
        """Add the symbol to Market Watch if known-but-hidden. A symbol that isn't
        `visible` returns no tick (the IC Markets default for crypto CFDs) → order_send
        would fail with 'no tick'. Idempotent + cheap."""
        info = mt5.symbol_info(symbol)
        if info is not None and not getattr(info, "visible", True):
            mt5.symbol_select(symbol, True)

    def _deal_economics(
        self,
        mt5: Any,
        *,
        deal_ticket: int,
        position_id: int | None,  # noqa: ANN401
    ) -> tuple[float, float]:
        """Return (commission+swap, realized_pnl) of the executed deal (decision #6).

        Realized PnL is 0.0 on an entry deal; a closing deal carries the realized
        profit. Robust to two real-MT5 quirks the live 9.G probe exposed:
        - ``history_deals_get(ticket=X)`` filters on the ORDER ticket, NOT the deal
          ticket, so passing a deal ticket can silently return nothing (costs read
          as 0 while real money moved — the dangerous case for analytics).
        - a narrow time window can miss a deal that settles a beat after the send.

        We locate the deal by position id first (the precise MT5 idiom), fall back
        to a WIDE time window around the fill, and read the deal whose ticket matches.
        """
        for d in self._candidate_deals(mt5, position_id=position_id):
            if getattr(d, "ticket", None) == deal_ticket:
                costs = float(getattr(d, "commission", 0.0)) + float(getattr(d, "swap", 0.0))
                return costs, float(getattr(d, "profit", 0.0))
        return 0.0, 0.0

    def _candidate_deals(self, mt5: Any, *, position_id: int | None) -> list:  # noqa: ANN401
        """Deals that may carry our fill's costs — by position id, else a wide window."""
        if position_id:
            try:
                by_pos = mt5.history_deals_get(position=position_id)
            except Exception:  # noqa: BLE001
                by_pos = None
            if by_pos:
                return list(by_pos)
        now = datetime.now(tz=UTC)
        try:
            window = mt5.history_deals_get(now - timedelta(days=1), now + timedelta(hours=1))
        except Exception:  # noqa: BLE001
            return []
        return list(window or [])

    def _find_position(self, mt5: Any, ticket: int):  # noqa: ANN001,ANN202,ANN401
        raw = mt5.positions_get(ticket=ticket)
        if raw:
            return raw[0]
        raw = mt5.positions_get()  # fallback: scan
        for p in raw or []:
            if p.ticket == ticket:
                return p
        return None


def _retmsg(result: Any) -> str:  # noqa: ANN401
    if result is None:
        return "no_result"
    return f"retcode={getattr(result, 'retcode', '?')} {getattr(result, 'comment', '')}".strip()


def _epoch_to_dt(epoch) -> datetime | None:  # noqa: ANN001
    if not epoch:
        return None
    try:
        return datetime.fromtimestamp(int(epoch), tz=UTC)
    except (ValueError, OSError, OverflowError):
        return None
