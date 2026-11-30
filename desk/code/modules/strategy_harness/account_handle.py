"""AccountHandle — pluggable execution abstraction for strategies.

Same Protocol works for:
  - BusAccountHandle (Phase 6d+): publishes strategy.signal.<id> via bus,
    delegates fill engine + journals.trades writes to PaperTraderWinglet
  - PaperAccountHandle (Phase 4 — deprecated post-6d.5): in-process
    simulator. Kept temporarily until PaperTraderWinglet replaces it.
  - LiveAccountHandle (Phase 7+): MT5 via terminal-manager

Strategies type-hint against this Protocol and never know which
implementation they're talking to. Per doctrine §4 pluggable abstractions.

### Interface version 2 (BREAKING change, Phase 6d.3)

`place_order` no longer returns a synchronous Fill. It returns a
`PendingFill` marker; the actual fill price + time arrive later via
`Strategy.on_position_update(FillEvent)`. Same for rejection
(`RejectedSignal`) and closure (`CloseEvent`). Strategies MUST implement
`on_position_update(event)` as a required ABC method to receive these.

Rationale: paper-trader now lives in its own winglet (MUSTDO #1b/§17.2
closed in 6d.4) which executes fills at next-bar-open over the bus. The
strategy can't synchronously await a bus round-trip from inside its
`on_candle` handler, so the protocol becomes fire-and-forget with
callback.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Protocol, runtime_checkable


class Direction(StrEnum):
    LONG = "long"
    SHORT = "short"


class OrderType(StrEnum):
    """Phase 7+ sub-7h (P10) — order placement type.

    MARKET: fill at next-bar-open + slippage (existing behaviour, default).
    BUY_LIMIT / SELL_LIMIT: rest at `limit_price`; fill exactly at limit_price
        on the first bar where price touches limit (BUY: bar.low <= limit;
        SELL: bar.high >= limit). Eligibility requires bar.open_time >
        queued_at to avoid look-ahead.
    BUY_STOP / SELL_STOP: rest at `stop_trigger_price`; once triggered
        (BUY: bar.high >= trigger; SELL: bar.low <= trigger) the order
        becomes a MARKET and fills at next-bar-open + slippage. Same
        no-look-ahead bar-eligibility rule.

    Strategies declaring non-MARKET MUST also set the matching price field
    or `OrderRequest.__post_init__` raises ValueError on construction.
    """

    MARKET = "market"
    BUY_LIMIT = "buy_limit"
    SELL_LIMIT = "sell_limit"
    BUY_STOP = "buy_stop"
    SELL_STOP = "sell_stop"


@dataclass(frozen=True)
class OrderRequest:
    """Strategy → handle: I want to open this position."""

    instrument: str
    direction: Direction
    lots: float
    stop_price: float
    target_price: float
    # Strategy may compute these for downstream invariant locking; handle
    # can override with broker-actual values on fill.
    risk_at_entry_usd: float | None = None
    target_at_entry_usd: float | None = None
    # Phase 7+ (P3): if set, paper-trader/broker auto-closes the position
    # with exit_reason="time_stop" after this many bars of the instrument's
    # primary timeframe have elapsed since fill. None = no time limit.
    max_bars_in_trade: int | None = None
    # Phase 7+ (P2): if set, BusAccountHandle gate + paper-trader fill check
    # the latest cached quote (from quote-importer) and reject with
    # reason="spread_too_wide" if current spread > max_spread_pips, or
    # reason="quote_stale" if no quote received within last 5s.
    # None = no spread check (default; backwards-compatible for strats that
    # don't care about spread protection).
    max_spread_pips: float | None = None
    # Phase 7+ sub-7h (P10): order placement type. Defaults preserve MARKET
    # semantics so all existing OrderRequest callers stay non-breaking.
    order_type: OrderType = OrderType.MARKET
    # Required for BUY_LIMIT / SELL_LIMIT, must be None for other types.
    # Paper-trader fills exactly at this price when the bar touches it
    # (BUY: bar.low <= limit_price; SELL: bar.high >= limit_price).
    limit_price: float | None = None
    # Required for BUY_STOP / SELL_STOP, must be None for other types.
    # Triggers the order once price crosses (BUY: bar.high >= trigger;
    # SELL: bar.low <= trigger). Triggered order becomes MARKET and fills
    # at next-bar-open + slippage.
    stop_trigger_price: float | None = None
    # Optional expiry for pending limit/stop orders. If `expires_after_bars`
    # bars elapse without fill, paper-trader cancels and emits
    # `strategy.trade_rejected` with reason="order_expired". None = no expiry
    # (rests indefinitely until fill, cancellation, or news_cancelled sweep).
    # Ignored for MARKET — MARKET fills next bar or it's an error.
    expires_after_bars: int | None = None
    # Phase 10 (#15): the strategy's reference entry price, used by the platform's
    # central RiskGovernor to size lots from risk% × balance ÷ |est_entry − stop|
    # BEFORE the (market) fill price is known. Optional — the handle falls back to
    # the limit price / latest quote, and fails closed if no reference is available.
    est_entry_price: float | None = None
    # For paper-trader fill timing: handle decides next-bar-open vs immediate.
    extras: dict = field(default_factory=dict)

    def __post_init__(self) -> None:
        """Validate order_type ↔ price-field combinations.

        Locked design (PHASE7_7H_PLAN.md decision 1+2):
        - LIMIT orders require limit_price, must NOT have stop_trigger_price
        - STOP orders require stop_trigger_price, must NOT have limit_price
        - MARKET must have neither
        - expires_after_bars only meaningful for non-MARKET; tolerated but
          ignored on MARKET (we don't raise — preserves call-site ergonomics
          for callers that pass a generic default expiry).
        """
        is_limit = self.order_type in (OrderType.BUY_LIMIT, OrderType.SELL_LIMIT)
        is_stop = self.order_type in (OrderType.BUY_STOP, OrderType.SELL_STOP)

        if is_limit:
            if self.limit_price is None:
                raise ValueError(f"{self.order_type.value} requires limit_price")
            if self.stop_trigger_price is not None:
                raise ValueError(f"{self.order_type.value} must not set stop_trigger_price")
        elif is_stop:
            if self.stop_trigger_price is None:
                raise ValueError(f"{self.order_type.value} requires stop_trigger_price")
            if self.limit_price is not None:
                raise ValueError(f"{self.order_type.value} must not set limit_price")
        else:
            # MARKET — neither field allowed
            if self.limit_price is not None:
                raise ValueError("MARKET order must not set limit_price")
            if self.stop_trigger_price is not None:
                raise ValueError("MARKET order must not set stop_trigger_price")

        # Direction ↔ order_type sanity check (catches `OrderType.BUY_LIMIT`
        # paired with `Direction.SHORT` — a common typo)
        if (
            self.order_type in (OrderType.BUY_LIMIT, OrderType.BUY_STOP)
            and self.direction != Direction.LONG
        ):
            raise ValueError(
                f"{self.order_type.value} requires direction=LONG, got {self.direction.value}"
            )
        if (
            self.order_type in (OrderType.SELL_LIMIT, OrderType.SELL_STOP)
            and self.direction != Direction.SHORT
        ):
            raise ValueError(
                f"{self.order_type.value} requires direction=SHORT, got {self.direction.value}"
            )


# ---------- v2 (Phase 6d.3+) types: fire-and-forget + async callback ----------


@dataclass(frozen=True)
class PendingFill:
    """Handle → strategy (synchronous from place_order): order accepted,
    fill will follow.

    The strategy stores `ticket_id` to correlate with the FillEvent that
    arrives later via on_position_update. If the handle ends up rejecting
    the order (gate fail, spread too wide, etc.) the strategy receives a
    `RejectedSignal` with the same `ticket_id` instead.
    """

    ticket_id: int
    instrument: str
    direction: Direction
    lots: float


@dataclass(frozen=True)
class FillEvent:
    """Order has filled. Delivered to strategy via on_position_update."""

    ticket_id: int  # same id as the PendingFill returned by place_order
    trade_id: str
    instrument: str
    direction: Direction
    lots: float
    fill_price: float
    fill_time: datetime
    stop_price: float
    target_price: float
    # Locked-at-entry economics (per AccountStateProvider invariant)
    risk_at_entry_usd: float
    target_at_entry_usd: float
    rr_at_entry: float
    commission_usd: float
    slippage_pips: float


@dataclass(frozen=True)
class CloseEvent:
    """Position closed (SL/TP/manual/crisis). Delivered via on_position_update."""

    ticket_id: int
    trade_id: str
    instrument: str
    exit_price: float
    exit_time: datetime
    exit_reason: str  # tp_hit | sl_hit | manual_close | news_force_close | crisis_kill | timeout
    r_multiple: float
    pnl_usd: float


@dataclass(frozen=True)
class PartialCloseEvent:
    """Position partially closed — fraction of lots taken off, rest remains open.

    Delivered via on_position_update. Strategy uses this to update its own
    bookkeeping (e.g. flip `partial_taken_at_tp1` bool, then immediately call
    `modify_position(ticket, stop_price=entry_price)` to move SL to BE).

    Note: `ticket_id` remains the same as the original open — the remainder
    keeps the original ticket. Strategy should NOT pop the ticket from its
    open-position state on PartialCloseEvent (only on full CloseEvent).
    """

    ticket_id: int
    trade_id: str
    instrument: str
    fraction_closed: float  # 0.0-1.0 — what portion of original lots was closed
    closed_lots: float  # absolute lots taken off
    remaining_lots: float  # absolute lots still open
    exit_price: float
    exit_time: datetime
    reason: str  # partial_tp1 | partial_scale_out | manual_partial | ...
    partial_pnl_usd: float  # realized PnL on the closed portion
    partial_r_multiple: float  # R-multiple on closed portion relative to risk_at_entry


@dataclass(frozen=True)
class ModifyAckEvent:
    """OPEN position stop/target was modified. Delivered via on_position_update.

    Strategy receives this as confirmation that its `modify_position` request
    landed. Carries the NEW values (None means that field was not modified).
    Strategy may use this to update its own cached SL/TP if it tracks them.
    """

    ticket_id: int
    trade_id: str
    instrument: str
    new_stop_price: float | None  # None = unchanged
    new_target_price: float | None  # None = unchanged
    modified_at: datetime
    reason: str = ""  # be_move | trailing_update | manual_modify | ...


@dataclass(frozen=True)
class OrderModifyAckEvent:
    """PENDING order parameters were modified. Delivered via on_position_update.

    Phase 7+ sub-7h (P10). Distinct from `ModifyAckEvent` which targets OPEN
    positions: `OrderModifyAckEvent` confirms a change to a pending
    LIMIT/STOP order that has not yet filled. Strategy uses this to keep its
    own pending-order bookkeeping in sync.

    Carries the NEW values for each modifiable field; None means the field
    was not changed in this modify call (NOT "set to None"). Paper-trader
    has already validated the field combination against the order's
    order_type before emitting this event — a strategy that receives the
    ack can trust the cached state is now consistent.
    """

    ticket_id: int
    instrument: str
    new_limit_price: float | None
    new_stop_trigger_price: float | None
    new_stop_price: float | None  # post-fill SL placement
    new_target_price: float | None  # post-fill TP placement
    new_expires_after_bars: int | None
    modified_at: datetime
    reason: str = ""


@dataclass(frozen=True)
class ConsultDecision:
    """Result of a Claude pre-trade or active-trade consult.

    Phase 7+ (P5). Returned synchronously from `StrategyBase.claude_consult`.
    Sources:
      - "claude": fresh subprocess call
      - "cache": served from cache.db (TTL not yet expired)
      - "fallback_timeout": Claude subprocess timed out, used configured fallback
      - "fallback_disabled": strategy has claude_consults.<type>.enabled=false,
        returned immediate approval without any consult attempt
      - "fallback_error": subprocess crashed / returned malformed output,
        used configured fallback
    """

    approved: bool
    reason: str
    confidence: float | None
    source: str
    latency_ms: int


@dataclass(frozen=True)
class NewsEvent:
    """Informational news event dispatched to strategy.on_news_event when a
    restricted event's no-trade window opens (typically T-70min for FTMO).

    Platform handles the actual auto-close + cancel-pending — strategies use
    this hook only for state-reflection + post-news re-arm logic.
    """

    event_id: str
    event_name: str
    impact: str  # "high" | "medium" | "low"
    currencies: tuple[str, ...]  # affected currency codes, e.g. ("USD",)
    scheduled_at: datetime  # event time (UTC)
    seconds_until: int  # event seconds_until at dispatch time (negative if past)
    is_restricted: bool  # FTMO restricted-event flag
    restriction_window_start: datetime  # typically T-70min
    restriction_window_end: datetime  # typically T+30min


@dataclass(frozen=True)
class RejectedSignal:
    """Order rejected before fill (compliance gate, paper-trader veto, etc.).
    Delivered via on_position_update.
    """

    ticket_id: int  # the would-be ticket — for strategy correlation
    instrument: str
    reason: str  # spread_too_wide | news_restricted | dd_breach | crisis_locked | gate_failed
    detail: str = ""


# Discriminated union — strategies dispatch on isinstance() in on_position_update.
# v2 baseline: FillEvent | CloseEvent | RejectedSignal.
# v2 additive (non-breaking): PartialCloseEvent + ModifyAckEvent — strategies
# that don't handle these simply don't react to them (no contract break).
# 7h additive: OrderModifyAckEvent for pending-order modifications.
PositionUpdateEvent = (
    FillEvent
    | CloseEvent
    | PartialCloseEvent
    | ModifyAckEvent
    | OrderModifyAckEvent
    | RejectedSignal
)


@dataclass(frozen=True)
class PositionInfo:
    """Snapshot of one open position from broker / paper sim."""

    ticket: int
    trade_id: str | None
    instrument: str
    direction: Direction
    lots: float
    entry_price: float
    current_price: float
    stop_price: float
    target_price: float
    unrealized_pnl_usd: float
    opened_at: datetime


@dataclass(frozen=True)
class AccountInfo:
    """Snapshot of account financial state."""

    account_id: str
    balance: float
    equity: float
    margin: float
    free_margin: float
    margin_level_pct: float
    floating_pnl_usd: float
    open_positions_count: int
    snapshot_time: datetime


@runtime_checkable
class AccountHandle(Protocol):
    """Execution abstraction. Strategy code only touches this Protocol.

    Interface version 2 (Phase 6d.3+):
      - place_order returns PendingFill. The actual fill price + time
        arrive via Strategy.on_position_update(FillEvent).
      - close_position also returns PendingFill (aligned 6d.5). The
        CloseEvent arrives via on_position_update.
      - Rejections arrive via on_position_update(RejectedSignal).
    """

    @property
    def account_id(self) -> str: ...

    @property
    def account_type(self) -> str:
        """paper | demo | live"""
        ...

    def place_order(self, order: OrderRequest) -> PendingFill:
        """Submit an open-order request. Returns a PendingFill marker
        synchronously; the strategy stores `ticket_id` and waits for the
        FillEvent (or RejectedSignal) to arrive via on_position_update.

        Does NOT block on fill latency — the strategy can return from
        on_candle immediately.
        """
        ...

    def close_position(self, ticket: int, reason: str, fraction: float = 1.0) -> PendingFill:
        """Submit a close request. Returns a PendingFill marker; the actual
        CloseEvent (or PartialCloseEvent if fraction < 1.0) arrives via
        Strategy.on_position_update.

        Args:
            ticket: position ticket to close.
            reason: free-text exit reason (tp_hit | sl_hit | partial_tp1 | ...).
            fraction: portion of original lots to close, 0 < fraction <= 1.0.
                Default 1.0 = full close → CloseEvent (backwards-compatible).
                <1.0 = partial close → PartialCloseEvent; position remains
                open with `lots * (1 - fraction)` remaining.

        Phase 6d.5: aligned with place_order's async semantics. v1 Fill | Reject
        return was eliminated in this sub-phase — close is now fully event-driven.
        Phase 7+: fraction parameter added (additive non-breaking) for partial
        exits — supports strategies that scale out (V17 SOL Liquidity Sweep
        Reversion + future multi-leg-exit strategies).
        """
        ...

    def modify_position(
        self,
        ticket: int,
        stop_price: float | None = None,
        target_price: float | None = None,
        partial_tp_price: float | None = None,
        partial_tp_fraction: float | None = None,
        move_sl_to_be_after_partial: bool | None = None,
        reason: str = "",
    ) -> PendingFill:
        """Submit a modify request to change SL/TP and/or register a partial-TP.

        Returns a PendingFill marker; the actual ModifyAckEvent arrives via
        Strategy.on_position_update once the broker (or paper-trader) confirms.

        Args:
            ticket: position ticket to modify.
            stop_price: new SL price, or None to leave unchanged.
            target_price: new TP price, or None to leave unchanged.
            partial_tp_price: register an engine-native partial-TP at this price.
                When the price is touched intrabar, the fill engine closes
                `partial_tp_fraction` of the position (checked BEFORE SL/TP,
                mirroring research `_check_exit` ordering) and — if
                `move_sl_to_be_after_partial` — moves SL to the entry price.
                None = leave any existing registration unchanged.
            partial_tp_fraction: fraction (0..1) to close at the partial-TP.
            move_sl_to_be_after_partial: move SL to entry once the partial fills.
            reason: free-text reason (be_move | trailing_update | fill_anchor | ...).

        Phase 7+: SL/TP modify for break-even moves + trailing stops.
        Phase 9 (MUSTDO #13): the partial-TP fields. On the live MT5 path (a
        hedging account — exact-price partial-close is not natively orderable)
        the broker bridge fills the partial at MARKET on the candle that touches
        `partial_tp_price`; the paper-trader fills it at the exact price. R is
        always relative to the FIXED risk-at-entry, never a BE-moved stop.
        """
        ...

    def cancel_order(self, ticket: int, reason: str = "") -> PendingFill:
        """Cancel a PENDING limit/stop order before it fills.

        Phase 7+ sub-7h (P10). Strategy calls this to withdraw a resting
        limit/stop order. The order is removed from the paper-trader queue
        and a `RejectedSignal` with reason="cancelled_by_strategy" arrives
        via on_position_update.

        Args:
            ticket: pending-order ticket to cancel.
            reason: free-text reason recorded in audit (defaults to empty;
                the rejection's `reason` field is fixed to
                "cancelled_by_strategy" regardless — this field carries
                the strategy's own bookkeeping context).

        Returns PendingFill marker; the cancellation RejectedSignal arrives
        via Strategy.on_position_update. Unknown ticket synthesizes
        `RejectedSignal(reason="unknown_ticket")`. Calling cancel_order on
        a ticket that already filled (now an OPEN position) likewise
        produces `unknown_ticket` — use `close_position` for opens.
        """
        ...

    def modify_order(
        self,
        ticket: int,
        limit_price: float | None = None,
        stop_trigger_price: float | None = None,
        stop_price: float | None = None,
        target_price: float | None = None,
        expires_after_bars: int | None = None,
        reason: str = "",
    ) -> PendingFill:
        """Modify a PENDING limit/stop order before it fills.

        Phase 7+ sub-7h (P10). All field args default to None = unchanged.
        At least one must be non-None or the request is rejected with
        `RejectedSignal(reason="modify_no_change")`.

        Field combinations must be compatible with the order's order_type:
            - LIMIT  : limit_price OK; stop_trigger_price → invalid_modify
            - STOP   : stop_trigger_price OK; limit_price → invalid_modify

        stop_price + target_price + expires_after_bars are accepted on any
        non-MARKET order — they configure the post-fill SL/TP and the
        cancellation deadline respectively.

        Returns a PendingFill marker; the OrderModifyAckEvent arrives via
        Strategy.on_position_update. Unknown ticket → unknown_ticket rejection.
        """
        ...

    def get_open_positions(self) -> list[PositionInfo]:
        """Snapshot of currently-open positions on this account."""
        ...

    def get_account_state(self) -> AccountInfo:
        """Snapshot of account financial state (balance/equity/margin)."""
        ...
