"""Test helpers — MockAccountHandle + bar factories.

Separated from conftest.py because pytest conftest is not directly
importable by test modules. Conftest handles sys.path bootstrap; this
module hosts the helper classes/functions that tests import.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

# Imports below depend on conftest.py having run sys.path bootstrap first.
# At test collection time pytest loads conftest.py before any test module,
# so platform imports here resolve correctly.

# ---------- Mock AccountHandle (records all calls for assertions) ----------


@dataclass
class RecordedOrder:
    ticket_id: int
    order: Any  # OrderRequest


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
    """Records all place_order / close_position / modify_position calls
    for assertion in tests. Mimics the AccountHandle Protocol shape closely
    enough for V17 strategy use.
    """
    next_ticket: int = 1000
    orders: list[RecordedOrder] = field(default_factory=list)
    closes: list[RecordedClose] = field(default_factory=list)
    modifies: list[RecordedModify] = field(default_factory=list)

    def place_order(self, order):  # noqa: ANN001
        from modules.strategy_harness.account_handle import PendingFill
        ticket = self.next_ticket
        self.next_ticket += 1
        self.orders.append(RecordedOrder(ticket_id=ticket, order=order))
        return PendingFill(
            ticket_id=ticket,
            instrument=order.instrument,
            direction=order.direction,
            lots=order.lots,
        )

    def close_position(self, ticket: int, reason: str, fraction: float = 1.0):
        from modules.strategy_harness import Direction
        from modules.strategy_harness.account_handle import PendingFill
        self.closes.append(RecordedClose(ticket_id=ticket, reason=reason, fraction=fraction))
        return PendingFill(
            ticket_id=ticket, instrument="SOLUSD",
            direction=Direction.LONG, lots=0.1,
        )

    def modify_position(
        self, ticket: int, stop_price: float | None = None,
        target_price: float | None = None, reason: str = "",
    ):
        from modules.strategy_harness import Direction
        from modules.strategy_harness.account_handle import PendingFill
        self.modifies.append(RecordedModify(
            ticket_id=ticket, stop_price=stop_price,
            target_price=target_price, reason=reason,
        ))
        return PendingFill(
            ticket_id=ticket, instrument="SOLUSD",
            direction=Direction.LONG, lots=0.1,
        )


# ---------- Event factories ----------


def make_fill_event(
    *, ticket_id: int = 1234, fill_price: float = 100.0,
    stop_price: float = 99.0, target_price: float = 105.0,
    direction_str: str = "long", lots: float = 0.1,
    fill_time: datetime | None = None,
):
    """Build a FillEvent with sensible defaults for tests."""
    from modules.strategy_harness import Direction
    from modules.strategy_harness.account_handle import FillEvent
    if fill_time is None:
        fill_time = datetime(2026, 1, 1, tzinfo=UTC)
    risk_usd = abs(fill_price - stop_price) * lots * 100  # synthetic
    target_usd = abs(target_price - fill_price) * lots * 100
    return FillEvent(
        ticket_id=ticket_id,
        trade_id=f"trade-{ticket_id}",
        instrument="SOLUSD",
        direction=Direction(direction_str),
        lots=lots,
        fill_price=fill_price,
        fill_time=fill_time,
        stop_price=stop_price,
        target_price=target_price,
        risk_at_entry_usd=risk_usd,
        target_at_entry_usd=target_usd,
        rr_at_entry=target_usd / risk_usd if risk_usd > 0 else 0.0,
        commission_usd=0.0,
        slippage_pips=0.0,
    )


def make_close_event(
    *, ticket_id: int = 1234, exit_price: float = 103.0,
    exit_reason: str = "tp_hit", r_multiple: float = 3.0,
    pnl_usd: float = 30.0,
    exit_time: datetime | None = None,
):
    """Build a CloseEvent with sensible defaults for tests."""
    from modules.strategy_harness.account_handle import CloseEvent
    if exit_time is None:
        exit_time = datetime(2026, 1, 1, 2, tzinfo=UTC)
    return CloseEvent(
        ticket_id=ticket_id,
        trade_id=f"trade-{ticket_id}",
        instrument="SOLUSD",
        exit_price=exit_price,
        exit_time=exit_time,
        exit_reason=exit_reason,
        r_multiple=r_multiple,
        pnl_usd=pnl_usd,
    )


def make_reject_event(*, ticket_id: int = 1234, reason: str = "spread_too_wide"):
    """Build a RejectedSignal with sensible defaults for tests."""
    from modules.strategy_harness.account_handle import RejectedSignal
    return RejectedSignal(
        ticket_id=ticket_id,
        instrument="SOLUSD",
        reason=reason,
    )


# ---------- Bar factory ----------


def make_bar(
    *,
    open_time: datetime,
    timeframe: str,
    open_p: float,
    high: float,
    low: float,
    close: float,
    volume: float = 100.0,
    symbol: str = "SOLUSD",
):
    """Build one Bar. Platform Bar requires all OHLCV + source."""
    from modules.candle_importer.models import Bar, Timeframe
    return Bar(
        symbol=symbol,
        timeframe=Timeframe(timeframe),
        open_time_utc=open_time,
        open=open_p,
        high=high,
        low=low,
        close=close,
        volume=volume,
        source="test",
    )


def make_flat_series(
    *, n: int, timeframe: str, base_price: float = 100.0,
    start: datetime | None = None, step_minutes: int = 5,
    symbol: str = "SOLUSD",
):
    """N flat-ish bars (small range, no drift). Useful for buffer warm-up."""
    if start is None:
        start = datetime(2026, 1, 1, tzinfo=UTC)
    bars = []
    for i in range(n):
        t = start + timedelta(minutes=step_minutes * i)
        bars.append(make_bar(
            open_time=t, timeframe=timeframe,
            open_p=base_price, high=base_price + 0.1, low=base_price - 0.1,
            close=base_price, symbol=symbol,
        ))
    return bars
