"""BusAccountHandle — v2 AccountHandle that publishes signals + caches positions.

Phase 6d.5: replaces in-process PaperAccountHandle in production. The handle
does NOT execute fills itself. Instead:

  1. `place_order` publishes `strategy.signal.<strategy_id>.<instance_id>` on
     the bus + returns a synchronous PendingFill marker. PaperTraderWinglet
     (or future broker bridge) picks up the signal + executes the fill.
  2. `close_position` publishes `strategy.close_request.<instance_id>` +
     returns a PendingFill. Closure result arrives via on_position_update.
  3. The handle maintains a LOCAL position cache that the OrchestratorWinglet
     keeps in sync by calling `_apply_fill` / `_apply_close` / `_apply_account_snapshot`
     when it receives the corresponding bus events.

### Gate check (pre-publish)

GatedAccountHandle (Phase 4 decorator) is now obsolete — its gate-check
responsibility is absorbed here. Orchestrator injects a `gate_check`
callable. On `place_order`:

  - if gate denies → handle synthesizes a RejectedSignal and dispatches it
    SYNCHRONOUSLY via the `on_rejected_sync` callable (which routes to
    strategy.on_position_update). The signal is NOT published to the bus.
    Strategy still receives a PendingFill return + the rejection callback
    arrives (almost) immediately.
  - if gate allows → handle publishes the signal.

Closes are NEVER gated — design decision per `GatedAccountHandle` docstring
(crisis-locked is the only state that blocks close, and that's a separate
flow at orchestrator level).

### Why publish + cache instead of querying

  - `get_open_positions()` must return synchronously for strategies that
    call it inside `on_candle` (e.g. pyramid leg counting). Bus round-trip
    is unacceptable latency.
  - The cache is *eventually consistent* with the source of truth (journals
    table maintained by PaperTraderWinglet). Race conditions are bounded
    because trade_opened/closed events are published immediately upon DB
    commit by the trader winglet.
"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from modules.risk import DEFAULT_RISK_BASE_USD, RiskGovernor

from .account_handle import (
    AccountInfo,
    Direction,
    OrderRequest,
    OrderType,
    PendingFill,
    PositionInfo,
    RejectedSignal,
)
from .gate_ticket import mint_ticket

if TYPE_CHECKING:
    from .account_handle import CloseEvent, FillEvent, OrderModifyAckEvent

_log = logging.getLogger(__name__)

# A MARKET order is sized off the quote; a strategy hint further away than this is
# rejected instead of being trusted (audit H5).
MAX_SIZING_REF_DEVIATION = 0.02


@dataclass
class _CachedPosition:
    """Mirrors a FillEvent — what we know about an open position after fill."""

    ticket: int
    trade_id: str
    instrument: str
    direction: str
    lots: float
    entry_price: float
    stop_price: float
    target_price: float
    risk_at_entry_usd: float
    target_at_entry_usd: float
    rr_at_entry: float
    opened_at: datetime
    current_price: float


@dataclass
class _CachedPendingOrder:
    """Mirrors a non-MARKET OrderRequest after place_order publish.

    Phase 7+ sub-7h. Lives in `_pending_orders` from place_order until
    either FillEvent (→ moved to `_open_positions` via _apply_fill) or
    RejectedSignal (→ dropped via _apply_pending_resolved). modify_order
    validates against this cache and mutates it on OrderModifyAckEvent.
    """

    ticket: int
    instrument: str
    direction: str
    lots: float
    order_type: str  # OrderType enum value as str
    limit_price: float | None
    stop_trigger_price: float | None
    stop_price: float
    target_price: float
    expires_after_bars: int | None


# Type aliases for the injection points — orchestrator provides these.
SignalPublisher = Callable[[str, dict], None]
"""Sync callback: publish (topic, payload) on bus. Orchestrator queues to
its publish queue, async-drains to the bus client. Sync return = no I/O
inside strategy.on_candle."""

RejectionDispatcher = Callable[[RejectedSignal], None]
"""Sync callback: deliver a RejectedSignal to the owning strategy. The
orchestrator routes this to strategy.on_position_update(rejected_signal)."""

GateCheck = Callable[[OrderRequest], "GateDecision"]
"""Sync callback: orchestrator runs compliance gate. Returns GateDecision.
If gate is None on the handle, no gate check is performed (test scenarios)."""


@dataclass(frozen=True)
class GateDecision:
    """Result of a pre-publish compliance gate check."""

    allowed: bool
    reason: str = ""
    detail: str = ""


class BusAccountHandle:
    """v2 AccountHandle. Publishes signals; caches positions from bus events.

    Constructor params:
      - account_id, account_type, instance_id, strategy_id — immutable identity
      - publish_signal — orchestrator-provided callback to enqueue a bus publish
      - on_rejected_sync — orchestrator-provided callback to dispatch a
        synchronous rejection to the strategy (via on_position_update)
      - gate_check — optional callable to run compliance pre-publish. None for
        unit tests that don't exercise compliance.
      - gate_secret — when set, every signal carries an HMAC `gate_ticket` over the
        exact order (see `gate_ticket.py`), so the executor can refuse signals that
        did not come from a handle that ran this gate.
      - initial_balance — seed value for get_account_state until first
        account.state.<id> snapshot arrives via _apply_account_snapshot
    """

    def __init__(
        self,
        *,
        account_id: str,
        instance_id: str,
        strategy_id: str,
        publish_signal: SignalPublisher,
        on_rejected_sync: RejectionDispatcher,
        gate_check: GateCheck | None = None,
        gate_secret: str | None = None,
        account_type: str = "paper",
        initial_balance: float = 10000.0,
        magic: int = 0,
        risk_governor: RiskGovernor | None = None,
        broker: str = "",
        risk_pct: float | None = None,
        risk_base: float = DEFAULT_RISK_BASE_USD,
    ) -> None:
        self._account_id = account_id
        self._account_type = account_type
        self._instance_id = instance_id
        self._strategy_id = strategy_id
        # Phase 10 (#15) — central risk-based sizing. When a governor is wired the
        # PLATFORM sizes every order from risk_pct × balance ÷ SL (gatekeeper
        # doctrine); the strategy's order.lots is ignored. When None (legacy/tests)
        # the strategy's lots pass through unchanged.
        self._risk_governor = risk_governor
        self._broker = broker
        self._risk_pct = risk_pct
        # Risk is sized off a FIXED notional (account nominal size), NOT live equity,
        # so per-trade risk stays constant as the account drifts (Stijn 2026-06-04).
        self._risk_base = risk_base
        # Whether a real account.state snapshot has arrived (updates get_account_state
        # for strategies + future margin checks; NOT used for sizing — that's fixed-base).
        self._has_real_account_state = False
        # Per-instance broker magic (Phase 9.B/D2). Stamped on every signal so the
        # demo/live bridge self-attributes the order + passes the arming magic check.
        self._magic = magic
        self._publish_signal = publish_signal
        self._on_rejected_sync = on_rejected_sync
        self._gate_check = gate_check
        self._gate_secret = gate_secret
        self._open_positions: dict[int, _CachedPosition] = {}
        # Phase 7+ sub-7h (P10) — pending limit/stop orders awaiting fill.
        # Populated on place_order for non-MARKET orders, mutated on
        # OrderModifyAckEvent via _apply_order_modify, dropped on FillEvent
        # (now an open position) or RejectedSignal (never opened).
        self._pending_orders: dict[int, _CachedPendingOrder] = {}
        self._next_ticket = 1000
        # Phase 7+ (sub-7d) — latest quote per instrument from quote-importer.
        # Populated by `_apply_quote()`. Used in 7e for pre-publish spread gate.
        # Last-write-wins; stale check via `quote["timestamp"]` at consumption.
        self._latest_quotes: dict[str, dict] = {}
        # Account snapshot — seeded with initial_balance, replaced by live
        # account.state.<id> events when they arrive (see _apply_account_snapshot)
        self._account_info: AccountInfo = AccountInfo(
            account_id=account_id,
            balance=initial_balance,
            equity=initial_balance,
            margin=0.0,
            free_margin=initial_balance,
            margin_level_pct=0.0,
            floating_pnl_usd=0.0,
            open_positions_count=0,
            snapshot_time=datetime.now(tz=UTC),
        )

    # ---------- AccountHandle Protocol ----------

    @property
    def account_id(self) -> str:
        return self._account_id

    @property
    def account_type(self) -> str:
        return self._account_type

    def place_order(self, order: OrderRequest) -> PendingFill:
        """v2: publish signal + return synthetic PendingFill. The actual
        fill (or rejection) arrives via on_position_update.
        """
        ticket_id = self._next_ticket
        self._next_ticket += 1

        direction_str = (
            order.direction.value if hasattr(order.direction, "value") else order.direction
        )

        # Phase 10 (#15) — PLATFORM sizes the order from risk% BEFORE the gate (so the
        # gate sees the real size for the future portfolio open-risk check). Gatekeeper:
        # when a governor is wired the strategy's order.lots is replaced; an un-sizeable
        # order is rejected (fail closed) + alerted. When None: legacy lots pass-through.
        if self._risk_governor is not None:
            instrument = order.instrument
            sized = self._apply_risk_sizing(order, ticket_id, direction_str)
            if sized is None:
                return PendingFill(
                    ticket_id=ticket_id,
                    instrument=instrument,
                    direction=Direction(direction_str),
                    lots=0.0,
                )
            order = sized

        # Gate check pre-publish
        if self._gate_check is not None:
            decision = self._gate_check(order)
            if not decision.allowed:
                # Synthesize rejection — orchestrator routes to strategy
                self._on_rejected_sync(
                    RejectedSignal(
                        ticket_id=ticket_id,
                        instrument=order.instrument,
                        reason=decision.reason,
                        detail=decision.detail,
                    )
                )
                # Return PendingFill anyway so the strategy's contract is
                # uniform — the rejection arrives via on_position_update.
                return PendingFill(
                    ticket_id=ticket_id,
                    instrument=order.instrument,
                    direction=Direction(direction_str),
                    lots=order.lots,
                )

        # Phase 7+ (P2) — spread check via cached quote. Skipped if strategy
        # didn't declare max_spread_pips on the order (backwards-compatible).
        if order.max_spread_pips is not None:
            spread_rejection = self._check_spread(order, ticket_id)
            if spread_rejection is not None:
                # Audit-grade log via logs.audit topic (same path news/
                # crisis use — hash-chained in logs.db.audit_log_entries).
                # SpreadRejection analytics table writes deferred to Phase 8
                # BrokerBridge (single rejection-write helper for all types).
                self._emit_spread_rejection_audit(spread_rejection, order)
                self._on_rejected_sync(spread_rejection)
                return PendingFill(
                    ticket_id=ticket_id,
                    instrument=order.instrument,
                    direction=Direction(direction_str),
                    lots=order.lots,
                )

        # Allowed → publish signal to bus
        topic = f"strategy.signal.{self._strategy_id}.{self._instance_id}"
        payload = {
            "instance_id": self._instance_id,
            "strategy_id": self._strategy_id,
            "ticket_id": ticket_id,
            "magic": self._magic,  # per-instance broker magic (bridge arming + self-attribution)
            "instrument": order.instrument,
            "direction": direction_str,
            "lots": order.lots,
            "stop_price": order.stop_price,
            "target_price": order.target_price,
        }
        if order.risk_at_entry_usd is not None:
            payload["risk_at_entry_usd_hint"] = order.risk_at_entry_usd
        if order.target_at_entry_usd is not None:
            payload["target_at_entry_usd_hint"] = order.target_at_entry_usd
        if order.max_bars_in_trade is not None:
            payload["max_bars_in_trade"] = order.max_bars_in_trade
        # Phase 7+ sub-7h (P10) — order type + pending-order fields. Defaults
        # preserve MARKET semantics so paper-trader sees no payload change for
        # existing strategies.
        order_type_str = (
            order.order_type.value if hasattr(order.order_type, "value") else order.order_type
        )
        if order_type_str != OrderType.MARKET.value:
            payload["order_type"] = order_type_str
            if order.limit_price is not None:
                payload["limit_price"] = order.limit_price
            if order.stop_trigger_price is not None:
                payload["stop_trigger_price"] = order.stop_trigger_price
            if order.expires_after_bars is not None:
                payload["expires_after_bars"] = order.expires_after_bars
        if self._gate_secret is not None:
            # Proof that this order went through sizing + the compliance gate above.
            # The executor refuses a signal without it (see gate_ticket.py).
            payload["gate_ticket"] = mint_ticket(
                self._gate_secret,
                account_id=self._account_id,
                instance_id=self._instance_id,
                strategy_id=self._strategy_id,
                magic=self._magic,
                instrument=order.instrument,
                direction=direction_str,
                lots=order.lots,
                stop_price=order.stop_price,
                target_price=order.target_price,
                ticket_id=ticket_id,
            )
        publish_ok = True
        try:
            self._publish_signal(topic, payload)
        except Exception as e:  # noqa: BLE001 — observability tier
            _log.warning("BusAccountHandle publish_signal failed: %s", e)
            publish_ok = False
            # Synthesize rejection on publish failure
            self._on_rejected_sync(
                RejectedSignal(
                    ticket_id=ticket_id,
                    instrument=order.instrument,
                    reason="publish_failed",
                    detail=str(e),
                )
            )

        # Phase 7+ sub-7h: cache pending limit/stop orders so cancel_order /
        # modify_order can validate against the actual outstanding state.
        # Skip MARKET (fills next bar, no pending lifecycle) and publish_failed
        # cases. FillEvent will drop pending → opens via _apply_fill; any
        # rejection drops via _apply_pending_resolved.
        if publish_ok and order_type_str != OrderType.MARKET.value:
            # Phase 7+ sub-7h (audit fix R3): _next_ticket is monotonic
            # per-handle, so a collision shouldn't happen in normal flow.
            # If it ever does (e.g. external code overwrites _next_ticket),
            # log it loudly rather than silently overwriting the cached
            # pending order — overwriting would corrupt cancel/modify
            # routing for the original ticket.
            if ticket_id in self._pending_orders:
                _log.warning(
                    "BusAccountHandle pending-order cache collision on "
                    "ticket %d (instance=%s) — overwriting; this indicates "
                    "a _next_ticket invariant violation",
                    ticket_id,
                    self._instance_id,
                )
            self._pending_orders[ticket_id] = _CachedPendingOrder(
                ticket=ticket_id,
                instrument=order.instrument,
                direction=direction_str,
                lots=order.lots,
                order_type=order_type_str,
                limit_price=order.limit_price,
                stop_trigger_price=order.stop_trigger_price,
                stop_price=order.stop_price,
                target_price=order.target_price,
                expires_after_bars=order.expires_after_bars,
            )

        return PendingFill(
            ticket_id=ticket_id,
            instrument=order.instrument,
            direction=Direction(direction_str),
            lots=order.lots,
        )

    def _apply_risk_sizing(
        self, order: OrderRequest, ticket_id: int, direction_str: str
    ) -> OrderRequest | None:
        """Replace order.lots with the platform's authoritative risk-based size, or
        reject (fail closed) — emitting an alert + synthetic RejectedSignal. Returns
        the sized order, or None on reject.

        Reference price precedence (audit H5): the *platform* owns the reference.
        - pending LIMIT/STOP orders: the order's own limit/trigger price (that is
          where the order is designed to fill);
        - MARKET: the latest quote mid when one exists; a strategy-supplied
          `est_entry_price` is only accepted when it agrees with that quote, so a
          strategy cannot shrink the stop distance and inflate its own size.
        """
        quote_mid = self._latest_quote_mid(order.instrument)
        order_type = (
            order.order_type.value if hasattr(order.order_type, "value") else order.order_type
        )
        is_pending = order_type != OrderType.MARKET.value

        reason: str | None = None
        detail = ""
        est_entry: float | None
        if is_pending:
            est_entry = order.limit_price or order.stop_trigger_price
            if est_entry is None:
                est_entry = order.est_entry_price or quote_mid
        else:
            est_entry = quote_mid if quote_mid is not None else order.est_entry_price
            if (
                quote_mid is not None
                and order.est_entry_price is not None
                and abs(order.est_entry_price - quote_mid) > quote_mid * MAX_SIZING_REF_DEVIATION
            ):
                reason = "reference_out_of_band"
                detail = (
                    f"est_entry_price {order.est_entry_price} deviates "
                    f">{MAX_SIZING_REF_DEVIATION:.0%} from quote mid {quote_mid} "
                    f"for {order.instrument} — refusing to size off a strategy price"
                )
                self._emit_sizing_reject(ticket_id, order.instrument, reason, detail)
                return None

        if reason is None and est_entry is None:
            reason = "no_reference_price"
            detail = f"no est_entry/limit/quote for {order.instrument} — cannot size"
        elif reason is None:
            result = self._risk_governor.size_order(
                broker=self._broker,
                instrument=order.instrument,
                risk_base=self._risk_base,
                risk_pct=self._risk_pct if self._risk_pct is not None else 0.0,
                entry=est_entry,
                stop=order.stop_price,
            )
            if result.ok:
                # Carry the reference price on the order: the open-risk gate
                # downstream needs it, and silently dropping it made that gate
                # skip the entry (audit H4).
                return replace(order, lots=result.lots, est_entry_price=est_entry)
            reason, detail = result.reason or "sizing_failed", result.detail

        self._emit_sizing_reject(ticket_id, order.instrument, reason, detail)
        return None

    def _emit_sizing_reject(
        self, ticket_id: int, instrument: str, reason: str, detail: str
    ) -> None:
        """A sizing fail-closed is trade-relevant → ALERT (notify.send), not just a log
        (see feedback_alerts_not_logs). Plus the synthetic rejection to the strategy."""
        full_reason = f"sizing_{reason}"
        with contextlib.suppress(Exception):
            self._publish_signal(
                "notify.send",
                {
                    "severity": "warning",
                    "title": f"Trade blocked — {instrument} not sized ({reason})",
                    "body": f"{self._instance_id} on {self._account_id}: {detail}",
                    "source": "risk-governor",
                },
            )
        _log.warning(
            "risk-sizing reject [%s] %s/%s: %s",
            full_reason,
            self._account_id,
            instrument,
            detail,
        )
        self._on_rejected_sync(
            RejectedSignal(
                ticket_id=ticket_id,
                instrument=instrument,
                reason=full_reason,
                detail=detail,
            )
        )

    def _latest_quote_mid(self, instrument: str) -> float | None:
        q = self._latest_quotes.get(instrument)
        if not q:
            return None
        bid, ask = q.get("bid"), q.get("ask")
        if bid and ask:
            return (float(bid) + float(ask)) / 2.0
        return float(bid) if bid else (float(ask) if ask else None)

    def close_position(self, ticket: int, reason: str, fraction: float = 1.0) -> PendingFill:
        """v2: publish close (or partial close) request + return synthetic
        PendingFill. CloseEvent (fraction=1.0) or PartialCloseEvent (<1.0)
        arrives via on_position_update.

        Note: returns PendingFill even though there's no "fill" per se — the
        ticket_id mirrored back lets the strategy correlate the upcoming
        CloseEvent/PartialCloseEvent. This is a small semantic stretch for
        protocol uniformity.

        Validates fraction in (0.0, 1.0]. Out-of-range = synthetic rejection.
        """
        pos = self._open_positions.get(ticket)
        if pos is None:
            self._on_rejected_sync(
                RejectedSignal(
                    ticket_id=ticket,
                    instrument="",
                    reason="unknown_ticket",
                    detail=f"BusAccountHandle has no open position {ticket}",
                )
            )
            return PendingFill(ticket_id=ticket, instrument="", direction=Direction.LONG, lots=0.0)

        if not (0.0 < fraction <= 1.0):
            self._on_rejected_sync(
                RejectedSignal(
                    ticket_id=ticket,
                    instrument=pos.instrument,
                    reason="invalid_fraction",
                    detail=f"fraction must be in (0.0, 1.0], got {fraction}",
                )
            )
            return PendingFill(
                ticket_id=ticket,
                instrument=pos.instrument,
                direction=Direction(pos.direction),
                lots=pos.lots,
            )

        # Full close vs partial: same topic, fraction field distinguishes.
        # PaperTraderWinglet (and future broker bridges) dispatch by reading
        # payload["fraction"] — absent = 1.0 = full close (backwards-compatible).
        topic = f"strategy.close_request.{self._instance_id}"
        payload: dict = {
            "instance_id": self._instance_id,
            "ticket": ticket,
            "reason": reason,
        }
        if fraction < 1.0:
            payload["fraction"] = fraction
        try:
            self._publish_signal(topic, payload)
        except Exception as e:  # noqa: BLE001
            _log.warning("BusAccountHandle close publish failed: %s", e)

        return PendingFill(
            ticket_id=ticket,
            instrument=pos.instrument,
            direction=Direction(pos.direction),
            lots=pos.lots * fraction,  # fraction being closed (informational)
        )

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
        """v2: publish a modify request to change SL/TP and/or register a partial-TP.

        Returns PendingFill marker; ModifyAckEvent arrives via
        on_position_update once the paper-trader (or broker bridge) confirms.

        Validates: at least one of stop_price / target_price / partial_tp_price
        must be non-None. Position must exist in local cache.
        """
        pos = self._open_positions.get(ticket)
        if pos is None:
            self._on_rejected_sync(
                RejectedSignal(
                    ticket_id=ticket,
                    instrument="",
                    reason="unknown_ticket",
                    detail=f"BusAccountHandle has no open position {ticket}",
                )
            )
            return PendingFill(ticket_id=ticket, instrument="", direction=Direction.LONG, lots=0.0)

        if stop_price is None and target_price is None and partial_tp_price is None:
            self._on_rejected_sync(
                RejectedSignal(
                    ticket_id=ticket,
                    instrument=pos.instrument,
                    reason="modify_no_change",
                    detail="modify_position requires stop_price, target_price, or partial_tp_price",
                )
            )
            return PendingFill(
                ticket_id=ticket,
                instrument=pos.instrument,
                direction=Direction(pos.direction),
                lots=pos.lots,
            )

        topic = f"strategy.modify_request.{self._instance_id}"
        payload: dict = {
            "instance_id": self._instance_id,
            "ticket": ticket,
            "reason": reason,
        }
        if stop_price is not None:
            payload["stop_price"] = stop_price
        if target_price is not None:
            payload["target_price"] = target_price
        if partial_tp_price is not None:
            payload["partial_tp_price"] = partial_tp_price
        if partial_tp_fraction is not None:
            payload["partial_tp_fraction"] = partial_tp_fraction
        if move_sl_to_be_after_partial is not None:
            payload["move_sl_to_be_after_partial"] = move_sl_to_be_after_partial
        try:
            self._publish_signal(topic, payload)
        except Exception as e:  # noqa: BLE001
            _log.warning("BusAccountHandle modify publish failed: %s", e)

        return PendingFill(
            ticket_id=ticket,
            instrument=pos.instrument,
            direction=Direction(pos.direction),
            lots=pos.lots,
        )

    # ---------- Pending-order management (Phase 7+ sub-7h P10) ----------

    def cancel_order(self, ticket: int, reason: str = "") -> PendingFill:
        """Cancel a pending limit/stop order. Publishes
        `strategy.cancel_order_request.<instance_id>`; the RejectedSignal
        (reason="cancelled_by_strategy") arrives via on_position_update
        after the paper-trader/broker acknowledges. Unknown ticket
        synthesizes immediate `RejectedSignal(reason="unknown_ticket")`.
        """
        pending = self._pending_orders.get(ticket)
        if pending is None:
            self._on_rejected_sync(
                RejectedSignal(
                    ticket_id=ticket,
                    instrument="",
                    reason="unknown_ticket",
                    detail=f"BusAccountHandle has no pending order {ticket}",
                )
            )
            return PendingFill(ticket_id=ticket, instrument="", direction=Direction.LONG, lots=0.0)

        topic = f"strategy.cancel_order_request.{self._instance_id}"
        payload: dict = {
            "instance_id": self._instance_id,
            "ticket": ticket,
            "reason": reason,
        }
        try:
            self._publish_signal(topic, payload)
        except Exception as e:  # noqa: BLE001
            _log.warning("BusAccountHandle cancel_order publish failed: %s", e)

        return PendingFill(
            ticket_id=ticket,
            instrument=pending.instrument,
            direction=Direction(pending.direction),
            lots=pending.lots,
        )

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
        """Modify a pending limit/stop order. Validates ticket + at-least-one-
        field + order_type compat. Publishes
        `strategy.modify_order_request.<instance_id>`; OrderModifyAckEvent
        arrives via on_position_update after broker confirms.

        Rejection reasons (all synchronous via on_rejected_sync):
            - unknown_ticket: no pending order with that ticket
            - modify_no_change: all field args are None
            - invalid_modify: field combination incompatible with order_type
              (limit_price on a STOP order, stop_trigger_price on a LIMIT order)
        """
        pending = self._pending_orders.get(ticket)
        if pending is None:
            self._on_rejected_sync(
                RejectedSignal(
                    ticket_id=ticket,
                    instrument="",
                    reason="unknown_ticket",
                    detail=f"BusAccountHandle has no pending order {ticket}",
                )
            )
            return PendingFill(ticket_id=ticket, instrument="", direction=Direction.LONG, lots=0.0)

        if (
            limit_price is None
            and stop_trigger_price is None
            and stop_price is None
            and target_price is None
            and expires_after_bars is None
        ):
            self._on_rejected_sync(
                RejectedSignal(
                    ticket_id=ticket,
                    instrument=pending.instrument,
                    reason="modify_no_change",
                    detail="modify_order requires at least one field to change",
                )
            )
            return PendingFill(
                ticket_id=ticket,
                instrument=pending.instrument,
                direction=Direction(pending.direction),
                lots=pending.lots,
            )

        # order_type compat: LIMIT can't take stop_trigger_price; STOP can't
        # take limit_price. stop_price/target_price/expires_after_bars are
        # universal — they configure post-fill SL/TP + cancellation deadline.
        is_limit = pending.order_type in (
            OrderType.BUY_LIMIT.value,
            OrderType.SELL_LIMIT.value,
        )
        is_stop = pending.order_type in (
            OrderType.BUY_STOP.value,
            OrderType.SELL_STOP.value,
        )
        if is_limit and stop_trigger_price is not None:
            self._on_rejected_sync(
                RejectedSignal(
                    ticket_id=ticket,
                    instrument=pending.instrument,
                    reason="invalid_modify",
                    detail=(f"cannot modify stop_trigger_price on a {pending.order_type} order"),
                )
            )
            return PendingFill(
                ticket_id=ticket,
                instrument=pending.instrument,
                direction=Direction(pending.direction),
                lots=pending.lots,
            )
        if is_stop and limit_price is not None:
            self._on_rejected_sync(
                RejectedSignal(
                    ticket_id=ticket,
                    instrument=pending.instrument,
                    reason="invalid_modify",
                    detail=(f"cannot modify limit_price on a {pending.order_type} order"),
                )
            )
            return PendingFill(
                ticket_id=ticket,
                instrument=pending.instrument,
                direction=Direction(pending.direction),
                lots=pending.lots,
            )

        topic = f"strategy.modify_order_request.{self._instance_id}"
        payload: dict = {
            "instance_id": self._instance_id,
            "ticket": ticket,
            "reason": reason,
        }
        if limit_price is not None:
            payload["limit_price"] = limit_price
        if stop_trigger_price is not None:
            payload["stop_trigger_price"] = stop_trigger_price
        if stop_price is not None:
            payload["stop_price"] = stop_price
        if target_price is not None:
            payload["target_price"] = target_price
        if expires_after_bars is not None:
            payload["expires_after_bars"] = expires_after_bars
        try:
            self._publish_signal(topic, payload)
        except Exception as e:  # noqa: BLE001
            _log.warning("BusAccountHandle modify_order publish failed: %s", e)

        return PendingFill(
            ticket_id=ticket,
            instrument=pending.instrument,
            direction=Direction(pending.direction),
            lots=pending.lots,
        )

    def get_open_positions(self) -> list[PositionInfo]:
        """Synchronous read from local cache (eventually consistent with
        journals.trades via PaperTraderWinglet's trade_opened/closed events).
        """
        out: list[PositionInfo] = []
        for pos in self._open_positions.values():
            out.append(
                PositionInfo(
                    ticket=pos.ticket,
                    trade_id=pos.trade_id,
                    instrument=pos.instrument,
                    direction=Direction(pos.direction),
                    lots=pos.lots,
                    entry_price=pos.entry_price,
                    current_price=pos.current_price,
                    stop_price=pos.stop_price,
                    target_price=pos.target_price,
                    unrealized_pnl_usd=0.0,  # not tracked here — see AccountStateProvider
                    opened_at=pos.opened_at,
                )
            )
        return out

    def get_account_state(self) -> AccountInfo:
        """Returns cached snapshot. Updated by _apply_account_snapshot when
        a new account.state.<id> event arrives on the bus.
        """
        return self._account_info

    # ---------- Orchestrator-facing internals ----------

    def _apply_fill(self, event: FillEvent) -> None:
        """Called by orchestrator on strategy.trade_opened.<id>. Adds the
        position to local cache so subsequent get_open_positions() reflects it.
        """
        self._open_positions[event.ticket_id] = _CachedPosition(
            ticket=event.ticket_id,
            trade_id=event.trade_id,
            instrument=event.instrument,
            direction=(
                event.direction.value if hasattr(event.direction, "value") else event.direction
            ),
            lots=event.lots,
            entry_price=event.fill_price,
            stop_price=event.stop_price,
            target_price=event.target_price,
            risk_at_entry_usd=event.risk_at_entry_usd,
            target_at_entry_usd=event.target_at_entry_usd,
            rr_at_entry=event.rr_at_entry,
            opened_at=event.fill_time,
            current_price=event.fill_price,
        )

    def _apply_close(self, event: CloseEvent) -> None:
        """Called by orchestrator on strategy.trade_closed.<id>. Drops the
        position from local cache.
        """
        self._open_positions.pop(event.ticket_id, None)

    def _apply_partial_close(self, ticket_id: int, remaining_lots: float) -> None:
        """Called by orchestrator on strategy.trade_partial_closed.<id>.
        Reduces the cached position's lots — the ticket stays open with the
        remainder. Strategy state must NOT pop the ticket on PartialCloseEvent.
        """
        pos = self._open_positions.get(ticket_id)
        if pos is None:
            return
        # _CachedPosition is a regular dataclass — mutate in place
        pos.lots = remaining_lots

    def _apply_modify(
        self,
        ticket_id: int,
        new_stop_price: float | None,
        new_target_price: float | None,
    ) -> None:
        """Called by orchestrator on strategy.trade_modified.<id>. Updates
        cached SL/TP. None fields are left unchanged.
        """
        pos = self._open_positions.get(ticket_id)
        if pos is None:
            return
        if new_stop_price is not None:
            pos.stop_price = new_stop_price
        if new_target_price is not None:
            pos.target_price = new_target_price

    def _apply_order_modify(self, event: OrderModifyAckEvent) -> None:
        """Called by orchestrator on strategy.order_modified.<id>. Updates
        the cached pending order's fields. None fields are left unchanged.

        Phase 7+ sub-7h (P10). Strategy receives the same event via
        on_position_update; this method keeps the BusAccountHandle cache
        consistent so subsequent modify_order/cancel_order validations see
        the latest values.
        """
        pending = self._pending_orders.get(event.ticket_id)
        if pending is None:
            return
        if event.new_limit_price is not None:
            pending.limit_price = event.new_limit_price
        if event.new_stop_trigger_price is not None:
            pending.stop_trigger_price = event.new_stop_trigger_price
        if event.new_stop_price is not None:
            pending.stop_price = event.new_stop_price
        if event.new_target_price is not None:
            pending.target_price = event.new_target_price
        if event.new_expires_after_bars is not None:
            pending.expires_after_bars = event.new_expires_after_bars

    def _apply_pending_resolved(self, ticket_id: int) -> None:
        """Drop a pending order from the cache once it has filled or been
        rejected. Called by orchestrator on FillEvent / RejectedSignal for
        any ticket that was previously cached as pending. Idempotent —
        no-op if the ticket wasn't pending.
        """
        self._pending_orders.pop(ticket_id, None)

    def _check_spread(self, order: OrderRequest, ticket_id: int) -> RejectedSignal | None:
        """Phase 7+ (P2) — verify the cached quote's spread vs order's
        max_spread_pips. Returns a RejectedSignal to dispatch, or None if
        spread is acceptable (or check shouldn't fire).

        Three rejection paths:
          - "quote_stale": no quote in _latest_quotes for this instrument,
            OR quote timestamp >5s old at check time
          - "spread_too_wide": current spread_pips > order.max_spread_pips

        Stale threshold is 5s — paper synth produces ~1 tick per candle
        (minute or longer), so synth quotes are USUALLY stale by this rule.
        For paper accounts the gate should typically be skipped via
        max_spread_pips=None, OR the strategy accepts that on paper any
        non-recent candle blocks the signal (which is the safer default —
        encourages real-tick deployment for spread-sensitive strats).
        """
        instrument = order.instrument
        cached = self._latest_quotes.get(instrument)
        if cached is None:
            return RejectedSignal(
                ticket_id=ticket_id,
                instrument=instrument,
                reason="quote_stale",
                detail=f"no cached quote for {instrument}",
            )
        # Parse timestamp + check staleness
        from datetime import datetime as _dt

        try:
            ts_raw = cached["timestamp"]
            ts = _dt.fromisoformat(ts_raw) if isinstance(ts_raw, str) else ts_raw
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=UTC)
        except (KeyError, ValueError, TypeError):
            return RejectedSignal(
                ticket_id=ticket_id,
                instrument=instrument,
                reason="quote_stale",
                detail=f"malformed quote timestamp for {instrument}",
            )
        age_seconds = (datetime.now(tz=UTC) - ts).total_seconds()
        if age_seconds > 5.0:
            return RejectedSignal(
                ticket_id=ticket_id,
                instrument=instrument,
                reason="quote_stale",
                detail=f"quote age {age_seconds:.1f}s exceeds 5s threshold",
            )
        # Spread check — defensive: missing spread_pips field is malformed
        # quote (not 0-spread). Reject as quote_stale rather than silently
        # accept by defaulting to 0.
        if "spread_pips" not in cached:
            return RejectedSignal(
                ticket_id=ticket_id,
                instrument=instrument,
                reason="quote_stale",
                detail=f"quote payload missing spread_pips for {instrument}",
            )
        try:
            spread_pips = float(cached["spread_pips"])
        except (TypeError, ValueError):
            return RejectedSignal(
                ticket_id=ticket_id,
                instrument=instrument,
                reason="quote_stale",
                detail=f"quote spread_pips not numeric for {instrument}",
            )
        if spread_pips > order.max_spread_pips:
            return RejectedSignal(
                ticket_id=ticket_id,
                instrument=instrument,
                reason="spread_too_wide",
                detail=(
                    f"current spread {spread_pips:.2f} pips exceeds "
                    f"max {order.max_spread_pips:.2f} pips"
                ),
            )
        return None

    def _emit_spread_rejection_audit(self, rejection: RejectedSignal, order: OrderRequest) -> None:
        """Publish logs.audit when spread/quote gate rejects a signal.

        Two layers of audit coverage:
          1. RejectedSignal → on_position_update → strategy hears its order
             was rejected (already wired via _on_rejected_sync)
          2. logs.audit → hash-chained in logs.db.audit_log_entries
             (FTMO compliance trail — visible in audit reports)

        Failures swallowed (observability tier, can't block the rejection).
        """
        cached = self._latest_quotes.get(order.instrument, {})
        try:
            self._publish_signal(
                "logs.audit",
                {
                    "action_category": "system",
                    "action_type": (
                        "SPREAD_TOO_WIDE"
                        if rejection.reason == "spread_too_wide"
                        else "QUOTE_STALE"
                    ),
                    "severity": "info",
                    "actor": "bus-account-handle",
                    "target": self._instance_id,
                    "context_json": {
                        "instrument": order.instrument,
                        "reason": rejection.reason,
                        "detail": rejection.detail,
                        "max_spread_pips": order.max_spread_pips,
                        "spread_pips_observed": cached.get("spread_pips"),
                        "quote_timestamp": cached.get("timestamp"),
                        "quote_source": cached.get("source"),
                    },
                },
            )
        except Exception as e:  # noqa: BLE001 — observability tier
            _log.warning("BusAccountHandle audit emit failed: %s", e)

    def _apply_quote(self, payload: dict) -> None:
        """Called by orchestrator on quote.<instrument>. Caches latest
        bid/ask/spread per instrument for the 7e spread-gate check.

        Last-write-wins. Payload is stored verbatim (dict) — consumer
        reads `payload["spread_pips"]`, `payload["timestamp"]`, etc.
        """
        instrument = payload.get("instrument")
        if not instrument:
            return
        self._latest_quotes[instrument] = payload

    def _apply_account_snapshot(self, info: AccountInfo) -> None:
        """Called by orchestrator on account.state.<id> events (eventually —
        wiring in a later sub-phase). Updates the cached AccountInfo so
        strategies see fresh balance/equity numbers.
        """
        self._account_info = info
        # A real broker/paper snapshot has arrived — risk sizing may now use the
        # balance (before this, sizing fails closed off the initial_balance seed).
        self._has_real_account_state = True
