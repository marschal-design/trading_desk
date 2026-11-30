"""AccountStateWriter — brain-side persistence of account.state snapshots (Phase 10.E).

The execution subprocess's `BrokerAccountStateWinglet` (demo/live) and the paper
`PaperAccountStateSource` both PUBLISH `account.state.<id>` but write NOTHING — the
single-writer doctrine (mirrors `JournalWriter`): subprocesses publish, the brain
persists, so there is no cross-process SQLite contention. This winglet IS that
brain-side consumer: it subscribes `account.state.**` and writes
`analytics.db.account_state_snapshots`, giving the soak/pilot an equity curve
(read via `modules.analytics.queries.equity_curve`).

MUST NOT co-run with `AccountStateProvider`/`AccountStateProviderWinglet` for the SAME
account — that provider persists snapshots itself (double-write). The deployed brains
(`acceptance_run`, `desk_run`) wire EITHER this writer (publish-only sources) OR a
provider, never both for one account.

Throttled: a publisher polls every ~5s; persisting every poll bloats the table
(~720 rows/h/account). We persist at most once per `min_persist_interval_s` (default
60s) PER ACCOUNT, but ALWAYS persist an event snapshot (trigger != "poll") so
trade-open/close/news/crisis moments are never dropped from the curve.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime

from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from bus.message import MessageEnvelope
from db.models import AccountStateSnapshot as AccountStateSnapshotRow
from winglets.base import BaseWinglet

from .models import AccountSnapshot, snapshot_from_payload
from .provider import _position_to_json

_log = logging.getLogger(__name__)

DEFAULT_MIN_PERSIST_INTERVAL_S = 60.0


class AccountStateWriter(BaseWinglet):
    """Persists account.state snapshots to analytics.db. Brain-side, single-writer."""

    name = "account-state-writer"

    def __init__(
        self,
        *,
        analytics_engine: Engine,
        bus_url: str = "ws://127.0.0.1:7777",
        min_persist_interval_s: float = DEFAULT_MIN_PERSIST_INTERVAL_S,
    ) -> None:
        super().__init__(bus_url=bus_url)
        self.analytics_engine = analytics_engine
        self.min_persist_interval_s = min_persist_interval_s
        # Last persisted snapshot ts per account — drives the poll throttle.
        self._last_persisted: dict[str, datetime] = {}

    async def on_start(self) -> None:
        await self.subscribe("account.state.**")

    async def on_stop(self) -> None:
        pass

    async def on_message(self, envelope: MessageEnvelope) -> None:
        topic = envelope.topic
        # Only consume PUBLISHED snapshots (account.state.<id>); skip the
        # refresh-REQUEST sub-topic (account.state.refresh.<id>) whose payload
        # is not a snapshot.
        if ".refresh." in topic or topic.endswith(".refresh"):
            return
        if not topic.startswith("account.state."):
            return
        try:
            snap = snapshot_from_payload(envelope.payload)
        except (KeyError, ValueError) as e:
            _log.warning("AccountStateWriter malformed %s payload: %s", topic, e)
            return
        if self._should_persist(snap):
            # Off the event loop: a SQLite write can block up to busy_timeout and
            # would stall every other subscription on this winglet (audit M12).
            await asyncio.to_thread(self._persist, snap)

    # ---------- internals ----------

    def _should_persist(self, snap: AccountSnapshot) -> bool:
        if snap.trigger != "poll":
            return True  # always keep event snapshots (trade/news/crisis)
        last = self._last_persisted.get(snap.account_id)
        if last is None:
            return True
        return (_aware(snap.ts_utc) - last).total_seconds() >= self.min_persist_interval_s

    def _persist(self, snap: AccountSnapshot) -> None:
        row = AccountStateSnapshotRow(
            account_id=snap.account_id,
            ts_utc=snap.ts_utc,
            balance=snap.balance,
            equity=snap.equity,
            margin=snap.margin,
            free_margin=snap.free_margin,
            margin_level_pct=snap.margin_level_pct,
            floating_pnl_usd=snap.floating_pnl_usd,
            open_positions_count=snap.open_positions_count,
            open_positions_json=[_position_to_json(p) for p in snap.open_positions],
            day_start_balance=snap.day_start_balance,
            day_start_equity=snap.day_start_equity,
            peak_equity_today=snap.peak_equity_today,
            peak_equity_all_time=snap.peak_equity_all_time,
            dd_today_pct=snap.dd_today_pct,
            dd_total_pct=snap.dd_total_pct,
            trigger=snap.trigger,
        )
        try:
            with Session(self.analytics_engine) as session:
                session.add(row)
                session.commit()
        except Exception as e:  # noqa: BLE001 — observability; never crash the bus
            _log.warning("AccountStateWriter persist failed for %s: %s", snap.account_id, e)
            return
        self._last_persisted[snap.account_id] = _aware(snap.ts_utc)


def _aware(ts: datetime) -> datetime:
    return ts if ts.tzinfo is not None else ts.replace(tzinfo=UTC)
