"""Test helpers — MockAccountHandle + bar/event factories (mirrors V17)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

_SYM = "BTCUSD"


@dataclass
class RecordedOrder:
    ticket_id: int
    order: Any


@dataclass
class RecordedClose:
    ticket_id: int
    reason: str
    fraction: float


@dataclass
class RecordedModify:
    ticket_id: int
    stop_price: float | None
    target_price: float | None
    reason: str


@dataclass
class MockAccountHandle:
    next_ticket: int = 1000
    orders: list[RecordedOrder] = field(default_factory=list)
    closes: list[RecordedClose] = field(default_factory=list)
    modifies: list[RecordedModify] = field(default_factory=list)

    def place_order(self, order):  # noqa: ANN001
        from modules.strategy_harness.account_handle import PendingFill
        ticket = self.next_ticket
        self.next_ticket += 1
        self.orders.append(RecordedOrder(ticket_id=ticket, order=order))
        return PendingFill(ticket_id=ticket, instrument=order.instrument,
                           direction=order.direction, lots=order.lots)

    def close_position(self, ticket: int, reason: str, fraction: float = 1.0):
        from modules.strategy_harness import Direction
        from modules.strategy_harness.account_handle import PendingFill
        self.closes.append(RecordedClose(ticket_id=ticket, reason=reason, fraction=fraction))
        return PendingFill(ticket_id=ticket, instrument=_SYM, direction=Direction.LONG, lots=1.0)

    def modify_position(self, ticket: int, stop_price: float | None = None,
                        target_price: float | None = None, reason: str = ""):
        from modules.strategy_harness import Direction
        from modules.strategy_harness.account_handle import PendingFill
        self.modifies.append(RecordedModify(ticket_id=ticket, stop_price=stop_price,
                                            target_price=target_price, reason=reason))
        return PendingFill(ticket_id=ticket, instrument=_SYM, direction=Direction.LONG, lots=1.0)


def make_fill_event(*, ticket_id: int = 1000, fill_price: float = 100.0,
                    stop_price: float = 99.0, target_price: float = 102.0,
                    direction_str: str = "long", lots: float = 1.0,
                    fill_time: datetime | None = None):
    from modules.strategy_harness import Direction
    from modules.strategy_harness.account_handle import FillEvent
    if fill_time is None:
        fill_time = datetime(2026, 1, 1, tzinfo=UTC)
    risk_usd = abs(fill_price - stop_price) * lots * 100
    target_usd = abs(target_price - fill_price) * lots * 100
    return FillEvent(
        ticket_id=ticket_id, trade_id=f"trade-{ticket_id}", instrument=_SYM,
        direction=Direction(direction_str), lots=lots, fill_price=fill_price,
        fill_time=fill_time, stop_price=stop_price, target_price=target_price,
        risk_at_entry_usd=risk_usd, target_at_entry_usd=target_usd,
        rr_at_entry=target_usd / risk_usd if risk_usd > 0 else 0.0,
        commission_usd=0.0, slippage_pips=0.0,
    )


def make_close_event(*, ticket_id: int = 1000, exit_price: float = 102.0,
                     exit_reason: str = "tp", r_multiple: float = 2.0,
                     pnl_usd: float = 20.0, exit_time: datetime | None = None):
    from modules.strategy_harness.account_handle import CloseEvent
    if exit_time is None:
        exit_time = datetime(2026, 1, 1, 4, tzinfo=UTC)
    return CloseEvent(
        ticket_id=ticket_id, trade_id=f"trade-{ticket_id}", instrument=_SYM,
        exit_price=exit_price, exit_time=exit_time, exit_reason=exit_reason,
        r_multiple=r_multiple, pnl_usd=pnl_usd,
    )


def make_reject_event(*, ticket_id: int = 1000, reason: str = "spread_too_wide"):
    from modules.strategy_harness.account_handle import RejectedSignal
    return RejectedSignal(ticket_id=ticket_id, instrument=_SYM, reason=reason)


def make_bar(*, open_time: datetime, timeframe: str, open_p: float, high: float,
             low: float, close: float, volume: float = 100.0, symbol: str = _SYM):
    from modules.candle_importer.models import Bar, Timeframe
    return Bar(symbol=symbol, timeframe=Timeframe(timeframe), open_time_utc=open_time,
               open=open_p, high=high, low=low, close=close, volume=volume, source="test")


def make_flat_series(*, n: int, timeframe: str, base_price: float = 100.0,
                     start: datetime | None = None, step_minutes: int = 15,
                     symbol: str = _SYM):
    if start is None:
        start = datetime(2026, 1, 1, tzinfo=UTC)
    return [
        make_bar(open_time=start + timedelta(minutes=step_minutes * i), timeframe=timeframe,
                 open_p=base_price, high=base_price + 0.1, low=base_price - 0.1,
                 close=base_price, symbol=symbol)
        for i in range(n)
    ]
