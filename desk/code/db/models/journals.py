"""journals.db schema — trade history, pyramid legs, live position mirror.

Doctrine DATABASE.md §2 + §17.5 (paper journal alignment with live).

Writer ownership:
  - Trade / Leg / Position rows for paper-trader instances → paper-trader module
  - Same rows for demo/live instances → future broker-bridge (Phase 6+)
  - Strategy code NEVER writes here directly (Phase 4 design decision)
"""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
)
from sqlalchemy.orm import Mapped, mapped_column

from db.base import JournalsBase
from db.types import UsdMicros


def _utc_now() -> datetime:
    return datetime.now(tz=UTC)


class Trade(JournalsBase):
    """One closed-or-open trade. Denormalized account_type for fast filter
    (paper vs demo vs live) without cross-DB JOIN.
    """

    __tablename__ = "trades"

    trade_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    # Phase 7+ sub-7L (audit fix INT1): the strategy-facing synthetic ticket
    # assigned at place_order time. Persisted so paper-trader restart
    # republishes trade_opened with the SAME ticket the strategy stored in
    # its state.json — without this, recovery re-tickets and strategy's
    # later close_position(old_ticket) fails with unknown_ticket. Default
    # NULL for legacy rows; new rows always carry it.
    ticket_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    instance_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    account_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    account_type: Mapped[str] = mapped_column(String(16), nullable=False)  # paper / demo / live
    magic: Mapped[int] = mapped_column(Integer, nullable=False)

    instrument: Mapped[str] = mapped_column(String(32), nullable=False)
    direction: Mapped[str] = mapped_column(String(8), nullable=False)  # long / short

    # Phase 7+ sub-7h (P10) — order type that produced this trade. Defaults to
    # "market" for backwards compat with rows written before 7h. Strategies
    # using LIMIT/STOP orders will write the actual value; recovery + analytics
    # can group trades by type.
    order_type: Mapped[str] = mapped_column(String(16), nullable=False, default="market")

    # Entry — locked at open, never recomputed (per AccountStateProvider invariant)
    entry_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    entry_price: Mapped[float] = mapped_column(Float, nullable=False)
    entry_size_lots: Mapped[float] = mapped_column(Float, nullable=False)
    stop_price: Mapped[float] = mapped_column(Float, nullable=False)
    target_price: Mapped[float] = mapped_column(Float, nullable=False)
    risk_at_entry_usd: Mapped[float] = mapped_column(UsdMicros(), nullable=False)
    target_at_entry_usd: Mapped[float] = mapped_column(UsdMicros(), nullable=False)
    rr_at_entry: Mapped[float] = mapped_column(Float, nullable=False)

    # Exit
    exit_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    exit_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    exit_reason: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # tp_hit | sl_hit | manual_close | news_force_close | crisis_kill | timeout

    # Result
    r_multiple: Mapped[float | None] = mapped_column(Float, nullable=True)
    pnl_usd: Mapped[float | None] = mapped_column(UsdMicros(), nullable=True)
    pnl_pct_account: Mapped[float | None] = mapped_column(Float, nullable=True)
    costs_usd: Mapped[float] = mapped_column(UsdMicros(), nullable=False, default=0.0)

    status: Mapped[str] = mapped_column(String(16), nullable=False, default="open")
    # open | closed | error

    # Context at entry
    closing_only_at_entry: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    news_window_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    entry_signal_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    extras_json: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utc_now
    )
    last_updated: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utc_now
    )

    __table_args__ = (
        Index("ix_trades_account_type_status", "account_type", "status"),
        Index("ix_trades_instrument_status", "instrument", "status"),
        Index("ix_trades_entry_time", "entry_time"),
    )


class Leg(JournalsBase):
    """One fill within a trade. Pyramid strategies record multiple legs;
    simple strategies record a single leg_number=1 row.
    """

    __tablename__ = "legs"

    leg_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    trade_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("trades.trade_id"), nullable=False, index=True
    )
    leg_number: Mapped[int] = mapped_column(Integer, nullable=False)
    leg_type: Mapped[str] = mapped_column(String(16), nullable=False)
    # initial | add1 | add2 | partial_close | full_close
    fill_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    size_lots: Mapped[float] = mapped_column(Float, nullable=False)
    price: Mapped[float] = mapped_column(Float, nullable=False)
    slippage_pips: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    commission_usd: Mapped[float] = mapped_column(UsdMicros(), nullable=False, default=0.0)


class PendingOrder(JournalsBase):
    """Pending limit/stop order awaiting fill (Phase 7+ sub-7h P10).

    Written by paper-trader when a non-MARKET signal is received; updated
    on STOP trigger + on modify_order_request; deleted when the order fills
    (a Trade row supersedes it), is cancelled, expired, or swept by news.

    MARKET orders are NOT persisted here — they queue in-memory for ~1 bar
    and the worst-case crash effect is "strategy thinks pending but trader
    lost it on restart". This is acceptable for MARKET (the strategy's
    next on_candle will detect missing FillEvent and can re-issue) but NOT
    for LIMIT/STOP which may rest for hours/days.

    Status: "pending" = waiting for fill condition; "triggered" = STOP
    order whose trigger condition met, waiting for next-bar-open fill.
    LIMIT orders never use "triggered" — they go straight from "pending"
    to filled (and the row is deleted).
    """

    __tablename__ = "pending_orders"

    order_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    ticket_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    instance_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    account_id: Mapped[str] = mapped_column(String(64), nullable=False)
    magic: Mapped[int] = mapped_column(Integer, nullable=False)

    instrument: Mapped[str] = mapped_column(String(32), nullable=False)
    direction: Mapped[str] = mapped_column(String(8), nullable=False)
    lots: Mapped[float] = mapped_column(Float, nullable=False)
    stop_price: Mapped[float] = mapped_column(Float, nullable=False)  # post-fill SL
    target_price: Mapped[float] = mapped_column(Float, nullable=False)  # post-fill TP

    order_type: Mapped[str] = mapped_column(String(16), nullable=False)
    # "buy_limit" | "sell_limit" | "buy_stop" | "sell_stop"
    limit_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    stop_trigger_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    expires_after_bars: Mapped[int | None] = mapped_column(Integer, nullable=True)
    max_bars_in_trade: Mapped[int | None] = mapped_column(Integer, nullable=True)

    queued_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    bars_seen_since_queue: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    triggered_at_bar_time: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    # "pending" | "triggered"

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utc_now
    )
    last_updated: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utc_now
    )

    __table_args__ = (Index("ix_pending_orders_instance_status", "instance_id", "status"),)


class Position(JournalsBase):
    """Real-time mirror of broker-side open positions. Refreshed by
    AccountStateProvider on each snapshot tick. Rows deleted when broker
    reports position closed (canonical close lives in `trades` row).
    """

    __tablename__ = "positions"

    position_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    # = broker ticket
    trade_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    account_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    instrument: Mapped[str] = mapped_column(String(32), nullable=False)
    direction: Mapped[str] = mapped_column(String(8), nullable=False)
    size_current_lots: Mapped[float] = mapped_column(Float, nullable=False)
    entry_price_avg: Mapped[float] = mapped_column(Float, nullable=False)
    current_price: Mapped[float] = mapped_column(Float, nullable=False)
    unrealized_pnl_usd: Mapped[float] = mapped_column(UsdMicros(), nullable=False)
    last_synced: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utc_now
    )
