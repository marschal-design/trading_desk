"""PaperTraderWinglet — paper-trader as its own bus winglet (Phase 6d.4).

Closes MUSTDO #1b (paper-trader as separate winglet, doctrine §6 / MODULES.md)
and #2 (next-bar-open fill timing, doctrine §17.2).

### Responsibilities

One PaperTraderWinglet per platform (single subprocess). Hosts the paper
fill engine + writes Trade rows to journals.db for ALL paper-account
strategy instances on the platform — multi-instance multiplexer.

Subscribes:
  - `strategy.spawn_completed.<instance_id>` — registers a new instance
    (reads magic from platform.db.strategies + account from .accounts)
  - `strategy.signal.<strategy_id>.<instance_id>` — queues an open-order
    request. Fill happens at NEXT BAR OPEN (not signal-bar close — that's
    the doctrine §17.2 semantics that v1 PaperAccountHandle violated).
  - `strategy.close_request.<instance_id>` — queues a close request (also
    fills at next bar open, mirroring open semantics).
  - `candles.<instrument>.<tf>` — triggers (a) pending-order processing
    at this bar's open price, (b) SL/TP detection for existing positions.
  - `crisis.kill_all` — closes all open positions across all instances
    with exit_reason="crisis_kill".

Publishes:
  - `strategy.trade_opened.<instance_id>` after each fill — payload
    matches FillEvent dataclass shape so OrchestratorWinglet can hand it
    to strategy.on_position_update directly (6d.5 will wire that).
  - `strategy.trade_closed.<instance_id>` after each close (TP/SL/timeout/
    crisis/manual). Payload matches CloseEvent.
  - `strategy.trade_rejected.<instance_id>` if a signal cannot be filled
    (e.g. unknown instance, signal for an instrument with no market data
    yet, fill engine sanity check failed). Payload matches RejectedSignal.

### State recovery

On `on_start`, reads all `journals.trades` rows where `status="open"` and
`account_type="paper"`. Rebuilds in-memory state for each instance found
+ republishes `strategy.trade_opened.<id>` for each so any subscriber
(orchestrator → strategy, UI account cards) can reconstruct their caches.
This is the doctrine §17.8 "crash-safe paper" guarantee.

### Per-instance config

`initial_balance` is shared across all instances at the winglet level —
each instance starts with this balance when first registered. For
production this is fine because every paper instance is a fresh
forward-test simulator; differentiated balance per instance is a Phase 7
sub-7c topic (multi-account paper). For tests we override via kwarg.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from sqlalchemy import func, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from bus.message import MessageEnvelope
from bus.rpc import ERR_BAD_REQUEST, ERR_NOT_FOUND, CommandRejected
from db.models import Account, Instance, Leg, PendingOrder, Trade
from modules.candle_importer.models import Bar, Timeframe
from modules.strategy_harness.gate_ticket import verify_ticket
from winglets.base import BaseWinglet, require_float, require_int, with_instance_id

from ._fill_helpers import (
    bar_close_time,
    fill_price_for_close,
    fill_price_for_open,
)
from .account_state_source import PaperAccountStateSource
from .cost_model import CostModel

if TYPE_CHECKING:
    pass

_log = logging.getLogger(__name__)


# ---------- Per-instance state ----------


@dataclass
class _PendingOrder:
    """Order queued at signal-bar close, awaits fill.

    MARKET fills at next-bar open + slippage (existing 7c behavior).
    LIMIT fills at exact limit_price on first bar where price touches it.
    STOP triggers on first bar where price crosses stop_trigger_price, then
    fills on the NEXT bar's open + slippage (two-phase). All non-MARKET
    types respect `expires_after_bars` — if the counter reaches that
    threshold without fill, the order is cancelled with
    reason="order_expired".

    Bar eligibility (no look-ahead): a pending order can only consider
    bars whose `open_time_utc > queued_at`. For STOPs, the fill bar must
    also have `open_time_utc > triggered_at_bar_time`.
    """

    ticket_id: int  # synthetic id assigned at queue time
    instance_id: str
    instrument: str
    direction: str  # "long" | "short"
    lots: float
    stop_price: float  # post-fill SL placement
    target_price: float  # post-fill TP placement
    queued_at: datetime  # bar.close_time of the signal bar
    # Phase 7+ (P3): if set, force-close after this many candles since fill
    max_bars_in_trade: int | None = None
    # Phase 7+ sub-7h (P10) — order type + pending-order lifecycle fields.
    # Default order_type="market" preserves the existing MARKET fill path.
    order_type: str = "market"  # OrderType enum value
    limit_price: float | None = None  # required if order_type in LIMITs
    stop_trigger_price: float | None = None  # required if order_type in STOPs
    expires_after_bars: int | None = None  # None = no expiry
    # Lifecycle counters/state. bars_seen_since_queue counts ALL bars of this
    # instrument observed after queued_at (whether fillable or not) — drives
    # expiry. triggered_at_bar_time is None until a STOP order's trigger
    # condition is met; once set, the NEXT eligible bar performs the
    # MARKET-style fill.
    bars_seen_since_queue: int = 0
    triggered_at_bar_time: datetime | None = None


@dataclass
class _PendingClose:
    """Close queued at signal-bar close, awaits fill at next-bar open.

    Mirrors `_PendingOrder` semantics for opens — doctrine §17.2 fair-fill
    symmetry: a manual close issued on bar N fills at bar N+1's open, never
    on bar N's close.

    Phase 7+: `fraction` field added for partial closes. fraction=1.0 (default)
    = full close → CloseEvent + position removed. fraction<1.0 = partial close
    → PartialCloseEvent + position remains with reduced lots.
    """

    ticket: int  # the position ticket being closed
    instance_id: str
    instrument: str
    reason: str
    queued_at: datetime  # bar.close_time of the request-bar
    fraction: float = 1.0  # 0 < fraction <= 1.0


@dataclass
class _PendingModify:
    """SL/TP modify queued at signal-bar close, applies immediately at the
    next candle (no fill price — just state mutation + journal Leg record).

    Phase 7+: introduced for BE-moves and trailing stops. Unlike opens/closes,
    a modify does not depend on bar.open price — it's a pure state mutation.
    We still defer to next-candle processing so the ordering is deterministic
    relative to fills happening on the same bar.
    """

    ticket: int
    instance_id: str
    instrument: str
    reason: str
    queued_at: datetime
    new_stop_price: float | None = None
    new_target_price: float | None = None
    # Phase 9 (MUSTDO #13) — partial-TP registration carried through the same
    # next-candle-deferred modify path (so it can't fire on the fill bar itself).
    partial_tp_price: float | None = None
    partial_tp_fraction: float | None = None
    move_sl_to_be_after_partial: bool | None = None


@dataclass
class _OpenPosition:
    """Mutable in-memory mirror of a journals.trades row."""

    ticket: int
    trade_id: str
    instance_id: str
    instrument: str
    direction: str
    lots: float
    entry_price: float
    stop_price: float
    target_price: float
    risk_at_entry_usd: float
    target_at_entry_usd: float
    rr_at_entry: float
    commission_entry_usd: float
    current_price: float
    opened_at: datetime
    # Phase 7+ (P3) time-in-trade enforcement.
    # `max_bars_in_trade` is None = no limit (legacy behavior).
    # `bars_seen_since_fill` counts candles of this instrument received AFTER
    # the bar on which the fill happened (the fill bar itself doesn't count —
    # otherwise a max_bars=1 order would close on the same bar it opened).
    max_bars_in_trade: int | None = None
    bars_seen_since_fill: int = 0
    # Phase 9 (MUSTDO #13) — engine-native partial-TP. Registered via
    # modify_position(partial_tp_price=...). Filled at the EXACT price intrabar
    # BEFORE SL/TP (mirrors research _check_exit ordering); then SL→BE if asked.
    partial_tp_price: float | None = None
    partial_tp_fraction: float = 0.0
    move_sl_to_be_after_partial: bool = False
    partial_taken: bool = False


@dataclass
class _InstanceState:
    """Per-instance paper trading state (balance + positions + queue)."""

    instance_id: str
    account_id: str
    magic: int
    balance: float
    equity: float
    next_ticket: int = 1000
    open_positions: dict[int, _OpenPosition] = field(default_factory=dict)
    pending_orders: list[_PendingOrder] = field(default_factory=list)
    pending_closes: list[_PendingClose] = field(default_factory=list)
    pending_modifies: list[_PendingModify] = field(default_factory=list)
    # Tracks original entry lots per ticket — needed for partial close R math
    # because pos.lots shrinks after each partial. Keyed by ticket.
    original_lots: dict[int, float] = field(default_factory=dict)
    # Leg-number counter per trade for journal Leg.leg_number FK ordering.
    # Initial fill = leg 1; subsequent partials/modifies/closes get 2, 3, ...
    next_leg_no: dict[str, int] = field(default_factory=dict)


# ---------- Winglet ----------


class PaperTraderWinglet(BaseWinglet):
    """Single winglet — owns the paper fill engine for all paper instances."""

    name = "paper-trader"

    def __init__(
        self,
        *,
        platform_engine: Engine,
        journals_engine: Engine,
        cost_model: CostModel,
        initial_balance: float = 10000.0,
        bus_url: str = "ws://127.0.0.1:7777",
        gate_secret: str | None = None,
    ) -> None:
        super().__init__(bus_url=bus_url)
        self.platform_engine = platform_engine
        self.journals_engine = journals_engine
        self.cost_model = cost_model
        self.initial_balance = initial_balance
        # When set, an open signal must carry a gate_ticket minted with this boot's
        # secret — the paper engine refuses signals that skipped sizing + the gate.
        self.gate_secret = gate_secret
        self._instances: dict[str, _InstanceState] = {}
        self._current_bars: dict[str, Bar] = {}
        # Phase 9.C — paper account-state source. Aggregates per-instance books
        # to per-account snapshots + publishes account.state.<id> so the real
        # SEC1 compliance gate runs on paper (otherwise: account_state_missing).
        self._account_state_source = PaperAccountStateSource()
        # Deferred publish queue — sync handlers enqueue, async drain task publishes
        self._publish_queue: asyncio.Queue[tuple[str, dict]] = asyncio.Queue()
        self._publisher_task: asyncio.Task | None = None  # type: ignore[type-arg]
        # Phase 7+ (sub-7d) — latest quote per instrument from quote-importer.
        # Used in 7e for spread re-check at fill time. Last-write-wins, no TTL
        # (replaced on every quote event; stale check is done by inspecting
        # quote.timestamp at consumption time).
        self._latest_quotes: dict[str, dict] = {}

    async def on_start(self) -> None:
        await self.subscribe("strategy.spawn_completed.**")
        await self.subscribe("strategy.signal.**")
        await self.subscribe("strategy.close_request.**")
        await self.subscribe("strategy.modify_request.**")
        # Phase 7+ sub-7h (P10) — pending limit/stop order management
        await self.subscribe("strategy.cancel_order_request.**")
        await self.subscribe("strategy.modify_order_request.**")
        await self.subscribe("candles.**")
        await self.subscribe("crisis.kill_all")
        # Phase 7+ (P1) — news event auto-close + pending cancel
        await self.subscribe("news.event_imminent.**")
        # Phase 7+ (sub-7d) — cache latest quote per instrument for spread
        # re-check at fill (spread gate wires up in 7e).
        await self.subscribe("quote.**")

        self._publisher_task = asyncio.create_task(
            self._publisher_loop(), name=f"{self.name}-publisher"
        )

        # State recovery — read open Trades + rebuild + republish trade_opened
        await self._recover_state()

    async def on_stop(self) -> None:
        if self._publisher_task is not None:
            self._publisher_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._publisher_task
            self._publisher_task = None

    async def on_message(self, envelope: MessageEnvelope) -> None:
        topic = envelope.topic
        if topic.startswith("strategy.spawn_completed."):
            self._handle_spawn_completed(envelope.payload)
        elif topic.startswith("strategy.signal."):
            self._handle_signal(envelope.payload)
        elif topic.startswith("strategy.close_request."):
            payload = with_instance_id(envelope, "strategy.close_request.")
            await self.run_command(envelope, lambda: self._handle_close_request(payload))
        elif topic.startswith("strategy.modify_request."):
            payload = with_instance_id(envelope, "strategy.modify_request.")
            await self.run_command(envelope, lambda: self._handle_modify_request(payload))
        elif topic.startswith("strategy.cancel_order_request."):
            self._handle_cancel_order_request(envelope.payload)
        elif topic.startswith("strategy.modify_order_request."):
            self._handle_modify_order_request(envelope.payload)
        elif topic.startswith("candles."):
            self._handle_candle(envelope.payload)
        elif topic == "crisis.kill_all":
            self._handle_crisis_kill_all()
        elif topic.startswith("news.event_imminent."):
            self._handle_news_event_imminent(envelope.payload)
        elif topic.startswith("quote."):
            self._handle_quote(envelope.payload)

    # ---------- Bus message handlers ----------

    def _handle_spawn_completed(self, payload: dict) -> None:
        """Register a new instance. Idempotent — re-registration keeps state."""
        instance_id = payload.get("instance_id")
        account_id = payload.get("account_id")
        strategy_id = payload.get("strategy_id")
        if not (instance_id and account_id and strategy_id):
            return
        if instance_id in self._instances:
            # Already known (state recovery or duplicate spawn event)
            return

        # Phase 9 (D2): the trade tag is the UNIQUE per-instance magic. Prefer the
        # value carried on the spawn_completed event; fall back to the Instance row
        # (source of truth) for recovery/republish paths that don't carry it.
        magic = payload.get("magic")
        if magic is None:
            magic = self._lookup_magic_for_instance(instance_id)
        if magic is None:
            _log.warning(
                "spawn_completed for instance=%s with no magic (event or Instance row); using 0",
                instance_id,
            )
            magic = 0

        # Only handle paper accounts here — demo/live go through broker bridges
        account_type = self._lookup_account_type(account_id)
        if account_type != "paper":
            _log.debug(
                "Ignoring spawn_completed for non-paper account %s (type=%s)",
                account_id,
                account_type,
            )
            return

        self._instances[instance_id] = _InstanceState(
            instance_id=instance_id,
            account_id=account_id,
            magic=magic,
            balance=self.initial_balance,
            equity=self.initial_balance,
        )
        _log.info("paper-trader registered instance %s (account=%s)", instance_id, account_id)

    def _handle_signal(self, payload: dict) -> None:
        """Queue an open-order request for next-bar-open fill.

        Payload shape (from orchestrator on strategy signal):
          {instance_id, instrument, direction, lots, stop_price, target_price,
           ticket_id (optional — strategy may pre-allocate)}
        """
        instance_id = payload.get("instance_id")
        instrument = payload.get("instrument")
        direction = payload.get("direction")
        if not (instance_id and instrument and direction):
            return
        if direction not in ("long", "short"):
            # Never guess a side (audit H12): paper P&L/exit logic branches on
            # exactly "long"/"short", so anything else silently traded the wrong way.
            self._enqueue_publish(
                f"strategy.trade_rejected.{instance_id}",
                {
                    "ticket_id": int(payload.get("ticket_id", 0)),
                    "instrument": instrument,
                    "reason": "invalid_direction",
                    "detail": f"direction must be 'long' or 'short', got {direction!r}",
                },
            )
            return

        inst = self._instances.get(instance_id)
        if inst is None:
            ticket_id = int(payload.get("ticket_id", 0))
            self._enqueue_publish(
                f"strategy.trade_rejected.{instance_id}",
                {
                    "ticket_id": ticket_id,
                    "instrument": instrument,
                    "reason": "unknown_instance",
                    "detail": f"PaperTraderWinglet has no registered instance {instance_id}",
                },
            )
            return

        # GATE TICKET (when this brain minted one): the open must prove it came from
        # a handle that ran sizing + the compliance gate, not from a stray publisher.
        if self.gate_secret is not None:
            check = verify_ticket(
                self.gate_secret,
                payload.get("gate_ticket"),
                payload,
                account_id=inst.account_id,
            )
            if not check.ok:
                _log.warning(
                    "paper-trader BLOCKED signal from %s: %s (%s)",
                    instance_id,
                    check.reason,
                    check.detail,
                )
                self._enqueue_publish(
                    f"strategy.trade_rejected.{instance_id}",
                    {
                        "ticket_id": int(payload.get("ticket_id", 0)),
                        "instrument": instrument,
                        "reason": check.reason,
                        "detail": check.detail,
                    },
                )
                return

        # Assign ticket — strategy receives this in the PendingFill sync return
        # and uses it to correlate the eventual FillEvent.
        ticket_id = inst.next_ticket
        inst.next_ticket += 1

        # Queued at "now" — falls back to bar.close_time when we have a bar.
        # Important for next-bar-open semantics: the order can ONLY fill at a
        # bar whose open_time_utc > queued_at.
        queued_at = self._latest_bar_time_for(instrument)
        max_bars = payload.get("max_bars_in_trade")
        # Phase 7+ sub-7h (P10) — non-MARKET orders carry extra payload fields.
        # Missing/MARKET orders preserve legacy queue shape.
        order_type = str(payload.get("order_type", "market"))
        limit_price = payload.get("limit_price")
        stop_trigger_price = payload.get("stop_trigger_price")
        expires_after_bars = payload.get("expires_after_bars")
        po = _PendingOrder(
            ticket_id=ticket_id,
            instance_id=instance_id,
            instrument=instrument,
            direction=str(direction),
            lots=float(payload.get("lots", 0.0)),
            stop_price=float(payload.get("stop_price", 0.0)),
            target_price=float(payload.get("target_price", 0.0)),
            queued_at=queued_at,
            max_bars_in_trade=int(max_bars) if max_bars is not None else None,
            order_type=order_type,
            limit_price=float(limit_price) if limit_price is not None else None,
            stop_trigger_price=(
                float(stop_trigger_price) if stop_trigger_price is not None else None
            ),
            expires_after_bars=(
                int(expires_after_bars) if expires_after_bars is not None else None
            ),
        )
        inst.pending_orders.append(po)
        # Phase 7+ sub-7h: persist non-MARKET orders for crash recovery
        self._persist_pending_order(inst, po)

    def _handle_close_request(self, payload: dict) -> dict:
        """Queue a close (full or partial) for an open ticket. Fills at
        next-bar open — fair-fill symmetry per doctrine §17.2 (A6, 6e.2).

        Partial closes: `fraction` field in payload (default 1.0 = full).
        Phase 7+ — payload["fraction"] absent = full close (backwards-compat).

        Dedupe: a duplicate close_request for an already-queued ticket is a
        no-op so retries don't double-process. NB: dedupe is at the ticket
        level, not (ticket, fraction) — a strategy that wants two consecutive
        partials must wait for the first PartialCloseEvent before requesting
        the second (correct usage; same constraint as live brokers).

        Always answers the caller (canonical contract): an unknown instance or
        ticket is a `not_found` rejection, not a silent drop.
        """
        instance_id = payload.get("instance_id")
        ticket = require_int(payload.get("ticket"), "ticket")
        reason = str(payload.get("reason", "manual_close"))
        fraction = require_float(payload.get("fraction", 1.0), "fraction")
        if not (0.0 < fraction <= 1.0):
            raise CommandRejected(ERR_BAD_REQUEST, f"fraction must be in (0, 1], got {fraction}")
        inst = self._instances.get(instance_id) if instance_id else None
        if inst is None:
            raise CommandRejected(
                ERR_NOT_FOUND, f"unknown instance {instance_id!r}: no open paper book"
            )
        if ticket not in inst.open_positions:
            raise CommandRejected(
                ERR_NOT_FOUND,
                f"ticket {ticket} is not open on {instance_id}",
                detail={"open_tickets": sorted(inst.open_positions)},
            )
        if any(pc.ticket == ticket for pc in inst.pending_closes):
            return {"ticket": ticket, "queued": True, "duplicate": True, "fraction": fraction}
        pos = inst.open_positions[ticket]
        queued_at = self._latest_bar_time_for(pos.instrument)
        inst.pending_closes.append(
            _PendingClose(
                ticket=ticket,
                instance_id=instance_id,
                instrument=pos.instrument,
                reason=reason,
                queued_at=queued_at,
                fraction=fraction,
            )
        )
        return {
            "ticket": ticket,
            "instance_id": instance_id,
            "instrument": pos.instrument,
            "queued": True,
            "fraction": fraction,
            "reason": reason,
        }

    def _handle_modify_request(self, payload: dict) -> dict:
        """Queue an SL/TP modify for an open ticket. Applies at next candle
        (deterministic ordering vs same-bar fills).

        Payload: {instance_id, ticket, reason, stop_price?, target_price?}.
        At least one of stop_price / target_price / partial_tp_price must be
        present — or `breakeven: true`, which lets the *engine* set the stop to
        the entry price (an operator "move to break-even" without the UI ever
        inventing a price).

        Dedupe: only one pending modify per ticket. Subsequent modify_request
        for an already-queued ticket replaces the pending entry (so the
        strategy can correct a trailing stop without waiting).
        """
        instance_id = payload.get("instance_id")
        ticket = require_int(payload.get("ticket"), "ticket")
        reason = str(payload.get("reason", ""))
        new_sl = payload.get("stop_price")
        new_tp = payload.get("target_price")
        # Phase 9 (MUSTDO #13) — optional partial-TP registration in the same call.
        ptp = payload.get("partial_tp_price")
        ptp_frac = payload.get("partial_tp_fraction")
        ptp_be = payload.get("move_sl_to_be_after_partial")
        breakeven = bool(payload.get("breakeven"))
        if new_sl is None and new_tp is None and ptp is None and not breakeven:
            raise CommandRejected(
                ERR_BAD_REQUEST,
                "modify needs stop_price, target_price, partial_tp_price or breakeven",
            )
        inst = self._instances.get(instance_id) if instance_id else None
        if inst is None:
            raise CommandRejected(
                ERR_NOT_FOUND, f"unknown instance {instance_id!r}: no open paper book"
            )
        if ticket not in inst.open_positions:
            raise CommandRejected(
                ERR_NOT_FOUND,
                f"ticket {ticket} is not open on {instance_id}",
                detail={"open_tickets": sorted(inst.open_positions)},
            )
        pos = inst.open_positions[ticket]
        if breakeven and new_sl is None:
            new_sl = pos.entry_price
            reason = reason or "breakeven"
            # Never widen the stop: an operator BE-move only ever reduces risk.
            if (pos.direction == "long" and new_sl < pos.stop_price) or (
                pos.direction == "short" and new_sl > pos.stop_price
            ):
                raise CommandRejected(
                    ERR_BAD_REQUEST,
                    f"breakeven at {new_sl} would widen the stop {pos.stop_price} "
                    f"on a {pos.direction} position",
                    detail={"entry_price": pos.entry_price, "stop_price": pos.stop_price},
                )
        queued_at = self._latest_bar_time_for(pos.instrument)
        # Replace any existing pending modify for this ticket (strategy may
        # update trailing stop multiple times before the next candle)
        inst.pending_modifies = [pm for pm in inst.pending_modifies if pm.ticket != ticket]
        inst.pending_modifies.append(
            _PendingModify(
                ticket=ticket,
                instance_id=instance_id,
                instrument=pos.instrument,
                reason=reason,
                queued_at=queued_at,
                new_stop_price=float(new_sl) if new_sl is not None else None,
                new_target_price=float(new_tp) if new_tp is not None else None,
                partial_tp_price=float(ptp) if ptp is not None else None,
                partial_tp_fraction=float(ptp_frac) if ptp_frac is not None else None,
                move_sl_to_be_after_partial=bool(ptp_be) if ptp_be is not None else None,
            )
        )
        return {
            "ticket": ticket,
            "instance_id": instance_id,
            "instrument": pos.instrument,
            "queued": True,
            "stop_price": float(new_sl) if new_sl is not None else None,
            "target_price": float(new_tp) if new_tp is not None else None,
            "partial_tp_price": float(ptp) if ptp is not None else None,
            "reason": reason,
        }

    def _handle_cancel_order_request(self, payload: dict) -> None:
        """Drop a pending limit/stop order + emit trade_rejected.

        Phase 7+ sub-7h (P10). BusAccountHandle has already validated
        ticket existence in its own cache before publishing this request,
        but the paper-trader does its own existence check (defense in
        depth). Unknown ticket here = silently dropped (no synthetic
        rejection — the BusAccountHandle would've raised one upstream).

        On success: publishes `strategy.trade_rejected.<id>` with
        reason="cancelled_by_strategy" + audit log row. The
        BusAccountHandle's _apply_pending_resolved (invoked via
        OrchestratorWinglet on the rejection) drops the cache entry.
        """
        instance_id = payload.get("instance_id")
        ticket = int(payload.get("ticket", 0))
        cancel_reason = str(payload.get("reason", ""))
        inst = self._instances.get(instance_id) if instance_id else None
        if inst is None:
            return
        # Find + remove the pending order
        idx = next(
            (i for i, po in enumerate(inst.pending_orders) if po.ticket_id == ticket),
            None,
        )
        if idx is None:
            return
        po = inst.pending_orders.pop(idx)
        # Phase 7+ sub-7h: drop the persisted pending_orders row
        self._delete_pending_order(inst, ticket)
        self._enqueue_publish(
            f"strategy.trade_rejected.{inst.instance_id}",
            {
                "ticket_id": ticket,
                "instrument": po.instrument,
                "reason": "cancelled_by_strategy",
                "detail": cancel_reason or f"cancel_order_request for {po.order_type}",
            },
        )
        self._enqueue_publish(
            "logs.audit",
            {
                "action_category": "system",
                "action_type": "ORDER_CANCELLED_BY_STRATEGY",
                "severity": "info",
                "actor": "paper-trader",
                "target": inst.instance_id,
                "context_json": {
                    "instrument": po.instrument,
                    "ticket_id": ticket,
                    "order_type": po.order_type,
                    "reason": cancel_reason,
                },
            },
        )

    def _handle_modify_order_request(self, payload: dict) -> None:
        """Mutate a pending limit/stop order's fields + emit order_modified.

        Phase 7+ sub-7h (P10). Validates field combinations against the
        cached order_type. Invalid combos (limit_price on a STOP, or
        stop_trigger_price on a LIMIT) emit a trade_rejected with
        reason="invalid_modify". The BusAccountHandle catches most of
        these upstream, but paper-trader re-validates defensively.

        On success: publishes `strategy.order_modified.<id>` with the
        OrderModifyAckEvent payload shape so OrchestratorWinglet can
        route it to the strategy + _apply_order_modify the cache. Audit
        log row written for compliance trail.
        """
        instance_id = payload.get("instance_id")
        ticket = int(payload.get("ticket", 0))
        reason = str(payload.get("reason", ""))
        new_limit = payload.get("limit_price")
        new_trigger = payload.get("stop_trigger_price")
        new_sl = payload.get("stop_price")
        new_tp = payload.get("target_price")
        new_exp = payload.get("expires_after_bars")

        if (
            new_limit is None
            and new_trigger is None
            and new_sl is None
            and new_tp is None
            and new_exp is None
        ):
            return  # nothing to do — BusAccountHandle already rejected upstream

        inst = self._instances.get(instance_id) if instance_id else None
        if inst is None:
            return
        po = next((p for p in inst.pending_orders if p.ticket_id == ticket), None)
        if po is None:
            return

        # Defensive order_type compat check (same logic as BusAccountHandle)
        is_limit = po.order_type in ("buy_limit", "sell_limit")
        is_stop = po.order_type in ("buy_stop", "sell_stop")
        if is_limit and new_trigger is not None:
            self._reject_invalid_modify(inst, po, "stop_trigger_price")
            return
        if is_stop and new_limit is not None:
            self._reject_invalid_modify(inst, po, "limit_price")
            return

        # Apply mutations
        if new_limit is not None:
            po.limit_price = float(new_limit)
        if new_trigger is not None:
            po.stop_trigger_price = float(new_trigger)
            # If a STOP order was already triggered, modifying the trigger
            # un-triggers it — the new trigger must be crossed again. This
            # matches MT5 semantics: modifying a triggered stop resets.
            po.triggered_at_bar_time = None
        if new_sl is not None:
            po.stop_price = float(new_sl)
        if new_tp is not None:
            po.target_price = float(new_tp)
        if new_exp is not None:
            po.expires_after_bars = int(new_exp)
        # Phase 7+ sub-7h: persist mutations for crash recovery
        self._update_pending_order(inst, po)

        modified_at = self._latest_bar_time_for(po.instrument)
        self._enqueue_publish(
            f"strategy.order_modified.{inst.instance_id}",
            {
                "instance_id": inst.instance_id,
                "ticket_id": ticket,
                "instrument": po.instrument,
                "new_limit_price": float(new_limit) if new_limit is not None else None,
                "new_stop_trigger_price": (float(new_trigger) if new_trigger is not None else None),
                "new_stop_price": float(new_sl) if new_sl is not None else None,
                "new_target_price": float(new_tp) if new_tp is not None else None,
                "new_expires_after_bars": int(new_exp) if new_exp is not None else None,
                "modified_at": modified_at.isoformat(),
                "reason": reason,
            },
        )
        self._enqueue_publish(
            "logs.audit",
            {
                "action_category": "system",
                "action_type": "ORDER_MODIFIED",
                "severity": "info",
                "actor": "paper-trader",
                "target": inst.instance_id,
                "context_json": {
                    "instrument": po.instrument,
                    "ticket_id": ticket,
                    "order_type": po.order_type,
                    "modified_fields": [
                        k
                        for k, v in (
                            ("limit_price", new_limit),
                            ("stop_trigger_price", new_trigger),
                            ("stop_price", new_sl),
                            ("target_price", new_tp),
                            ("expires_after_bars", new_exp),
                        )
                        if v is not None
                    ],
                    "reason": reason,
                },
            },
        )

    def _reject_invalid_modify(
        self, inst: _InstanceState, po: _PendingOrder, bad_field: str
    ) -> None:
        """Emit trade_rejected reason="invalid_modify" without mutating the
        pending order. Helper for _handle_modify_order_request."""
        self._enqueue_publish(
            f"strategy.trade_rejected.{inst.instance_id}",
            {
                "ticket_id": po.ticket_id,
                "instrument": po.instrument,
                "reason": "invalid_modify",
                "detail": f"cannot modify {bad_field} on a {po.order_type} order",
            },
        )

    def _handle_candle(self, payload: dict) -> None:
        """Update market data + drive next-bar-open fills + SL/TP detection."""
        try:
            bar = self._bar_from_payload(payload)
        except (KeyError, ValueError, TypeError) as e:
            _log.warning("PaperTraderWinglet got malformed candle payload: %s", e)
            return

        self._current_bars[bar.symbol] = bar

        # For every instance:
        #   (1) fill any pending opens at this bar's open ± slippage
        #   (2) fill any pending closes (full or partial) at this bar's open
        #       ± slippage (A6: same next-bar-open semantics as opens —
        #       symmetric fair fill)
        #   (3) apply any pending SL/TP modifies (pure state mutation —
        #       order: modifies AFTER fills so the strategy can BE-move on
        #       the same bar as the partial trigger)
        #   (4) check SL/TP on surviving open positions
        for inst in self._instances.values():
            self._process_pending_for_bar(inst, bar)
            self._process_pending_closes_for_bar(inst, bar)
            self._process_pending_modifies_for_bar(inst, bar)
            self._check_sl_tp_for_bar(inst, bar)

        # Phase 9.C: publish per-account state for every account touching this
        # instrument, using BAR TIME as ts_utc (keeps the gate's staleness check
        # correct during replay). Mark-to-market equity is fresh after the loop.
        self._publish_account_states(bar.open_time_utc, trigger="poll")

    def _publish_account_states(self, ts_utc: datetime, *, trigger: str) -> None:
        """Build + enqueue an account.state.<id> snapshot per account that has
        at least one registered instance (Phase 9.C — feeds the SEC1 gate cache).
        """
        if ts_utc.tzinfo is None:
            ts_utc = ts_utc.replace(tzinfo=UTC)
        for account_id in self._account_state_source.account_ids_for(self._instances):
            snap = self._account_state_source.build_snapshot(
                account_id,
                self._instances,
                ts_utc,
                trigger=trigger,
                open_positions=self._open_position_payloads(account_id),
            )
            if snap is not None:
                self._enqueue_publish(f"account.state.{account_id}", snap)

    def _open_position_payloads(self, account_id: str) -> list[dict]:
        """Per-position detail for the cockpit.

        Emits the FULL `account_state.models.PositionSnapshot` field set plus the
        cockpit extras (`instance_id`, `account_id`, `trade_id`). That matters: the
        compliance gate rehydrates these rows with `snapshot_from_payload`, so a
        missing key does not degrade gracefully — it drops the whole snapshot and the
        gate rejects every order with `account_state_missing`.

        Progress toward SL/TP is a percentage of the entry→level distance (0 at entry,
        100 at the level).
        """
        rows: list[dict] = []
        for instance_id, inst in self._instances.items():
            if inst.account_id != account_id:
                continue
            for pos in inst.open_positions.values():
                costs = self.cost_model.get(pos.instrument)
                risk_span = abs(pos.entry_price - pos.stop_price)
                target_span = abs(pos.target_price - pos.entry_price)
                move = (
                    pos.current_price - pos.entry_price
                    if pos.direction == "long"
                    else pos.entry_price - pos.current_price
                )
                rows.append(
                    {
                        # cockpit / command routing
                        "instance_id": instance_id,
                        "account_id": account_id,
                        "ticket": pos.ticket,
                        # PositionSnapshot fields (gate + persister rehydrate these)
                        "trade_id": pos.trade_id,
                        "instrument": pos.instrument,
                        "direction": pos.direction,
                        "lots": pos.lots,
                        "entry_price": pos.entry_price,
                        "current_price": pos.current_price,
                        "stop_price": pos.stop_price,
                        "target_price": pos.target_price,
                        "risk_at_entry_usd": pos.risk_at_entry_usd,
                        "target_at_entry_usd": pos.target_at_entry_usd,
                        "rr_at_entry": pos.rr_at_entry,
                        "unrealized_pnl_usd": costs.pnl_in_usd(
                            direction=pos.direction,
                            entry=pos.entry_price,
                            exit_price=pos.current_price,
                            lots=pos.lots,
                        ),
                        "current_r": (
                            (pos.current_price - pos.entry_price)
                            * (1.0 if pos.direction == "long" else -1.0)
                            * pos.lots
                            / pos.risk_at_entry_usd
                            if pos.risk_at_entry_usd > 0
                            else 0.0
                        ),
                        "pct_to_tp": move / target_span * 100.0 if target_span > 0 else 0.0,
                        "pct_to_sl": -move / risk_span * 100.0 if risk_span > 0 else 0.0,
                        "opened_at": pos.opened_at.isoformat(),
                        "is_orphan": False,
                    }
                )
        return rows

    def _handle_crisis_kill_all(self) -> None:
        """Close all open positions across all instances at current bar close."""
        for inst in self._instances.values():
            for ticket in list(inst.open_positions.keys()):
                pos = inst.open_positions[ticket]
                bar = self._current_bars.get(pos.instrument)
                if bar is None:
                    continue
                self._finalize_close(inst, pos, exit_price=bar.close, reason="crisis_kill", bar=bar)

    def _handle_quote(self, payload: dict) -> None:
        """Cache latest quote per instrument. Used by spread re-check at
        fill time (P2, wires up in sub-phase 7e).
        """
        instrument = payload.get("instrument")
        if not instrument:
            return
        self._latest_quotes[instrument] = payload

    def _handle_news_event_imminent(self, payload: dict) -> None:
        """News.event_imminent.<id> → force-close open positions + cancel
        pending orders on AFFECTED accounts (FTMO-strict, Phase 7+ P1).

        "Affected" = the position/order's instrument contains any of the
        event's affected currency codes as a substring (e.g. USD news →
        affects AUDUSD, USDJPY, XAUUSD, but not EURGBP).

        Crypto positions are also affected by major fiat news (BTC/ETH
        react to USD events). Therefore: substring match on instrument is
        intentional. If a strategy wants to NOT close crypto on fiat news,
        it must run on a custom non-FTMO account that doesn't subscribe to
        the dispatch — currently no such pattern in v1.
        """
        currencies = payload.get("currencies") or []
        if not currencies:
            return
        event_id = payload.get("event_id", "")
        # Currencies are uppercase strings; instrument check is uppercase substring
        currency_set = {c.upper() for c in currencies if c}

        def _affected_by(instrument: str) -> bool:
            inst_upper = instrument.upper()
            return any(c in inst_upper for c in currency_set)

        for inst in self._instances.values():
            # Force-close affected open positions
            for ticket in list(inst.open_positions.keys()):
                pos = inst.open_positions.get(ticket)
                if pos is None or not _affected_by(pos.instrument):
                    continue
                bar = self._current_bars.get(pos.instrument)
                if bar is None:
                    # No market data — can't compute exit price yet. Defer:
                    # the dispatch will be retried (caller is idempotent).
                    # In practice the news-importer dispatches at T-70min so
                    # market data is virtually always available.
                    _log.warning(
                        "News event %s for currencies %s: instance %s has open"
                        " position on %s but no current bar — skipping (will"
                        " auto-close on next candle).",
                        event_id,
                        currencies,
                        inst.instance_id,
                        pos.instrument,
                    )
                    continue
                costs = self.cost_model.get(pos.instrument)
                slip = costs.slippage_price()
                exit_price = (bar.close - slip) if pos.direction == "long" else (bar.close + slip)
                self._finalize_close(
                    inst, pos, exit_price=exit_price, reason="news_force_close", bar=bar
                )
                # Audit row via logs.audit (FTMO compliance trail)
                self._enqueue_publish(
                    "logs.audit",
                    {
                        "action_category": "system",
                        "action_type": "NEWS_FORCE_CLOSE",
                        "severity": "warn",
                        "actor": "paper-trader",
                        "target": inst.instance_id,
                        "context_json": {
                            "event_id": event_id,
                            "currencies": list(currencies),
                            "instrument": pos.instrument,
                            "ticket": pos.ticket,
                            "trade_id": pos.trade_id,
                        },
                    },
                )

            # Cancel affected pending orders
            remaining_pending: list = []
            for po in inst.pending_orders:
                if _affected_by(po.instrument):
                    # Phase 7+ sub-7h: drop the persisted pending_orders row
                    self._delete_pending_order(inst, po.ticket_id)
                    self._enqueue_publish(
                        f"strategy.trade_rejected.{inst.instance_id}",
                        {
                            "ticket_id": po.ticket_id,
                            "instrument": po.instrument,
                            "reason": "news_cancelled",
                            "detail": f"news event {event_id} cancelled pending order",
                        },
                    )
                    self._enqueue_publish(
                        "logs.audit",
                        {
                            "action_category": "system",
                            "action_type": "NEWS_CANCEL_PENDING",
                            "severity": "info",
                            "actor": "paper-trader",
                            "target": inst.instance_id,
                            "context_json": {
                                "event_id": event_id,
                                "currencies": list(currencies),
                                "instrument": po.instrument,
                                "ticket_id": po.ticket_id,
                            },
                        },
                    )
                else:
                    remaining_pending.append(po)
            inst.pending_orders = remaining_pending

    # ---------- Fill engine ----------

    def _process_pending_for_bar(self, inst: _InstanceState, bar: Bar) -> None:
        """Process pending orders for this bar — dispatch per order_type.

        Phase 7+ sub-7h (P10) — 5 order types:
          MARKET:  fill at bar.open + slippage when bar.open_time > queued_at
          BUY_LIMIT / SELL_LIMIT: fill exactly at limit_price when the bar
            crosses it (no slippage at fill — already in cost_bps per V2)
          BUY_STOP / SELL_STOP: two-phase. On the first eligible bar where
            the trigger crosses, record triggered_at_bar_time. On the NEXT
            eligible bar fill at bar.open + slippage (MARKET-style fill).

        Expiry: bars_seen_since_queue counts every bar of this instrument
        observed after queued_at. If counter >= expires_after_bars and the
        order hasn't filled, cancel + publish trade_rejected reason="order_expired".
        """
        if not inst.pending_orders:
            return
        bar_open_time = bar.open_time_utc
        if bar_open_time.tzinfo is None:
            bar_open_time = bar_open_time.replace(tzinfo=UTC)

        remaining: list[_PendingOrder] = []
        for po in inst.pending_orders:
            if po.instrument != bar.symbol:
                remaining.append(po)
                continue
            # No look-ahead: same-bar-as-queue is never fillable for any type
            if bar_open_time <= po.queued_at:
                remaining.append(po)
                continue

            # Phase 7+ sub-7h: count this bar against the expiry budget.
            # We increment BEFORE the fill check so an order with
            # expires_after_bars=N gets exactly N chances to fill.
            po.bars_seen_since_queue += 1

            filled = self._try_fill_pending(inst, po, bar)
            if filled:
                continue  # don't re-queue, it filled

            # Did this bar push past expiry?
            # Phase 7+ sub-7h (audit fix S1): a STOP order that just triggered
            # is mid-execution — its fill is pending the NEXT bar's open. We
            # must not expire it here, otherwise a STOP with
            # expires_after_bars=1 would always die on the trigger bar before
            # its Phase B fill can run. STOPs in "triggered" state are
            # guaranteed one more bar; the next bar's expiry check will
            # legitimately fire if Phase B somehow couldn't fill (e.g. no
            # bar arrives because the instance was paused).
            is_triggered_stop = po.triggered_at_bar_time is not None and po.order_type in (
                "buy_stop",
                "sell_stop",
            )
            if (
                po.expires_after_bars is not None
                and po.bars_seen_since_queue >= po.expires_after_bars
                and not is_triggered_stop
            ):
                self._expire_pending(inst, po, bar)
                continue

            remaining.append(po)
        inst.pending_orders = remaining

    def _try_fill_pending(self, inst: _InstanceState, po: _PendingOrder, bar: Bar) -> bool:
        """Dispatch to the per-type fill rule. Returns True if filled this bar.

        Caller has already confirmed: bar.symbol == po.instrument AND
        bar.open_time > po.queued_at. The dispatch decides whether the bar
        actually triggers a fill given the order_type.
        """
        ot = po.order_type
        if ot == "market":
            self._fill_pending(inst, po, bar)
            return True
        if ot in ("buy_limit", "sell_limit"):
            return self._try_fill_limit(inst, po, bar)
        if ot in ("buy_stop", "sell_stop"):
            return self._try_fill_stop(inst, po, bar)
        # Unknown order_type — log + drop (shouldn't happen if BusAccountHandle
        # validates upstream, but defensive)
        _log.warning(
            "PaperTrader: unknown order_type %r for ticket %d — dropping",
            ot,
            po.ticket_id,
        )
        return False

    def _try_fill_limit(self, inst: _InstanceState, po: _PendingOrder, bar: Bar) -> bool:
        """LIMIT fill: exact at limit_price if bar touches it.

        BUY_LIMIT: bar.low <= limit_price → fill at limit_price exactly.
        SELL_LIMIT: bar.high >= limit_price → fill at limit_price exactly.
        Locked decision (7h.0 #1): NO slippage on limit fills — V2 cost_bps
        already models the cost; double-counting would be wrong.
        """
        if po.limit_price is None:  # should never happen — validated upstream
            return False
        if po.direction == "long":  # BUY_LIMIT
            if bar.low <= po.limit_price:
                self._fill_at_price(inst, po, fill_price=po.limit_price, bar=bar)
                return True
        else:  # SELL_LIMIT
            if bar.high >= po.limit_price:
                self._fill_at_price(inst, po, fill_price=po.limit_price, bar=bar)
                return True
        return False

    def _try_fill_stop(self, inst: _InstanceState, po: _PendingOrder, bar: Bar) -> bool:
        """STOP fill: two-phase trigger → next-bar-open fill.

        Phase A (not yet triggered): on the bar where BUY_STOP's
        bar.high >= stop_trigger (or SELL_STOP's bar.low <= stop_trigger),
        record `triggered_at_bar_time = bar.open_time` and DO NOT fill.

        Phase B (already triggered): on the next bar where
        bar.open_time > triggered_at_bar_time, fill at bar.open + slippage
        (MARKET-style). Locked decision (7h.0 #2).
        """
        if po.stop_trigger_price is None:  # should never happen
            return False
        bar_open_time = bar.open_time_utc
        if bar_open_time.tzinfo is None:
            bar_open_time = bar_open_time.replace(tzinfo=UTC)

        if po.triggered_at_bar_time is None:
            # Phase A — has the trigger condition been met yet?
            if po.direction == "long":  # BUY_STOP
                triggered = bar.high >= po.stop_trigger_price
            else:  # SELL_STOP
                triggered = bar.low <= po.stop_trigger_price
            if triggered:
                po.triggered_at_bar_time = bar_open_time
                # Phase 7+ sub-7h: persist the trigger transition
                inst_state = self._instances.get(po.instance_id)
                if inst_state is not None:
                    self._update_pending_order(inst_state, po)
            return False  # never fill on the trigger bar itself

        # Phase B — order was triggered on a previous bar; fill at this open
        if bar_open_time > po.triggered_at_bar_time:
            self._fill_pending(inst, po, bar)  # reuses MARKET fill path
            return True
        return False

    def _expire_pending(self, inst: _InstanceState, po: _PendingOrder, bar: Bar) -> None:
        """Cancel a pending order that reached expires_after_bars without fill.

        Publishes strategy.trade_rejected with reason="order_expired" + an
        audit-grade log row. The order is silently dropped from the queue
        by the caller (we don't re-append). Mirrors the news_cancelled
        pattern for symmetry.
        """
        # Phase 7+ sub-7h: drop the persisted pending_orders row
        self._delete_pending_order(inst, po.ticket_id)
        self._enqueue_publish(
            f"strategy.trade_rejected.{inst.instance_id}",
            {
                "ticket_id": po.ticket_id,
                "instrument": po.instrument,
                "reason": "order_expired",
                "detail": (
                    f"pending {po.order_type} order reached "
                    f"expires_after_bars={po.expires_after_bars}"
                ),
            },
        )
        self._enqueue_publish(
            "logs.audit",
            {
                "action_category": "system",
                "action_type": "ORDER_EXPIRED",
                "severity": "info",
                "actor": "paper-trader",
                "target": inst.instance_id,
                "context_json": {
                    "instrument": po.instrument,
                    "ticket_id": po.ticket_id,
                    "order_type": po.order_type,
                    "expires_after_bars": po.expires_after_bars,
                    "bars_seen_since_queue": po.bars_seen_since_queue,
                    "bar_open_time": bar.open_time_utc.isoformat(),
                },
            },
        )

    def _fill_at_price(
        self, inst: _InstanceState, po: _PendingOrder, *, fill_price: float, bar: Bar
    ) -> None:
        """Fill a pending order at a CALLER-SUPPLIED price (no slippage applied).

        Used by the LIMIT path where the locked design dictates an exact
        fill at limit_price. For MARKET + STOP-after-trigger paths, the
        existing `_fill_pending` is used (which derives fill price from
        bar.open + slippage).

        Mirror of the second half of _fill_pending — refactored as a shared
        helper so the LIMIT path reuses the Trade/Leg persistence + event
        publish without duplicating the boilerplate.
        """
        costs = self.cost_model.get(po.instrument)
        risk_at_entry_usd = abs(
            costs.pnl_in_usd(
                direction=po.direction,
                entry=fill_price,
                exit_price=po.stop_price,
                lots=po.lots,
            )
        )
        target_at_entry_usd = abs(
            costs.pnl_in_usd(
                direction=po.direction,
                entry=fill_price,
                exit_price=po.target_price,
                lots=po.lots,
            )
        )
        rr = target_at_entry_usd / risk_at_entry_usd if risk_at_entry_usd > 0 else 0.0

        trade_id = f"paper_{inst.instance_id}_{uuid.uuid4().hex[:8]}"
        commission_entry = costs.commission_per_lot_usd * po.lots
        opened_at = bar_close_time(bar)

        # Persist Trade + opening Leg (same shape as _fill_pending)
        with Session(self.journals_engine) as session:
            session.add(
                Trade(
                    trade_id=trade_id,
                    ticket_id=po.ticket_id,  # sub-7L INT1: preserve for recovery
                    instance_id=inst.instance_id,
                    account_id=inst.account_id,
                    account_type="paper",
                    magic=inst.magic,
                    instrument=po.instrument,
                    direction=po.direction,
                    order_type=po.order_type,  # 7h: stamps which order type filled
                    entry_time=opened_at,
                    entry_price=fill_price,
                    entry_size_lots=po.lots,
                    stop_price=po.stop_price,
                    target_price=po.target_price,
                    risk_at_entry_usd=risk_at_entry_usd,
                    target_at_entry_usd=target_at_entry_usd,
                    rr_at_entry=rr,
                    costs_usd=commission_entry,
                    status="open",
                )
            )
            session.flush()
            session.add(
                Leg(
                    leg_id=f"{trade_id}_l1",
                    trade_id=trade_id,
                    leg_number=1,
                    leg_type="initial",
                    fill_time=opened_at,
                    size_lots=po.lots,
                    price=fill_price,
                    slippage_pips=0.0,  # LIMIT fills at exact price, no slippage
                    commission_usd=commission_entry,
                )
            )
            # Phase 7+ sub-7h (audit fix R1): drop pending_orders row in the
            # SAME transaction as the Trade INSERT so a mid-commit failure
            # can't leave both rows persisted (which would cause recovery to
            # double-up the fill).
            self._delete_pending_order_in_session(session, inst, po.ticket_id)
            session.commit()

        pos = _OpenPosition(
            ticket=po.ticket_id,
            trade_id=trade_id,
            instance_id=inst.instance_id,
            instrument=po.instrument,
            direction=po.direction,
            lots=po.lots,
            entry_price=fill_price,
            stop_price=po.stop_price,
            target_price=po.target_price,
            risk_at_entry_usd=risk_at_entry_usd,
            target_at_entry_usd=target_at_entry_usd,
            rr_at_entry=rr,
            commission_entry_usd=commission_entry,
            current_price=bar.close,
            opened_at=opened_at,
            max_bars_in_trade=po.max_bars_in_trade,
            bars_seen_since_fill=0,
        )
        inst.open_positions[po.ticket_id] = pos
        inst.original_lots[po.ticket_id] = po.lots
        inst.next_leg_no[trade_id] = 1
        inst.balance -= commission_entry
        self._recompute_equity(inst)

        self._enqueue_publish(
            f"strategy.trade_opened.{inst.instance_id}",
            {
                "instance_id": inst.instance_id,
                "ticket_id": po.ticket_id,
                "trade_id": trade_id,
                "instrument": po.instrument,
                "direction": po.direction,
                "lots": po.lots,
                "fill_price": fill_price,
                "fill_time": opened_at.isoformat(),
                "stop_price": po.stop_price,
                "target_price": po.target_price,
                "risk_at_entry_usd": risk_at_entry_usd,
                "target_at_entry_usd": target_at_entry_usd,
                "rr_at_entry": rr,
                "commission_usd": commission_entry,
                "slippage_pips": 0.0,
            },
        )

    def _process_pending_closes_for_bar(self, inst: _InstanceState, bar: Bar) -> None:
        """Fill any pending closes (full or partial) whose queue time <
        this bar's open time.

        Symmetric to `_process_pending_for_bar` for opens (A6, 6e.2). Exit
        price = `fill_price_for_close(mid=bar.open, ...)`. A position that
        already closed via SL/TP (or was crisis-killed) before its pending
        close fired is silently dropped from the queue.

        Phase 7+: dispatches to `_finalize_partial_close` if pc.fraction <
        1.0 (position remains open with reduced lots), or `_finalize_close`
        for full closes (position removed).
        """
        if not inst.pending_closes:
            return
        bar_open_time = bar.open_time_utc
        if bar_open_time.tzinfo is None:
            bar_open_time = bar_open_time.replace(tzinfo=UTC)

        remaining: list[_PendingClose] = []
        for pc in inst.pending_closes:
            if pc.instrument != bar.symbol:
                remaining.append(pc)
                continue
            if bar_open_time <= pc.queued_at:
                remaining.append(pc)
                continue
            pos = inst.open_positions.get(pc.ticket)
            if pos is None:
                continue
            costs = self.cost_model.get(pos.instrument)
            exit_price = fill_price_for_close(direction=pos.direction, mid=bar.open, costs=costs)
            if pc.fraction >= 1.0:
                self._finalize_close(inst, pos, exit_price=exit_price, reason=pc.reason, bar=bar)
            else:
                self._finalize_partial_close(
                    inst,
                    pos,
                    exit_price=exit_price,
                    reason=pc.reason,
                    fraction=pc.fraction,
                    bar=bar,
                )
        inst.pending_closes = remaining

    def _process_pending_modifies_for_bar(self, inst: _InstanceState, bar: Bar) -> None:
        """Apply any pending SL/TP modifies whose queue time < this bar's
        open time. Pure state mutation + Leg record. No fill, no PnL.

        Order vs partial close on the same bar: partial close runs FIRST
        (in `_process_pending_closes_for_bar`), so a strategy can on bar N
        request a partial-at-TP1 + a BE-move on the remainder, and on bar
        N+1 both apply, partial first then BE-move (correct ordering for
        the typical "scale out → BE the rest" pattern).
        """
        if not inst.pending_modifies:
            return
        bar_open_time = bar.open_time_utc
        if bar_open_time.tzinfo is None:
            bar_open_time = bar_open_time.replace(tzinfo=UTC)

        remaining: list[_PendingModify] = []
        for pm in inst.pending_modifies:
            if pm.instrument != bar.symbol:
                remaining.append(pm)
                continue
            if bar_open_time <= pm.queued_at:
                remaining.append(pm)
                continue
            pos = inst.open_positions.get(pm.ticket)
            if pos is None:
                # Position closed before modify could apply — drop silently
                continue
            self._apply_modify(inst, pos, pm, bar=bar)
        inst.pending_modifies = remaining

    def _apply_modify(
        self,
        inst: _InstanceState,
        pos: _OpenPosition,
        pm: _PendingModify,
        *,
        bar: Bar,
    ) -> None:
        """Mutate position SL/TP, write a Leg journal row, publish
        strategy.trade_modified.<id> with the new values.
        """
        if pm.new_stop_price is not None:
            pos.stop_price = pm.new_stop_price
        if pm.new_target_price is not None:
            pos.target_price = pm.new_target_price
        # Phase 9 (MUSTDO #13) — register the engine-native partial-TP. Checked
        # intrabar in _check_sl_tp_for_bar BEFORE SL/TP on subsequent bars.
        if pm.partial_tp_price is not None:
            pos.partial_tp_price = pm.partial_tp_price
            if pm.partial_tp_fraction is not None:
                pos.partial_tp_fraction = pm.partial_tp_fraction
            if pm.move_sl_to_be_after_partial is not None:
                pos.move_sl_to_be_after_partial = pm.move_sl_to_be_after_partial
        modified_at = bar_close_time(bar)
        leg_no = self._next_leg_no(inst, pos.trade_id)

        with Session(self.journals_engine) as session:
            session.add(
                Leg(
                    leg_id=f"{pos.trade_id}_mod{leg_no}",
                    trade_id=pos.trade_id,
                    leg_number=leg_no,
                    leg_type="modify",
                    fill_time=modified_at,
                    size_lots=0.0,  # no lots moved on a modify
                    price=0.0,  # no fill price on a modify
                    slippage_pips=0.0,
                    commission_usd=0.0,
                )
            )
            # Optionally update Trade.stop_price/target_price so the journal
            # reflects current SL/TP (analytics + state recovery rely on this)
            trade = session.get(Trade, pos.trade_id)
            if trade is not None:
                if pm.new_stop_price is not None:
                    trade.stop_price = pm.new_stop_price
                if pm.new_target_price is not None:
                    trade.target_price = pm.new_target_price
                trade.last_updated = datetime.now(tz=UTC)
            session.commit()

        # Publish modify ack — shape matches ModifyAckEvent dataclass
        self._enqueue_publish(
            f"strategy.trade_modified.{inst.instance_id}",
            {
                "instance_id": inst.instance_id,
                "ticket_id": pos.ticket,
                "trade_id": pos.trade_id,
                "instrument": pos.instrument,
                "new_stop_price": pm.new_stop_price,  # None if unchanged
                "new_target_price": pm.new_target_price,  # None if unchanged
                "modified_at": modified_at.isoformat(),
                "reason": pm.reason,
            },
        )

    def _finalize_partial_close(
        self,
        inst: _InstanceState,
        pos: _OpenPosition,
        *,
        exit_price: float,
        reason: str,
        fraction: float,
        bar: Bar,
    ) -> None:
        """Close `fraction` of a position. Reduces pos.lots, writes a
        partial_close Leg, publishes strategy.trade_partial_closed.<id>.
        Position remains in open_positions with reduced lots.

        R-multiple math: PnL on the closed portion is computed against the
        ORIGINAL risk at entry (so a 50% partial at +1R contributes 0.5R to
        the strategy total — same convention as research backtest_runner V2).
        """
        original_lots = inst.original_lots.get(pos.ticket, pos.lots)
        # Lots being closed on THIS partial (relative to current remaining)
        closing_lots = pos.lots * fraction
        remaining_lots = pos.lots - closing_lots
        # Commission charged on the closing portion only
        costs = self.cost_model.get(pos.instrument)
        commission = costs.commission_per_lot_usd * closing_lots
        gross_pnl = costs.pnl_in_usd(
            direction=pos.direction,
            entry=pos.entry_price,
            exit_price=exit_price,
            lots=closing_lots,
        )
        net_pnl = gross_pnl - commission
        # R against ORIGINAL risk (proportional — risk per lot is constant)
        partial_r = net_pnl / pos.risk_at_entry_usd if pos.risk_at_entry_usd > 0 else 0.0
        exit_time = bar_close_time(bar)
        leg_no = self._next_leg_no(inst, pos.trade_id)

        with Session(self.journals_engine) as session:
            session.add(
                Leg(
                    leg_id=f"{pos.trade_id}_p{leg_no}",
                    trade_id=pos.trade_id,
                    leg_number=leg_no,
                    leg_type="partial_close",
                    fill_time=exit_time,
                    size_lots=closing_lots,
                    price=exit_price,
                    slippage_pips=costs.slippage_pips,
                    commission_usd=commission,
                )
            )
            # Trade row stays "open" — partials don't close the trade.
            # last_updated bump so analytics knows something happened.
            trade = session.get(Trade, pos.trade_id)
            if trade is not None:
                trade.last_updated = datetime.now(tz=UTC)
                # costs_usd accumulates total commission paid over partials
                trade.costs_usd = (trade.costs_usd or 0.0) + commission
            session.commit()

        # Mutate position — reduce lots, keep ticket
        pos.lots = remaining_lots
        # Reduce risk_at_entry_usd proportionally so any future close/SL hit
        # computes R correctly against the remaining size. We DON'T touch
        # original_lots — that's the entry-time invariant.
        if original_lots > 0:
            pos.risk_at_entry_usd = pos.risk_at_entry_usd * (
                remaining_lots / (remaining_lots + closing_lots)
            )
            pos.target_at_entry_usd = pos.target_at_entry_usd * (
                remaining_lots / (remaining_lots + closing_lots)
            )
        # Apply realized P&L to balance + recompute equity
        inst.balance += net_pnl
        self._recompute_equity(inst)

        # Publish partial_close — payload mirrors PartialCloseEvent dataclass
        self._enqueue_publish(
            f"strategy.trade_partial_closed.{inst.instance_id}",
            {
                "instance_id": inst.instance_id,
                "ticket_id": pos.ticket,
                "trade_id": pos.trade_id,
                "instrument": pos.instrument,
                "fraction_closed": fraction,
                "closed_lots": closing_lots,
                "remaining_lots": remaining_lots,
                "exit_price": exit_price,
                "exit_time": exit_time.isoformat(),
                "reason": reason,
                "partial_pnl_usd": net_pnl,
                "partial_r_multiple": partial_r,
            },
        )

    # ---------- pending_orders persistence (Phase 7+ sub-7h P10) ----------
    #
    # Non-MARKET pending orders are persisted to journals.db.pending_orders so
    # a paper-trader restart can reconstitute the queue. MARKET orders are
    # NOT persisted — they only sit in memory for ~1 bar and worst-case loss
    # on restart is acceptable (strategy can re-issue on the next on_candle).
    #
    # Row lifecycle:
    #   INSERT on _handle_signal (non-MARKET, after queueing in memory)
    #   UPDATE on STOP trigger transition (status pending→triggered + timestamp)
    #   UPDATE on _handle_modify_order_request (mutated fields + last_updated)
    #   DELETE on fill (via _fill_at_price or _fill_pending) / cancel / expire /
    #          news_cancel — every path that removes from inst.pending_orders

    def _pending_order_id(self, instance_id: str, ticket_id: int) -> str:
        """Synthetic globally-unique PK. Mirrors trade_id format."""
        return f"po_{instance_id}_{ticket_id}"

    def _persist_pending_order(self, inst: _InstanceState, po: _PendingOrder) -> None:
        """INSERT a journals.db.pending_orders row for a non-MARKET pending order.

        Caller has already appended to inst.pending_orders. Silent no-op for
        MARKET (no persistence). DB failure logged + swallowed — pending-order
        persistence is best-effort observability, not in the trade-event
        critical path."""
        if po.order_type == "market":
            return
        try:
            with Session(self.journals_engine) as session:
                session.add(
                    PendingOrder(
                        order_id=self._pending_order_id(inst.instance_id, po.ticket_id),
                        ticket_id=po.ticket_id,
                        instance_id=inst.instance_id,
                        account_id=inst.account_id,
                        magic=inst.magic,
                        instrument=po.instrument,
                        direction=po.direction,
                        lots=po.lots,
                        stop_price=po.stop_price,
                        target_price=po.target_price,
                        order_type=po.order_type,
                        limit_price=po.limit_price,
                        stop_trigger_price=po.stop_trigger_price,
                        expires_after_bars=po.expires_after_bars,
                        max_bars_in_trade=po.max_bars_in_trade,
                        queued_at=po.queued_at,
                        bars_seen_since_queue=po.bars_seen_since_queue,
                        triggered_at_bar_time=po.triggered_at_bar_time,
                        status="pending",
                    )
                )
                session.commit()
        except Exception as e:  # noqa: BLE001
            _log.warning("PendingOrder INSERT failed for ticket %d: %s", po.ticket_id, e)

    def _update_pending_order(self, inst: _InstanceState, po: _PendingOrder) -> None:
        """UPDATE the persisted row to match in-memory state. Called after
        STOP trigger transitions or modify_order mutations. No-op for
        MARKET (no row exists) or if the row went missing somehow."""
        if po.order_type == "market":
            return
        order_id = self._pending_order_id(inst.instance_id, po.ticket_id)
        try:
            with Session(self.journals_engine) as session:
                row = session.get(PendingOrder, order_id)
                if row is None:
                    return
                row.lots = po.lots
                row.stop_price = po.stop_price
                row.target_price = po.target_price
                row.limit_price = po.limit_price
                row.stop_trigger_price = po.stop_trigger_price
                row.expires_after_bars = po.expires_after_bars
                row.max_bars_in_trade = po.max_bars_in_trade
                row.bars_seen_since_queue = po.bars_seen_since_queue
                row.triggered_at_bar_time = po.triggered_at_bar_time
                row.status = "triggered" if po.triggered_at_bar_time is not None else "pending"
                row.last_updated = datetime.now(tz=UTC)
                session.commit()
        except Exception as e:  # noqa: BLE001
            _log.warning("PendingOrder UPDATE failed for ticket %d: %s", po.ticket_id, e)

    def _delete_pending_order(self, inst: _InstanceState, ticket_id: int) -> None:
        """DELETE the persisted row. Idempotent — no-op if it didn't exist
        (which is the case for MARKET tickets). Called from every fill /
        cancel / expire / news-cancel path."""
        order_id = self._pending_order_id(inst.instance_id, ticket_id)
        try:
            with Session(self.journals_engine) as session:
                row = session.get(PendingOrder, order_id)
                if row is not None:
                    session.delete(row)
                    session.commit()
        except Exception as e:  # noqa: BLE001
            _log.warning("PendingOrder DELETE failed for ticket %d: %s", ticket_id, e)

    def _delete_pending_order_in_session(
        self, session: Session, inst: _InstanceState, ticket_id: int
    ) -> None:
        """Atomic-with-caller variant of _delete_pending_order.

        Phase 7+ sub-7h (audit fix R1): the LIMIT + STOP fill paths INSERT a
        Trade row and DELETE the pending_orders row in a SINGLE Session/
        transaction so a partial-failure can't leave both the Trade and the
        PendingOrder rows persisted (which on restart would cause recovery
        to double-up: an open Trade republish + a recovered PendingOrder
        for the same ticket). Caller commits."""
        order_id = self._pending_order_id(inst.instance_id, ticket_id)
        row = session.get(PendingOrder, order_id)
        if row is not None:
            session.delete(row)

    def _next_leg_no(self, inst: _InstanceState, trade_id: str) -> int:
        """Allocate next leg_number for a trade. Initial fill = 1 (set in
        _fill_pending). Subsequent partials/modifies/closes get 2, 3, ...
        """
        n = inst.next_leg_no.get(trade_id, 1) + 1
        inst.next_leg_no[trade_id] = n
        return n

    def _fill_pending(self, inst: _InstanceState, po: _PendingOrder, bar: Bar) -> None:
        """Fill a pending order at this bar's open + slippage. Writes Trade
        row + Leg + publishes strategy.trade_opened.<id>.
        """
        costs = self.cost_model.get(po.instrument)
        # Next-bar-open: fill at bar.open ± half-spread ± slippage
        # fill_price_for_open uses mid; we pass bar.open as the mid for that bar
        fill_price = fill_price_for_open(direction=po.direction, mid=bar.open, costs=costs)

        # Locked-at-entry economics — same math as v1 PaperAccountHandle
        risk_at_entry_usd = abs(
            costs.pnl_in_usd(
                direction=po.direction,
                entry=fill_price,
                exit_price=po.stop_price,
                lots=po.lots,
            )
        )
        target_at_entry_usd = abs(
            costs.pnl_in_usd(
                direction=po.direction,
                entry=fill_price,
                exit_price=po.target_price,
                lots=po.lots,
            )
        )
        rr = target_at_entry_usd / risk_at_entry_usd if risk_at_entry_usd > 0 else 0.0

        trade_id = f"paper_{inst.instance_id}_{uuid.uuid4().hex[:8]}"
        commission_entry = costs.commission_per_lot_usd * po.lots
        opened_at = bar_close_time(bar)

        # Persist Trade + opening Leg
        with Session(self.journals_engine) as session:
            session.add(
                Trade(
                    trade_id=trade_id,
                    ticket_id=po.ticket_id,  # sub-7L INT1: preserve for recovery
                    instance_id=inst.instance_id,
                    account_id=inst.account_id,
                    account_type="paper",
                    magic=inst.magic,
                    instrument=po.instrument,
                    direction=po.direction,
                    order_type=po.order_type,  # 7h: stamps which order type filled
                    entry_time=opened_at,
                    entry_price=fill_price,
                    entry_size_lots=po.lots,
                    stop_price=po.stop_price,
                    target_price=po.target_price,
                    risk_at_entry_usd=risk_at_entry_usd,
                    target_at_entry_usd=target_at_entry_usd,
                    rr_at_entry=rr,
                    costs_usd=commission_entry,
                    status="open",
                )
            )
            session.flush()  # FK ordering for Leg insert
            session.add(
                Leg(
                    leg_id=f"{trade_id}_l1",
                    trade_id=trade_id,
                    leg_number=1,
                    leg_type="initial",
                    fill_time=opened_at,
                    size_lots=po.lots,
                    price=fill_price,
                    slippage_pips=costs.slippage_pips,
                    commission_usd=commission_entry,
                )
            )
            # Phase 7+ sub-7h (audit fix R1): STOP-after-trigger fills via
            # this path too — drop the persisted pending_orders row in the
            # SAME transaction. No-op for MARKET (never persisted).
            self._delete_pending_order_in_session(session, inst, po.ticket_id)
            session.commit()

        # In-memory mirror
        pos = _OpenPosition(
            ticket=po.ticket_id,
            trade_id=trade_id,
            instance_id=inst.instance_id,
            instrument=po.instrument,
            direction=po.direction,
            lots=po.lots,
            entry_price=fill_price,
            stop_price=po.stop_price,
            target_price=po.target_price,
            risk_at_entry_usd=risk_at_entry_usd,
            target_at_entry_usd=target_at_entry_usd,
            rr_at_entry=rr,
            commission_entry_usd=commission_entry,
            current_price=bar.close,
            opened_at=opened_at,
            max_bars_in_trade=po.max_bars_in_trade,
            bars_seen_since_fill=0,
        )
        inst.open_positions[po.ticket_id] = pos
        # Track entry-time lots invariant for partial-close R math
        inst.original_lots[po.ticket_id] = po.lots
        # Initial fill = leg 1; subsequent legs auto-increment via _next_leg_no
        inst.next_leg_no[trade_id] = 1
        inst.balance -= commission_entry
        self._recompute_equity(inst)

        # Publish trade_opened — payload mirrors FillEvent dataclass shape
        # so 6d.5 can route directly to strategy.on_position_update
        self._enqueue_publish(
            f"strategy.trade_opened.{inst.instance_id}",
            {
                "instance_id": inst.instance_id,
                "ticket_id": po.ticket_id,
                "trade_id": trade_id,
                "instrument": po.instrument,
                "direction": po.direction,
                "lots": po.lots,
                "fill_price": fill_price,
                "fill_time": opened_at.isoformat(),
                "stop_price": po.stop_price,
                "target_price": po.target_price,
                "risk_at_entry_usd": risk_at_entry_usd,
                "target_at_entry_usd": target_at_entry_usd,
                "rr_at_entry": rr,
                "commission_usd": commission_entry,
                "slippage_pips": costs.slippage_pips,
            },
        )

    def _check_sl_tp_for_bar(self, inst: _InstanceState, bar: Bar) -> None:
        """Check SL/TP hits + time-stop for open positions on this instrument.

        Order: SL/TP intra-bar exits win over time-stop. If a bar both ages
        the position past max_bars AND hits SL/TP, we treat it as SL/TP (real
        market exit beats arbitrary time-stop). Bar counter increments AFTER
        SL/TP check so the fill-bar itself is NOT counted.
        """
        for ticket in list(inst.open_positions.keys()):
            pos = inst.open_positions.get(ticket)
            if pos is None or pos.instrument != bar.symbol:
                continue
            pos.current_price = bar.close

            # Phase 9 (MUSTDO #13) — engine-native partial-TP FIRST (mirrors
            # research _check_exit ordering): a bar that touches both the partial
            # level AND the SL books the partial (at the exact price) + BE-protects
            # the remainder before the SL fills. Registered next-bar via _apply_modify
            # so it can never fire on the entry bar itself.
            if (
                pos.partial_tp_price is not None
                and not pos.partial_taken
                and pos.partial_tp_fraction > 0
            ):
                ptp = pos.partial_tp_price
                touched = (pos.direction == "long" and bar.high >= ptp) or (
                    pos.direction == "short" and bar.low <= ptp
                )
                if touched:
                    self._finalize_partial_close(
                        inst,
                        pos,
                        exit_price=ptp,
                        reason="partial_tp1",
                        fraction=pos.partial_tp_fraction,
                        bar=bar,
                    )
                    if pos.move_sl_to_be_after_partial:
                        pos.stop_price = pos.entry_price
                    pos.partial_taken = True

            costs = self.cost_model.get(pos.instrument)
            slip = costs.slippage_price()
            closed = False
            if pos.direction == "long":
                if bar.low <= pos.stop_price:
                    exit_price = (
                        bar.open - slip if bar.open <= pos.stop_price else pos.stop_price - slip
                    )
                    self._finalize_close(inst, pos, exit_price=exit_price, reason="sl_hit", bar=bar)
                    closed = True
                elif bar.high >= pos.target_price:
                    exit_price = (
                        bar.open - slip if bar.open >= pos.target_price else pos.target_price - slip
                    )
                    self._finalize_close(inst, pos, exit_price=exit_price, reason="tp_hit", bar=bar)
                    closed = True
            else:  # short
                if bar.high >= pos.stop_price:
                    exit_price = (
                        bar.open + slip if bar.open >= pos.stop_price else pos.stop_price + slip
                    )
                    self._finalize_close(inst, pos, exit_price=exit_price, reason="sl_hit", bar=bar)
                    closed = True
                elif bar.low <= pos.target_price:
                    exit_price = (
                        bar.open + slip if bar.open <= pos.target_price else pos.target_price + slip
                    )
                    self._finalize_close(inst, pos, exit_price=exit_price, reason="tp_hit", bar=bar)
                    closed = True

            if closed:
                continue

            # Phase 7+ (P3): time-in-trade enforcement. Increment counter AFTER
            # SL/TP check so the fill bar itself isn't counted (we only count
            # bars where the position was already open at bar-open).
            pos.bars_seen_since_fill += 1
            if (
                pos.max_bars_in_trade is not None
                and pos.bars_seen_since_fill >= pos.max_bars_in_trade
            ):
                # Force-close at bar close (not bar open — time-stop is a
                # bar-close decision, not an intra-bar event).
                exit_price = (bar.close - slip) if pos.direction == "long" else (bar.close + slip)
                self._finalize_close(inst, pos, exit_price=exit_price, reason="time_stop", bar=bar)

        self._recompute_equity(inst)

    def _finalize_close(
        self,
        inst: _InstanceState,
        pos: _OpenPosition,
        *,
        exit_price: float,
        reason: str,
        bar: Bar,
    ) -> None:
        """Close a position. Writes Leg + updates Trade + publishes trade_closed."""
        costs = self.cost_model.get(pos.instrument)
        commission_exit = costs.commission_per_lot_usd * pos.lots
        gross_pnl = costs.pnl_in_usd(
            direction=pos.direction,
            entry=pos.entry_price,
            exit_price=exit_price,
            lots=pos.lots,
        )
        net_pnl = gross_pnl - commission_exit
        exit_time = bar_close_time(bar)
        r_multiple = net_pnl / pos.risk_at_entry_usd if pos.risk_at_entry_usd > 0 else 0.0

        # Final-leg number must respect partials/modifies that ran first
        leg_no = self._next_leg_no(inst, pos.trade_id)
        with Session(self.journals_engine) as session:
            trade = session.get(Trade, pos.trade_id)
            if trade is not None:
                trade.exit_time = exit_time
                trade.exit_price = exit_price
                trade.exit_reason = reason
                trade.r_multiple = r_multiple
                trade.pnl_usd = net_pnl
                trade.pnl_pct_account = net_pnl / inst.balance * 100.0 if inst.balance > 0 else 0.0
                # Accumulate costs (partials may have added some already)
                trade.costs_usd = (trade.costs_usd or 0.0) + commission_exit
                trade.status = "closed"
                trade.last_updated = datetime.now(tz=UTC)
            session.add(
                Leg(
                    leg_id=f"{pos.trade_id}_close",
                    trade_id=pos.trade_id,
                    leg_number=leg_no,
                    leg_type="full_close",
                    fill_time=exit_time,
                    size_lots=pos.lots,
                    price=exit_price,
                    slippage_pips=costs.slippage_pips,
                    commission_usd=commission_exit,
                )
            )
            session.commit()

        # Apply realized P&L, drop from open + cleanup bookkeeping
        inst.balance += net_pnl
        inst.open_positions.pop(pos.ticket, None)
        inst.original_lots.pop(pos.ticket, None)
        inst.next_leg_no.pop(pos.trade_id, None)
        self._recompute_equity(inst)

        # Publish trade_closed — shape matches CloseEvent dataclass
        self._enqueue_publish(
            f"strategy.trade_closed.{inst.instance_id}",
            {
                "instance_id": inst.instance_id,
                "ticket_id": pos.ticket,
                "trade_id": pos.trade_id,
                "instrument": pos.instrument,
                "exit_price": exit_price,
                "exit_time": exit_time.isoformat(),
                "exit_reason": reason,
                "r_multiple": r_multiple,
                "pnl_usd": net_pnl,
            },
        )

    # ---------- State recovery ----------

    async def _recover_state(self) -> None:
        """On startup, read open Trade rows from journals + rebuild state.

        Also restores realized cash per instance (audit H16): rehydrating only the
        open positions reset every paper book to `initial_balance` on restart, which
        zeroed the DD gate and put a cliff in the equity curve.
        """
        with Session(self.journals_engine) as session:
            open_trades = (
                session.execute(
                    select(Trade).where(Trade.status == "open").where(Trade.account_type == "paper")
                )
                .scalars()
                .all()
            )
            realized = {
                iid: float(total or 0.0)
                for iid, total in session.execute(
                    select(Trade.instance_id, func.coalesce(func.sum(Trade.pnl_usd), 0.0))
                    .where(Trade.status == "closed", Trade.account_type == "paper")
                    .group_by(Trade.instance_id)
                ).all()
            }
            entry_fees = {
                iid: float(total or 0.0)
                for iid, total in session.execute(
                    select(Trade.instance_id, func.coalesce(func.sum(Leg.commission_usd), 0.0))
                    .join(Leg, Leg.trade_id == Trade.trade_id)
                    .where(
                        Leg.leg_type == "initial",
                        Trade.status == "closed",
                        Trade.account_type == "paper",
                    )
                    .group_by(Trade.instance_id)
                ).all()
            }
            accounts = {
                iid: aid
                for iid, aid in session.execute(
                    select(Trade.instance_id, Trade.account_id)
                    .where(Trade.account_type == "paper")
                    .distinct()
                ).all()
            }

        # Seed every known paper instance with its realized cash before the open
        # positions are rehydrated (the loop below then only adds the positions).
        for iid, account_id in accounts.items():
            delta = realized.get(iid, 0.0) - entry_fees.get(iid, 0.0)
            balance = self.initial_balance + delta
            self._instances.setdefault(
                iid,
                _InstanceState(
                    instance_id=iid,
                    account_id=account_id,
                    magic=self._lookup_magic_for_instance(iid) or 0,
                    balance=balance,
                    equity=balance,
                ),
            )

        if not open_trades:
            _log.info("paper-trader state recovery: no open paper trades found")
            return

        recovered = 0
        for trade in open_trades:
            magic = self._lookup_magic_for_instance(trade.instance_id)
            inst = self._instances.setdefault(
                trade.instance_id,
                _InstanceState(
                    instance_id=trade.instance_id,
                    account_id=trade.account_id,
                    magic=magic or trade.magic,
                    balance=self.initial_balance,
                    equity=self.initial_balance,
                ),
            )
            # Phase 7+ sub-7L (audit fix INT1): restore the original
            # ticket_id the strategy stored in its state.json. Pre-fix this
            # path used fresh inst.next_ticket which broke
            # strategy↔platform correlation (strategy's close_position(42)
            # → unknown_ticket because handle cache had 1003 instead).
            # Legacy rows pre-INT1 have ticket_id=NULL — fall back to the
            # old fresh-allocation path so we don't crash on old data.
            if trade.ticket_id is not None:
                ticket = trade.ticket_id
                # Ratchet next_ticket past recovered to avoid future
                # collisions (mirrors _recover_pending_orders pattern)
                if ticket >= inst.next_ticket:
                    inst.next_ticket = ticket + 1
            else:
                ticket = inst.next_ticket
                inst.next_ticket += 1
            inst.open_positions[ticket] = _OpenPosition(
                ticket=ticket,
                trade_id=trade.trade_id,
                instance_id=trade.instance_id,
                instrument=trade.instrument,
                direction=trade.direction,
                lots=trade.entry_size_lots,
                entry_price=trade.entry_price,
                stop_price=trade.stop_price,
                target_price=trade.target_price,
                risk_at_entry_usd=trade.risk_at_entry_usd,
                target_at_entry_usd=trade.target_at_entry_usd,
                rr_at_entry=trade.rr_at_entry,
                commission_entry_usd=trade.costs_usd,
                current_price=trade.entry_price,  # best we have until next candle
                opened_at=trade.entry_time,
            )
            # Restore partial-close bookkeeping. We don't persist per-leg state
            # to journals at trade-row level — entry_size_lots IS the original,
            # current lots come from Trade.entry_size_lots (legs may have closed
            # portions but recovery is approximate). For accurate post-restart
            # partial R math, deploy with auto-recovery test coverage; otherwise
            # the strategy may need to re-derive its own pending state.
            inst.original_lots[ticket] = trade.entry_size_lots
            # Next leg = whatever is already in the DB +1. Cheap fetch:
            with Session(self.journals_engine) as ses:
                leg_count = ses.execute(select(Leg).where(Leg.trade_id == trade.trade_id)).all()
            inst.next_leg_no[trade.trade_id] = max(1, len(leg_count))
            # Republish trade_opened so subscribers rebuild their caches
            self._enqueue_publish(
                f"strategy.trade_opened.{trade.instance_id}",
                {
                    "instance_id": trade.instance_id,
                    "ticket_id": ticket,
                    "trade_id": trade.trade_id,
                    "instrument": trade.instrument,
                    "direction": trade.direction,
                    "lots": trade.entry_size_lots,
                    "fill_price": trade.entry_price,
                    "fill_time": trade.entry_time.isoformat(),
                    "stop_price": trade.stop_price,
                    "target_price": trade.target_price,
                    "risk_at_entry_usd": trade.risk_at_entry_usd,
                    "target_at_entry_usd": trade.target_at_entry_usd,
                    "rr_at_entry": trade.rr_at_entry,
                    "commission_usd": trade.costs_usd,
                    "slippage_pips": 0.0,
                    "recovered": True,
                },
            )
            recovered += 1
        _log.info("paper-trader state recovery: %d open trades restored", recovered)

        # Phase 7+ sub-7h (P10) — restore pending limit/stop orders from
        # journals.db.pending_orders. MARKET orders are NOT persisted
        # (transient, acceptable loss on restart). For each persisted row,
        # rebuild the _PendingOrder in inst.pending_orders so the next
        # candle drives the existing fill rules. We do NOT republish
        # anything — the strategy's BusAccountHandle cache still believes
        # the order is pending (its state lives in the strategy's own
        # state.json + memory).
        await self._recover_pending_orders()

    async def _recover_pending_orders(self) -> None:
        """Rebuild inst.pending_orders from journals.db.pending_orders rows."""
        with Session(self.journals_engine) as session:
            rows = session.execute(select(PendingOrder)).scalars().all()

        if not rows:
            _log.info("paper-trader state recovery: no pending orders persisted")
            return

        recovered = 0
        skipped = 0
        for row in rows:
            # Phase 7+ sub-7h (audit fix R2): only restore paper-account
            # pending orders. If the source account_id is missing from
            # platform.db or has been re-typed (paper → demo → live), skip
            # — phantom-instance prevention. Mirrors the gate in
            # `_handle_spawn_completed`.
            if self._lookup_account_type(row.account_id) != "paper":
                _log.info(
                    "paper-trader recovery: skipping PendingOrder %s — "
                    "account %s is not paper (orphan or re-typed)",
                    row.order_id,
                    row.account_id,
                )
                skipped += 1
                continue
            magic = self._lookup_magic_for_instance(row.instance_id)
            inst = self._instances.setdefault(
                row.instance_id,
                _InstanceState(
                    instance_id=row.instance_id,
                    account_id=row.account_id,
                    magic=magic or row.magic,
                    balance=self.initial_balance,
                    equity=self.initial_balance,
                ),
            )
            # Keep next_ticket past any recovered ticket so future signals
            # don't collide. The same logic the open-trades branch needed
            # uses different tickets (assigned fresh), but pending-order
            # tickets are the same ID the strategy still tracks — restore
            # them verbatim and ratchet next_ticket up if needed.
            if row.ticket_id >= inst.next_ticket:
                inst.next_ticket = row.ticket_id + 1
            # SQLite roundtrip may strip tzinfo — normalize to UTC-aware so
            # the bar-eligibility comparison (bar_open_time <= queued_at)
            # doesn't raise on naive-vs-aware mismatch.
            queued_at = row.queued_at
            if queued_at.tzinfo is None:
                queued_at = queued_at.replace(tzinfo=UTC)
            triggered_at = row.triggered_at_bar_time
            if triggered_at is not None and triggered_at.tzinfo is None:
                triggered_at = triggered_at.replace(tzinfo=UTC)
            po = _PendingOrder(
                ticket_id=row.ticket_id,
                instance_id=row.instance_id,
                instrument=row.instrument,
                direction=row.direction,
                lots=row.lots,
                stop_price=row.stop_price,
                target_price=row.target_price,
                queued_at=queued_at,
                max_bars_in_trade=row.max_bars_in_trade,
                order_type=row.order_type,
                limit_price=row.limit_price,
                stop_trigger_price=row.stop_trigger_price,
                expires_after_bars=row.expires_after_bars,
                bars_seen_since_queue=row.bars_seen_since_queue,
                triggered_at_bar_time=triggered_at,
            )
            inst.pending_orders.append(po)
            recovered += 1
        _log.info(
            "paper-trader state recovery: %d pending orders restored "
            "(%d skipped as non-paper orphans)",
            recovered,
            skipped,
        )

    # ---------- Helpers ----------

    def _lookup_account_type(self, account_id: str) -> str:
        with Session(self.platform_engine) as session:
            acc = session.get(Account, account_id)
        return acc.account_type if acc is not None else "unknown"

    def _lookup_magic_for_instance(self, instance_id: str) -> int | None:
        """Phase 9 (D2): the trade tag is the UNIQUE per-instance magic stored on
        the Instance row — NOT the magic_base in the instance_id's 2nd segment.
        Reading the base would re-collide V10a/V10b/V11 at the broker. Falls back
        to None if no Instance row (caller defaults safely).
        """
        with Session(self.platform_engine) as session:
            inst = session.get(Instance, instance_id)
        return inst.magic if inst is not None else None

    def _latest_bar_time_for(self, instrument: str) -> datetime:
        """Returns the OPEN time of the most recent bar — used as the
        "this signal was triggered during bar N" marker. A subsequent bar
        with open_time > queued_at is bar N+1 (or later), and the next-bar-
        open fill check at the top of _process_pending_for_bar then passes.
        """
        bar = self._current_bars.get(instrument)
        if bar is None:
            return datetime.now(tz=UTC)
        ot = bar.open_time_utc
        if ot.tzinfo is None:
            ot = ot.replace(tzinfo=UTC)
        return ot

    def _recompute_equity(self, inst: _InstanceState) -> None:
        unrealized = 0.0
        for p in inst.open_positions.values():
            costs = self.cost_model.get(p.instrument)
            unrealized += costs.pnl_in_usd(
                direction=p.direction,
                entry=p.entry_price,
                exit_price=p.current_price,
                lots=p.lots,
            )
        inst.equity = inst.balance + unrealized

    def _bar_from_payload(self, payload: dict) -> Bar:
        open_time = payload["open_time_utc"]
        if isinstance(open_time, str):
            open_time = datetime.fromisoformat(open_time)
        if open_time.tzinfo is None:
            open_time = open_time.replace(tzinfo=UTC)
        tf_raw = payload["timeframe"]
        timeframe = Timeframe(tf_raw) if isinstance(tf_raw, str) else tf_raw
        return Bar(
            symbol=payload["symbol"],
            timeframe=timeframe,
            open_time_utc=open_time,
            open=float(payload["open"]),
            high=float(payload["high"]),
            low=float(payload["low"]),
            close=float(payload["close"]),
            volume=float(payload.get("volume", 0.0)),
            source=payload.get("source", "bus"),
        )

    def _enqueue_publish(self, topic: str, payload: dict) -> None:
        try:
            self._publish_queue.put_nowait((topic, payload))
        except asyncio.QueueFull:
            _log.warning("paper-trader publish queue full; dropping %s", topic)

    async def _publisher_loop(self) -> None:
        """Drain publish queue → bus. Decouples sync handlers from async I/O."""
        try:
            while True:
                topic, payload = await self._publish_queue.get()
                try:
                    await self.publish(topic, payload)
                except Exception as e:  # noqa: BLE001 — observability
                    _log.warning("paper-trader publish failed for %s: %s", topic, e)
        except asyncio.CancelledError:
            raise

    # ---------- Test introspection helpers ----------

    def get_instance_state(self, instance_id: str) -> _InstanceState | None:
        """For tests — read-only access to per-instance state."""
        return self._instances.get(instance_id)
