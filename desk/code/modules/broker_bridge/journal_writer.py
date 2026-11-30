"""JournalWriter — brain-side persistence for demo/live trades (Phase 9.E step 4).

Decision #1 (refined): no SUBPROCESS may write journals.db (cross-process SQLite
contention). The demo/live broker-bridge runs in a per-account subprocess and writes
NOTHING — it only publishes trade events. This winglet runs IN THE BRAIN, subscribes
those events, and persists the demo/live Trade + Leg rows.

Paper trades are NOT handled here: PaperTraderWinglet keeps its own in-process journal
writes (it runs in the brain too, and its Trade-insert + pending_orders-delete must stay
in one transaction — the R1 atomic guarantee). So the writer filters to account_type in
{demo, live} and ignores paper events (idempotent + double-write-safe regardless).

Idempotent: trade_opened may be republished on recovery, so an existing trade_id is a
no-op. Real fill price / commission / PnL come from the broker deal (decision #6) and
are carried in the event payload by the bridge (Mt5BrokerClient populates them at step 9;
MockBrokerClient leaves costs 0).
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime

from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from bus.message import MessageEnvelope
from db.models import Leg, Trade
from winglets.base import BaseWinglet

_log = logging.getLogger(__name__)

_LIVE_TYPES = frozenset({"demo", "live"})


class JournalWriter(BaseWinglet):
    """Persists demo/live Trade+Leg rows from bridge trade events. Brain-side."""

    name = "journal-writer"

    def __init__(self, *, journals_engine: Engine, bus_url: str = "ws://127.0.0.1:7777") -> None:
        super().__init__(bus_url=bus_url)
        self.journals_engine = journals_engine

    async def on_start(self) -> None:
        await self.subscribe("strategy.trade_opened.**")
        await self.subscribe("strategy.trade_closed.**")

    async def on_stop(self) -> None:
        pass

    async def on_message(self, envelope: MessageEnvelope) -> None:
        topic = envelope.topic
        if topic.startswith("strategy.trade_opened."):
            self._handle_trade_opened(envelope.payload)
        elif topic.startswith("strategy.trade_closed."):
            self._handle_trade_closed(envelope.payload)

    # ---------- Handlers ----------

    def _handle_trade_opened(self, payload: dict) -> None:
        # Only demo/live — paper is journaled by PaperTraderWinglet (R1 atomic).
        if payload.get("account_type") not in _LIVE_TYPES:
            return
        trade_id = payload.get("trade_id")
        instance_id = payload.get("instance_id")
        if not (trade_id and instance_id):
            return
        try:
            with Session(self.journals_engine) as session:
                if session.get(Trade, trade_id) is not None:
                    return  # idempotent: recovery republish / duplicate event
                entry_time = _parse_dt(payload.get("fill_time"))
                lots = float(payload.get("lots", 0.0) or 0.0)
                commission = float(payload.get("commission_usd", 0.0) or 0.0)
                session.add(
                    Trade(
                        trade_id=trade_id,
                        ticket_id=int(payload["ticket_id"]),
                        instance_id=instance_id,
                        account_id=str(payload.get("account_id", "")),
                        account_type=str(payload["account_type"]),
                        magic=int(payload.get("magic", 0) or 0),
                        instrument=str(payload.get("instrument", "")),
                        direction=str(payload.get("direction", "")),
                        entry_time=entry_time,
                        entry_price=float(payload.get("fill_price", 0.0) or 0.0),
                        entry_size_lots=lots,
                        stop_price=float(payload.get("stop_price", 0.0) or 0.0),
                        target_price=float(payload.get("target_price", 0.0) or 0.0),
                        risk_at_entry_usd=float(payload.get("risk_at_entry_usd", 0.0) or 0.0),
                        target_at_entry_usd=float(payload.get("target_at_entry_usd", 0.0) or 0.0),
                        rr_at_entry=float(payload.get("rr_at_entry", 0.0) or 0.0),
                        costs_usd=commission,
                        status="open",
                    )
                )
                session.flush()  # FK ordering for Leg
                session.add(
                    Leg(
                        leg_id=f"{trade_id}_l1",
                        trade_id=trade_id,
                        leg_number=1,
                        leg_type="initial",
                        fill_time=entry_time,
                        size_lots=lots,
                        price=float(payload.get("fill_price", 0.0) or 0.0),
                        slippage_pips=float(payload.get("slippage_pips", 0.0) or 0.0),
                        commission_usd=commission,
                    )
                )
                session.commit()
        except Exception as e:  # noqa: BLE001 — observability; never crash the bus
            _log.warning("JournalWriter trade_opened persist failed for %s: %s", trade_id, e)

    def _handle_trade_closed(self, payload: dict) -> None:
        if payload.get("account_type") not in _LIVE_TYPES:
            return
        trade_id = payload.get("trade_id")
        if not trade_id:
            return
        try:
            with Session(self.journals_engine) as session:
                trade = session.get(Trade, trade_id)
                if trade is None or trade.status == "closed":
                    return  # unknown or already closed → idempotent no-op
                trade.exit_time = _parse_dt(payload.get("exit_time"))
                trade.exit_price = float(payload.get("exit_price", 0.0) or 0.0)
                trade.exit_reason = str(payload.get("exit_reason", ""))
                trade.r_multiple = float(payload.get("r_multiple", 0.0) or 0.0)
                trade.pnl_usd = float(payload.get("pnl_usd", 0.0) or 0.0)
                exit_commission = float(payload.get("commission_usd", 0.0) or 0.0)
                trade.costs_usd = (trade.costs_usd or 0.0) + exit_commission
                trade.status = "closed"
                trade.last_updated = datetime.now(tz=UTC)
                session.add(
                    Leg(
                        leg_id=f"{trade_id}_close",
                        trade_id=trade_id,
                        leg_number=99,  # final leg; bridge isn't leg-numbering yet
                        leg_type="full_close",
                        fill_time=trade.exit_time,
                        size_lots=trade.entry_size_lots,
                        price=trade.exit_price,
                        slippage_pips=float(payload.get("slippage_pips", 0.0) or 0.0),
                        commission_usd=exit_commission,
                    )
                )
                session.commit()
        except Exception as e:  # noqa: BLE001
            _log.warning("JournalWriter trade_closed persist failed for %s: %s", trade_id, e)


def _parse_dt(value) -> datetime:  # noqa: ANN001
    if isinstance(value, str):
        dt = datetime.fromisoformat(value)
    elif isinstance(value, datetime):
        dt = value
    else:
        dt = datetime.now(tz=UTC)
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)
