"""BrokerBridgeWinglet — the demo/live fill engine (Phase 9.E step 2).

The demo/live counterpart of PaperTraderWinglet. Where paper-trader simulates
fills next-bar-open, this bridge sends REAL orders to a broker (via the
`BrokerClient` seam) and relays the broker's fills back on the SAME bus topics —
so the orchestrator routing + strategy on_position_update path is identical to
paper.

ONE bridge instance == ONE account × terminal == ONE BrokerClient connection. The
supervisor (9.E step 4) runs one per demo/live account, each in its own process so
MT5's one-connection-per-process rule + fault isolation hold.

Safety (Stijn's requirement): every order passes the ExecutionArmingGate FIRST.
An un-armed / wrong-account / magic-mismatched signal is hard-blocked before
order_send and answered with `strategy.trade_rejected` — the platform fails CLOSED
for real money. The upstream SEC1 compliance gate (DD/news/weekend) still runs in
BusAccountHandle before the signal is ever published; this is the second, real-
order-chokepoint layer.

With a `gate_secret` (production), the bridge also demands a `gate_ticket` on the
signal: an HMAC over the exact order, minted by the handle that ran the gate. That
is what stops a local process that only knows the topic name from ordering a size
the platform never approved (`modules/strategy_harness/gate_ticket.py`).

Scope (step 2): instance registration + arming, the OPEN path (signal → arming →
order_send → trade_opened), and rejection. Close/modify/cancel reuse the same seam
+ arming and land alongside the broader integration in later steps.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from dataclasses import dataclass
from datetime import UTC, datetime

from bus.message import MessageEnvelope
from bus.rpc import ERR_BAD_REQUEST, ERR_INTERNAL, ERR_NOT_FOUND, CommandRejected
from modules.strategy_harness.gate_ticket import verify_ticket
from winglets.base import BaseWinglet, require_float, require_int, with_instance_id

from .arming import ExecutionArmingGate
from .broker_client import BrokerClient, BrokerError, OrderSide


@dataclass
class _OpenMirror:
    """Minimal per-ticket mirror the bridge keeps for open positions, so
    close/modify can build their result payloads (instrument, trade_id, lots).
    The broker is the source of truth for fills; this is just routing context.
    """

    instance_id: str
    ticket: int
    trade_id: str
    instrument: str
    direction: str
    lots: float
    entry_price: float
    stop_price: float
    target_price: float
    risk_at_entry_usd: float
    # Phase 9 (MUSTDO #13 Impl 1) — engine-native partial-TP on the live path.
    # IC Markets MT5 is a HEDGING account: an exact-price closing-limit can't
    # reduce a position, so the bridge watches candles and MARKET-closes the
    # fraction on the bar that touches partial_tp_price, then moves SL→BE.
    partial_tp_price: float | None = None
    partial_tp_fraction: float = 0.0
    move_sl_to_be_after_partial: bool = False
    partial_taken: bool = False


_log = logging.getLogger(__name__)


def _r_multiple(pnl_usd: float, risk_at_entry_usd: float) -> float:
    """R = realized PnL / fixed risk-at-entry. 0.0 when risk is unknown/zero."""
    if risk_at_entry_usd and risk_at_entry_usd > 0.0:
        return pnl_usd / risk_at_entry_usd
    return 0.0


class BrokerBridgeWinglet(BaseWinglet):
    """Drives one account's BrokerClient from bus signals, arming-gated."""

    def __init__(
        self,
        *,
        account_id: str,
        broker: BrokerClient,
        bus_url: str = "ws://127.0.0.1:7777",
        cost_model=None,  # noqa: ANN001 — optional CostModel for risk-at-entry in USD
        gate_secret: str | None = None,
    ) -> None:
        # name carries account_id so multiple bridges (one per account) are
        # distinct winglet identities on the bus.
        self.name = f"broker-bridge-{account_id}"
        super().__init__(bus_url=bus_url)
        self.account_id = account_id
        self.broker = broker
        # When set, a signal must carry a gate_ticket minted with this secret — the
        # executor becomes the last gate instead of a router that trusts the bus.
        # None disables the check (unit tests that publish signals themselves); the
        # production runner refuses to start without one.
        self.gate_secret = gate_secret
        # Strategies place MARKET orders without a USD risk figure; the fill engine
        # derives risk-at-entry from the ACTUAL fill + stop (mirrors paper-trader).
        # With a cost_model → real USD via contract value; without → price-points×lots
        # (the deterministic mock-dry-run convention, unit-consistent with mock PnL).
        self.cost_model = cost_model
        self.arming = ExecutionArmingGate(account_id=account_id)
        # ticket → open-position mirror (routing context for close/modify; the
        # broker is the source of truth for the actual fills).
        self._open: dict[int, _OpenMirror] = {}
        self._publish_queue: asyncio.Queue[tuple[str, dict]] = asyncio.Queue()
        self._publisher_task: asyncio.Task | None = None  # type: ignore[type-arg]

    async def on_start(self) -> None:
        await self.subscribe("strategy.spawn_completed.**")
        await self.subscribe("strategy.signal.**")
        await self.subscribe("strategy.close_request.**")
        await self.subscribe("strategy.modify_request.**")
        await self.subscribe("strategy.cancel_order_request.**")
        # Phase 9 (MUSTDO #13 Impl 1) — watch candles to trigger registered
        # partial-TPs (hedging account → no server-side closing-limit).
        await self.subscribe("candles.**")
        await self.subscribe("crisis.kill_all")
        # Clearing a crisis must restore the arming gate, otherwise orders are
        # silently rejected forever after a kill_all.
        await self.subscribe("crisis.cleared")
        self._publisher_task = asyncio.create_task(
            self._publisher_loop(), name=f"{self.name}-publisher"
        )
        # Establish the broker session (idempotent; MockBrokerClient is a no-op).
        await asyncio.to_thread(self.broker.connect)
        # Phase 9.E step 7: on boot, publish the broker's real open positions so
        # the brain's reconcile consumer can compare them against strategy-state
        # (the subprocess is the only one that can see MT5; the brain decides).
        await self.publish_positions_snapshot(trigger="boot")

    async def publish_positions_snapshot(self, *, trigger: str = "poll") -> None:
        """Read the broker's open positions and publish them for reconciliation.
        Subprocess-side truth source; the brain (ReconcileConsumer) decides."""
        try:
            positions = await asyncio.to_thread(self.broker.positions_get, magic=None)
        except BrokerError as e:
            _log.warning("broker-bridge[%s] positions_get failed: %s", self.account_id, e)
            return
        self._enqueue_publish(
            f"broker.positions.{self.account_id}",
            {
                "account_id": self.account_id,
                "trigger": trigger,
                "positions": [
                    {
                        "ticket": p.ticket,
                        "magic": p.magic,
                        "instrument": p.instrument,
                        "side": p.side.value if hasattr(p.side, "value") else str(p.side),
                        "lots": p.lots,
                        "entry_price": p.entry_price,
                    }
                    for p in positions
                ],
            },
        )

    async def on_stop(self) -> None:
        if self._publisher_task is not None:
            self._publisher_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._publisher_task
            self._publisher_task = None
        with contextlib.suppress(Exception):
            await asyncio.to_thread(self.broker.close)

    async def on_message(self, envelope: MessageEnvelope) -> None:
        topic = envelope.topic
        if topic.startswith("strategy.spawn_completed."):
            self._handle_spawn_completed(envelope.payload)
        elif topic.startswith("strategy.signal."):
            await self._handle_signal(envelope.payload)
        elif topic.startswith("strategy.close_request."):
            payload = with_instance_id(envelope, "strategy.close_request.")
            await self.run_command(envelope, lambda: self._handle_close_request(payload))
        elif topic.startswith("strategy.modify_request."):
            payload = with_instance_id(envelope, "strategy.modify_request.")
            await self.run_command(envelope, lambda: self._handle_modify_request(payload))
        elif topic.startswith("strategy.cancel_order_request."):
            await self._handle_cancel_order_request(envelope.payload)
        elif topic.startswith("candles."):
            await self._handle_candle(envelope.payload)
        elif topic == "crisis.kill_all":
            self._handle_crisis_kill_all()
        elif topic == "crisis.cleared":
            self._handle_crisis_cleared()

    # ---------- Registration / arming ----------

    def _handle_spawn_completed(self, payload: dict) -> None:
        """Arm an instance IFF it belongs to THIS bridge's account. Instances on
        other accounts (and paper) are ignored — the arming gate stays closed for
        anything not explicitly armed here.
        """
        instance_id = payload.get("instance_id")
        account_id = payload.get("account_id")
        account_type = payload.get("account_type", "")
        magic = payload.get("magic")
        if not (instance_id and account_id) or magic is None:
            return
        if account_id != self.account_id:
            return  # not ours — leave un-armed
        # account_type may be absent in the event; only arm demo/live here.
        if account_type not in ("demo", "live"):
            # Default to the bridge's role: a bridge only exists for demo/live,
            # so trust the routing that started us. Record the type as given.
            account_type = account_type or "demo"
        self.arming.arm(
            instance_id=instance_id,
            account_id=account_id,
            account_type=account_type,
            magic=int(magic),
        )
        _log.info(
            "broker-bridge[%s] armed instance %s (magic=%s)", self.account_id, instance_id, magic
        )

    # ---------- Open path ----------

    async def _handle_signal(self, payload: dict) -> None:
        instance_id = payload.get("instance_id")
        instrument = payload.get("instrument")
        direction = payload.get("direction")
        if not (instance_id and instrument and direction):
            return
        ticket_hint = int(payload.get("ticket_id", 0))
        magic = int(payload.get("magic", 0))

        # Pending orders are not implemented on the broker seam (order_send is market
        # only), and silently sending a limit/stop entry as a MARKET fill is a
        # different trade at a different price. Fail closed until the seam supports it.
        order_type = str(payload.get("order_type", "market")).lower()
        if order_type != "market":
            _log.warning(
                "broker-bridge[%s] REJECTED %s signal from %s: unsupported_order_type",
                self.account_id,
                order_type,
                instance_id,
            )
            self._enqueue_publish(
                f"strategy.trade_rejected.{instance_id}",
                {
                    "instance_id": instance_id,
                    "ticket_id": ticket_hint,
                    "instrument": instrument,
                    "reason": "unsupported_order_type",
                    "detail": (
                        f"order_type={order_type!r} is not supported on demo/live yet; "
                        "only MARKET entries place orders (limit/stop would fill at the "
                        "wrong price). Paper accounts do support pending orders."
                    ),
                },
            )
            return

        # GATE TICKET: the signal must prove it came from a handle that ran sizing +
        # the compliance gate. Without this the bridge is a router that trusts
        # whatever the bus says (audit C3).
        if self.gate_secret is not None:
            check = verify_ticket(
                self.gate_secret, payload.get("gate_ticket"), payload, account_id=self.account_id
            )
            if not check.ok:
                _log.warning(
                    "broker-bridge[%s] BLOCKED signal from %s: %s (%s)",
                    self.account_id,
                    instance_id,
                    check.reason,
                    check.detail,
                )
                self._enqueue_publish(
                    f"strategy.trade_rejected.{instance_id}",
                    {
                        "instance_id": instance_id,
                        "ticket_id": ticket_hint,
                        "instrument": instrument,
                        "reason": check.reason,
                        "detail": check.detail,
                    },
                )
                return

        # SAFETY CHOKEPOINT: arming gate before anything touches the broker.
        decision = self.arming.check(instance_id=instance_id, magic=magic)
        if not decision.allowed:
            _log.warning(
                "broker-bridge[%s] BLOCKED signal from %s: %s (%s)",
                self.account_id,
                instance_id,
                decision.reason,
                decision.detail,
            )
            self._enqueue_publish(
                f"strategy.trade_rejected.{instance_id}",
                {
                    "instance_id": instance_id,
                    "ticket_id": ticket_hint,
                    "instrument": instrument,
                    "reason": f"arming_{decision.reason}",
                    "detail": decision.detail,
                },
            )
            return

        if direction not in ("long", "short"):
            # Never guess a side: a typo ("LONG", "buy") must not become a SELL.
            _log.warning(
                "broker-bridge[%s] REJECTED signal from %s: invalid direction %r",
                self.account_id,
                instance_id,
                direction,
            )
            self._enqueue_publish(
                f"strategy.trade_rejected.{instance_id}",
                {
                    "instance_id": instance_id,
                    "ticket_id": ticket_hint,
                    "instrument": instrument,
                    "reason": "invalid_direction",
                    "detail": f"direction must be 'long' or 'short', got {direction!r}",
                },
            )
            return
        side = OrderSide.BUY if direction == "long" else OrderSide.SELL
        lots = float(payload.get("lots", 0.0))
        stop_price = payload.get("stop_price")
        target_price = payload.get("target_price")

        invalid = self._invalid_order_detail(direction, lots, stop_price, target_price)
        if invalid is not None:
            _log.warning(
                "broker-bridge[%s] REJECTED signal from %s: %s",
                self.account_id,
                instance_id,
                invalid,
            )
            self._enqueue_publish(
                f"strategy.trade_rejected.{instance_id}",
                {
                    "instance_id": instance_id,
                    "ticket_id": ticket_hint,
                    "instrument": instrument,
                    "reason": "invalid_order",
                    "detail": invalid,
                },
            )
            return

        # Phase 10 (#15) — gatekeeper LAST chokepoint: refuse an unaffordable order
        # (fail closed) with a clean alert, even if upstream sizing is wrong, instead
        # of a raw broker margin reject (retcode 10019).
        if await self._margin_blocks(instance_id, instrument, side, lots, ticket_hint):
            return

        try:
            result = await asyncio.to_thread(
                self.broker.order_send,
                instrument=instrument,
                side=side,
                lots=lots,
                magic=magic,
                stop_price=stop_price,
                target_price=target_price,
                comment=instance_id,
            )
        except BrokerError as e:
            _log.warning(
                "broker-bridge[%s] order_send failed for %s: %s", self.account_id, instance_id, e
            )
            self._enqueue_publish(
                f"strategy.trade_rejected.{instance_id}",
                {
                    "instance_id": instance_id,
                    "ticket_id": ticket_hint,
                    "instrument": instrument,
                    "reason": "broker_error",
                    "detail": str(e),
                },
            )
            return

        if not result.ok or result.ticket is None:
            # A broker REJECTION (ok=False) is a first-class event, not a silent
            # drop — log it with the reason so order outcomes are diagnosable.
            _log.warning(
                "broker-bridge[%s] order REJECTED for %s (%s %s @mkt sl=%s tp=%s): %s",
                self.account_id,
                instance_id,
                direction,
                instrument,
                stop_price,
                target_price,
                result.reason,
            )
            self._enqueue_publish(
                f"strategy.trade_rejected.{instance_id}",
                {
                    "instance_id": instance_id,
                    "ticket_id": ticket_hint,
                    "instrument": instrument,
                    "reason": "broker_rejected",
                    "detail": result.reason,
                },
            )
            return
        _log.info(
            "broker-bridge[%s] FILLED %s %s %s @ %s (ticket=%s)",
            self.account_id,
            instance_id,
            direction,
            instrument,
            result.fill_price,
            result.ticket,
        )

        fill_time = result.fill_time or datetime.now(tz=UTC)
        trade_id = f"live_{instance_id}_{result.ticket}"
        filled_lots = result.filled_lots if result.filled_lots is not None else lots
        # Risk-at-entry from the ACTUAL fill + stop (strategies place MARKET orders
        # with no USD risk figure) — locked here, the denominator for R on close.
        risk_at_entry_usd = self._risk_at_entry_usd(
            direction=direction,
            entry=result.fill_price or 0.0,
            stop=stop_price,
            lots=filled_lots,
            instrument=instrument,
        )
        # Compute target/RR with the SAME unit as risk (audit H2). Previously the
        # bridge forwarded the strategy's hints, so demo/live rows mixed units and
        # the R-multiple / open-risk analytics were meaningless.
        computed_target_usd = self._pnl_usd(
            direction=direction,
            entry=result.fill_price or 0.0,
            exit_price=float(target_price) if target_price is not None else None,
            lots=filled_lots,
            instrument=instrument,
        )
        target_at_entry_usd = computed_target_usd or float(
            payload.get("target_at_entry_usd", 0.0) or 0.0
        )
        rr_at_entry = target_at_entry_usd / risk_at_entry_usd if risk_at_entry_usd > 0 else 0.0
        self._open[result.ticket] = _OpenMirror(
            instance_id=instance_id,
            ticket=result.ticket,
            trade_id=trade_id,
            instrument=instrument,
            direction=direction,
            lots=filled_lots,
            entry_price=result.fill_price or 0.0,
            stop_price=stop_price if stop_price is not None else 0.0,
            target_price=target_price if target_price is not None else 0.0,
            risk_at_entry_usd=risk_at_entry_usd,
        )
        # Publish trade_opened — SAME payload shape as paper so the orchestrator
        # routes it to strategy.on_position_update unchanged. We use the BROKER
        # ticket as ticket_id so close/modify by ticket map straight through.
        # Phase 9.E step 4: also carry account_id/account_type/magic so the BRAIN's
        # JournalWriter can persist the demo/live Trade row (the bridge subprocess
        # itself never writes journals.db — no cross-process SQLite contention).
        self._enqueue_publish(
            f"strategy.trade_opened.{instance_id}",
            {
                "instance_id": instance_id,
                "account_id": self.account_id,
                "account_type": self.arming.account_type_for(instance_id) or "demo",
                "magic": magic,
                "ticket_id": result.ticket,
                "trade_id": trade_id,
                "instrument": instrument,
                "direction": direction,
                "lots": filled_lots,
                "fill_price": result.fill_price,
                "fill_time": fill_time.isoformat(),
                "stop_price": stop_price if stop_price is not None else 0.0,
                "target_price": target_price if target_price is not None else 0.0,
                "target_at_entry_usd": target_at_entry_usd,
                "rr_at_entry": rr_at_entry,
                "risk_at_entry_usd": risk_at_entry_usd,
                "commission_usd": float(
                    result.commission or 0.0
                ),  # real entry commission (decision #6)
                "slippage_pips": 0.0,
            },
        )

    async def _margin_blocks(
        self, instance_id: str, instrument: str, side: OrderSide, lots: float, ticket_hint: int
    ) -> bool:
        """True if the order is rejected for insufficient margin (reject + alert already
        published). On a query error, returns False — the broker's own order_send still
        fails closed on margin, so we don't block on a transient lookup failure."""
        try:
            margin = await asyncio.to_thread(
                self.broker.margin_required, instrument=instrument, side=side, lots=lots
            )
            acct = await asyncio.to_thread(self.broker.account_info)
        except BrokerError as e:
            _log.warning(
                "broker-bridge[%s] margin precheck failed for %s: %s",
                self.account_id,
                instance_id,
                e,
            )
            return False
        if margin is None or margin <= acct.free_margin:
            return False
        detail = f"margin ${margin:.0f} > free ${acct.free_margin:.0f} for {lots} {instrument}"
        _log.warning(
            "broker-bridge[%s] BLOCKED %s: insufficient margin (%s)",
            self.account_id,
            instance_id,
            detail,
        )
        # Trade-relevant block → ALERT (see feedback_alerts_not_logs), not just a log.
        self._enqueue_publish(
            "notify.send",
            {
                "severity": "warning",
                "title": f"Trade blocked — insufficient margin ({instrument})",
                "body": f"{instance_id} on {self.account_id}: {detail}",
                "source": "broker-bridge",
            },
        )
        self._enqueue_publish(
            f"strategy.trade_rejected.{instance_id}",
            {
                "instance_id": instance_id,
                "ticket_id": ticket_hint,
                "instrument": instrument,
                "reason": "insufficient_margin",
                "detail": detail,
            },
        )
        return True

    # ---------- Close / modify / cancel ----------

    async def _handle_close_request(self, payload: dict) -> dict:
        """Close (full or partial) an open broker position. Publishes
        strategy.trade_closed (full) or strategy.trade_partial_closed (partial).

        Answers the caller with what the broker actually did: a rejection is a
        `not_found`/`internal` reply, never a silent drop.
        """
        ticket = require_int(payload.get("ticket"), "ticket")
        reason = str(payload.get("reason", "manual_close"))
        fraction = require_float(payload.get("fraction", 1.0), "fraction")
        if not (0.0 < fraction <= 1.0):
            raise CommandRejected(ERR_BAD_REQUEST, f"fraction must be in (0, 1], got {fraction}")
        mirror = self._open.get(ticket)
        if mirror is None:
            raise CommandRejected(
                ERR_NOT_FOUND,
                f"ticket {ticket} is not open on account {self.account_id}",
                detail={"open_tickets": sorted(self._open)},
            )
        close_lots = mirror.lots * fraction
        try:
            result = await asyncio.to_thread(
                self.broker.close_position,
                ticket=ticket,
                lots=None if fraction >= 1.0 else close_lots,
            )
        except BrokerError as e:
            _log.warning(
                "broker-bridge[%s] close failed for ticket %d: %s", self.account_id, ticket, e
            )
            raise CommandRejected(ERR_INTERNAL, f"broker close failed: {e}") from e
        if not result.ok:
            _log.warning(
                "broker-bridge[%s] close rejected for ticket %d: %s",
                self.account_id,
                ticket,
                result.reason,
            )
            raise CommandRejected(ERR_BAD_REQUEST, f"broker rejected the close: {result.reason}")

        exit_time = (result.fill_time or datetime.now(tz=UTC)).isoformat()
        exit_price = result.fill_price or 0.0
        closed = result.filled_lots if result.filled_lots is not None else close_lots
        is_full = fraction >= 1.0 or closed >= mirror.lots - 1e-12

        realized = float(result.realized_pnl or 0.0)
        closed_lots: float
        if is_full:
            self._open.pop(ticket, None)
            closed_lots = mirror.lots
            self._enqueue_publish(
                f"strategy.trade_closed.{mirror.instance_id}",
                {
                    "instance_id": mirror.instance_id,
                    "ticket_id": ticket,
                    "trade_id": mirror.trade_id,
                    "instrument": mirror.instrument,
                    "exit_price": exit_price,
                    "exit_time": exit_time,
                    "exit_reason": reason,
                    # R is relative to the FIXED risk-at-entry, never the live stop
                    # (a BE-move zeroes |entry-stop|) — the MUSTDO #13 R-fix.
                    "r_multiple": _r_multiple(realized, mirror.risk_at_entry_usd),
                    "pnl_usd": realized,  # real PnL from the broker deal (decision #6)
                    "account_type": self.arming.account_type_for(mirror.instance_id) or "demo",
                    "commission_usd": float(result.commission or 0.0),
                },
            )
        else:
            mirror.lots -= closed
            self._enqueue_publish(
                f"strategy.trade_partial_closed.{mirror.instance_id}",
                {
                    "instance_id": mirror.instance_id,
                    "ticket_id": ticket,
                    "trade_id": mirror.trade_id,
                    "instrument": mirror.instrument,
                    "fraction_closed": fraction,
                    "closed_lots": closed,
                    "remaining_lots": mirror.lots,
                    "exit_price": exit_price,
                    "exit_time": exit_time,
                    "reason": reason,
                    "partial_pnl_usd": realized,
                    "partial_r_multiple": _r_multiple(realized, mirror.risk_at_entry_usd),
                    "commission_usd": float(result.commission or 0.0),
                },
            )
            # Reduce risk-at-entry proportionally so the remainder's R (on final
            # close) is measured against the remaining size — mirrors the paper
            # trader. partial_r above intentionally used the FULL entry risk.
            denom = mirror.lots + closed
            if denom > 0:
                mirror.risk_at_entry_usd *= mirror.lots / denom
            closed_lots = closed
        return {
            "ticket": ticket,
            "instance_id": mirror.instance_id,
            "instrument": mirror.instrument,
            "closed": True,
            "full": is_full,
            "closed_lots": closed_lots,
            "exit_price": exit_price,
            "reason": reason,
        }

    async def _handle_modify_request(self, payload: dict) -> dict:
        """Change SL/TP of an open broker position and/or register a partial-TP.
        Publishes strategy.trade_modified.

        `breakeven: true` asks the engine (not the caller) to put the stop at the
        entry price, so an operator "move to BE" never has to invent a price.
        """
        ticket = require_int(payload.get("ticket"), "ticket")
        reason = str(payload.get("reason", "manual_modify"))
        new_sl = payload.get("stop_price")
        new_tp = payload.get("target_price")
        ptp = payload.get("partial_tp_price")
        ptp_frac = payload.get("partial_tp_fraction")
        ptp_be = payload.get("move_sl_to_be_after_partial")
        breakeven = bool(payload.get("breakeven"))
        if new_sl is None and new_tp is None and ptp is None and not breakeven:
            raise CommandRejected(
                ERR_BAD_REQUEST,
                "modify needs stop_price, target_price, partial_tp_price or breakeven",
            )
        mirror = self._open.get(ticket)
        if mirror is None:
            raise CommandRejected(
                ERR_NOT_FOUND,
                f"ticket {ticket} is not open on account {self.account_id}",
                detail={"open_tickets": sorted(self._open)},
            )
        if breakeven and new_sl is None:
            new_sl = mirror.entry_price
            reason = reason if reason != "manual_modify" else "breakeven"
            # Never widen the stop: an operator BE-move only ever reduces risk.
            if (mirror.direction == "long" and new_sl < mirror.stop_price) or (
                mirror.direction == "short" and new_sl > mirror.stop_price
            ):
                raise CommandRejected(
                    ERR_BAD_REQUEST,
                    f"breakeven at {new_sl} would widen the stop {mirror.stop_price} "
                    f"on a {mirror.direction} position",
                    detail={
                        "entry_price": mirror.entry_price,
                        "stop_price": mirror.stop_price,
                    },
                )
        # Phase 9 (MUSTDO #13 Impl 1) — register the partial-TP on the mirror;
        # _handle_candle fills it at MARKET when a bar touches it. No broker call
        # for the registration itself (hedging → no server-side closing-limit).
        if ptp is not None:
            mirror.partial_tp_price = float(ptp)
            if ptp_frac is not None:
                mirror.partial_tp_fraction = float(ptp_frac)
            if ptp_be is not None:
                mirror.move_sl_to_be_after_partial = bool(ptp_be)
        if new_sl is None and new_tp is None:
            # partial-only registration — nothing to send to the broker
            return {
                "ticket": ticket,
                "instance_id": mirror.instance_id,
                "queued": True,
                "partial_tp_price": mirror.partial_tp_price,
                "reason": reason,
            }
        try:
            result = await asyncio.to_thread(
                self.broker.modify_position,
                ticket=ticket,
                stop_price=new_sl,
                target_price=new_tp,
            )
        except BrokerError as e:
            _log.warning(
                "broker-bridge[%s] modify failed for ticket %d: %s", self.account_id, ticket, e
            )
            raise CommandRejected(ERR_INTERNAL, f"broker modify failed: {e}") from e
        if not result.ok:
            _log.warning(
                "broker-bridge[%s] modify rejected for ticket %d: %s",
                self.account_id,
                ticket,
                result.reason,
            )
            raise CommandRejected(ERR_BAD_REQUEST, f"broker rejected the modify: {result.reason}")
        if new_sl is not None:
            mirror.stop_price = float(new_sl)
        if new_tp is not None:
            mirror.target_price = float(new_tp)
        self._enqueue_publish(
            f"strategy.trade_modified.{mirror.instance_id}",
            {
                "instance_id": mirror.instance_id,
                "ticket_id": ticket,
                "trade_id": mirror.trade_id,
                "instrument": mirror.instrument,
                "new_stop_price": float(new_sl) if new_sl is not None else None,
                "new_target_price": float(new_tp) if new_tp is not None else None,
                "modified_at": datetime.now(tz=UTC).isoformat(),
                "reason": reason,
            },
        )
        return {
            "ticket": ticket,
            "instance_id": mirror.instance_id,
            "queued": True,
            "stop_price": float(new_sl) if new_sl is not None else None,
            "target_price": float(new_tp) if new_tp is not None else None,
            "reason": reason,
        }

    async def _handle_candle(self, payload: dict) -> None:
        """Trigger registered partial-TPs (MUSTDO #13 Impl 1). On the bar that
        touches a mirror's partial_tp_price, MARKET-close the fraction then move
        SL→BE. This IC build is a HEDGING account → no server-side closing-limit,
        so the bridge owns the trigger at candle granularity. The fill is at
        market (not the exact price) — the honest real-vs-research delta the
        platform exists to measure."""
        symbol = payload.get("symbol") or payload.get("instrument")
        if symbol is None:
            return
        try:
            high = float(payload["high"])
            low = float(payload["low"])
        except (KeyError, TypeError, ValueError):
            return
        for ticket, mirror in list(self._open.items()):
            if (
                mirror.instrument != symbol
                or mirror.partial_taken
                or mirror.partial_tp_price is None
                or mirror.partial_tp_fraction <= 0
            ):
                continue
            ptp = mirror.partial_tp_price
            touched = (mirror.direction == "long" and high >= ptp) or (
                mirror.direction == "short" and low <= ptp
            )
            if not touched:
                continue
            # Set the flag BEFORE the await so a second candle arriving while the
            # close round-trips can't double-trigger. If the close is rejected,
            # we keep it set (the reject is logged) rather than hammer the broker.
            mirror.partial_taken = True
            # Internal trigger: a rejection here is already logged below by the
            # handler; the candle loop must keep running for other tickets.
            try:
                await self._handle_close_request(
                    {
                        "ticket": ticket,
                        "reason": "partial_tp1",
                        "fraction": mirror.partial_tp_fraction,
                    },
                )
                if mirror.move_sl_to_be_after_partial and ticket in self._open:
                    await self._handle_modify_request(
                        {
                            "ticket": ticket,
                            "stop_price": mirror.entry_price,
                            "reason": "be_after_partial",
                        },
                    )
            except CommandRejected as rejected:
                _log.warning(
                    "broker-bridge[%s] partial-TP on ticket %d rejected: %s",
                    self.account_id,
                    ticket,
                    rejected,
                )

    async def _handle_cancel_order_request(self, payload: dict) -> None:
        """Cancel a resting (pending) order at the broker. Publishes
        strategy.trade_rejected(reason=cancelled_by_strategy) on success.
        """
        instance_id = payload.get("instance_id")
        ticket = int(payload.get("ticket", 0))
        if not instance_id:
            return
        try:
            result = await asyncio.to_thread(self.broker.cancel_order, ticket=ticket)
        except BrokerError as e:
            _log.warning(
                "broker-bridge[%s] cancel failed for ticket %d: %s", self.account_id, ticket, e
            )
            return
        self._open.pop(ticket, None)
        self._enqueue_publish(
            f"strategy.trade_rejected.{instance_id}",
            {
                "instance_id": instance_id,
                "ticket_id": ticket,
                "instrument": "",
                "reason": "cancelled_by_strategy" if result.ok else "cancel_failed",
                "detail": result.reason,
            },
        )

    def _handle_crisis_kill_all(self) -> None:
        """Disarm everything immediately — no further orders until re-armed.

        (Actual position close on crisis is the crisis-module's job via the
        broker's own stops; here we slam the arming gate shut.)
        """
        self.arming.disarm_all()
        for mirror in self._open.values():
            self.arming.disarm(mirror.instance_id)

    def _handle_crisis_cleared(self) -> None:
        """Re-arm the instances this bridge knows about after `crisis.clear`.

        Without this the disarm from `crisis.kill_all` outlived the crisis: the
        operator cleared the lock, the UI said "resumed", and every order was
        rejected with `arming_disarmed` until the instance was respawned.
        """
        rearmed = self.arming.rearm_all()
        if not rearmed:
            return
        _log.info(
            "broker-bridge[%s] crisis cleared — re-armed %d instance(s)",
            self.account_id,
            len(rearmed),
        )
        self._enqueue_publish(
            f"broker.rearmed.{self.account_id}",
            {"account_id": self.account_id, "rearmed": rearmed},
        )
        self._enqueue_publish(
            "logs.audit",
            {
                "action_category": "permission",
                "action_type": "BROKER_REARMED",
                "severity": "warn",
                "actor": self.name,
                "target": self.account_id,
                "context_json": {"instances": rearmed},
            },
        )

    @staticmethod
    def _invalid_order_detail(
        direction: str, lots: float, stop_price: object, target_price: object
    ) -> str | None:
        """Return why a signal must not reach the broker, or None.

        The executor is the last gate: the strategy-side handle is trusted, but a
        malformed bus payload must not become a real order (audit C3).
        """
        import math

        if not math.isfinite(lots) or lots <= 0:
            return f"lots must be a finite number > 0, got {lots!r}"
        try:
            stop = float(stop_price)  # type: ignore[arg-type]
            target = float(target_price)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return f"stop_price/target_price must be numbers, got {stop_price!r}/{target_price!r}"
        if not (math.isfinite(stop) and math.isfinite(target)) or stop <= 0 or target <= 0:
            return f"stop_price/target_price must be positive, got {stop}/{target}"
        if direction == "long" and not (stop < target):
            return f"long needs stop < target (stop={stop}, target={target})"
        if direction == "short" and not (stop > target):
            return f"short needs stop > target (stop={stop}, target={target})"
        return None

    # ---------- Internals ----------

    def _risk_at_entry_usd(
        self, *, direction: str, entry: float, stop: float | None, lots: float, instrument: str
    ) -> float:
        """Locked risk-at-entry in USD from the actual fill + stop. With a cost_model →
        real USD via contract value (mirrors paper-trader); without → price-points×lots."""
        if not stop or entry <= 0.0:
            return 0.0
        return self._pnl_usd(
            direction=direction,
            entry=entry,
            exit_price=float(stop),
            lots=lots,
            instrument=instrument,
        )

    def _pnl_usd(
        self,
        *,
        direction: str,
        entry: float,
        exit_price: float | None,
        lots: float,
        instrument: str,
    ) -> float:
        """Absolute USD P&L between two prices, via the cost model when available.

        Without a cost model the unit is price-points × lots — the same convention
        the risk figure used before, so risk and target stay comparable.
        """
        if exit_price is None or entry <= 0.0:
            return 0.0
        if self.cost_model is not None:
            try:
                return abs(
                    self.cost_model.get(instrument).pnl_in_usd(
                        direction=direction,
                        entry=entry,
                        exit_price=exit_price,
                        lots=lots,
                    )
                )
            except Exception:  # noqa: BLE001 — fall back to the point convention
                pass
        return abs(entry - exit_price) * lots

    def _enqueue_publish(self, topic: str, payload: dict) -> None:
        try:
            self._publish_queue.put_nowait((topic, payload))
        except asyncio.QueueFull:
            _log.warning(
                "broker-bridge[%s] publish queue full, dropping %s", self.account_id, topic
            )

    async def _publisher_loop(self) -> None:
        try:
            while True:
                topic, payload = await self._publish_queue.get()
                try:
                    await self.publish(topic, payload)
                except Exception as e:  # noqa: BLE001
                    _log.warning("publish %s failed: %s", topic, e)
        except asyncio.CancelledError:
            raise
