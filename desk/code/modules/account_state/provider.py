"""AccountStateProvider — synchronous core + async polling wrapper.

.. deprecated::
    Not wired in the deployed brains. Demo/live account state is published by
    `modules.broker_bridge.account_state_publisher.BrokerAccountStateWinglet`
    (subprocess) and persisted by `modules.account_state.persister.AccountStateWriter`
    (brain), which keeps the single-writer rule for `analytics.db`. This provider is
    kept for legacy/MT5-direct flows and for the DB-backed reference-state tests; do
    not wire it alongside `AccountStateWriter` for the same account (double-write).

Polls an AccountHandle (read methods only) every poll_interval_s and
on demand via snapshot_now(). Persists to analytics.db.
account_state_snapshots + writes daily_account_summary on UTC rollover.

Locked-at-entry invariant: position risk_at_entry_usd is READ from
journals.db.trades (when the trade was opened); the provider does NOT
recompute it from current SL distance. Orphan broker positions (no
matching trade row) fall back to best-effort SL-distance estimate +
WARNING log.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Callable
from dataclasses import asdict
from datetime import UTC
from datetime import date as date_cls
from typing import TYPE_CHECKING

from sqlalchemy import desc, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from db.models import (
    AccountStateSnapshot as AccountStateSnapshotRow,
)
from db.models import (
    DailyAccountSummary,
    Trade,
)

from .computed import (
    ReferenceState,
    apply_snapshot_to_reference,
    compute_dd_pct,
    compute_pct_to_sl,
    compute_pct_to_tp,
    compute_position_r,
)
from .models import AccountSnapshot, PositionSnapshot

if TYPE_CHECKING:
    from modules.strategy_harness.account_handle import (
        AccountHandle,
        PositionInfo,
    )

_log = logging.getLogger(__name__)

DEFAULT_POLL_INTERVAL_S = 10.0


class AccountStateProvider:
    """Polls one account. Run one provider per (broker, account).

    `on_snapshot` is an optional callback invoked after each snapshot is
    taken + persisted. Used by the winglet wrapper to forward snapshots
    onto the bus. Called synchronously from snapshot_now() — fast hooks
    only (e.g. enqueue → publish, no DB work).
    """

    def __init__(
        self,
        *,
        account_handle: AccountHandle,
        journals_engine: Engine,
        analytics_engine: Engine,
        poll_interval_s: float = DEFAULT_POLL_INTERVAL_S,
        on_snapshot: Callable[[AccountSnapshot], None] | None = None,
    ) -> None:
        # journals_engine: where locked-at-entry Trade rows live (read only).
        # analytics_engine: where snapshots + daily summaries live (read+write).
        # The two used to share one engine; Phase 6d.1 split per doctrine
        # (closes MUSTDO #3) so tests run against the prod-config 6-engine layout.
        self.account = account_handle
        self.journals_engine = journals_engine
        self.analytics_engine = analytics_engine
        self.poll_interval_s = poll_interval_s
        self.on_snapshot = on_snapshot
        self._ref: ReferenceState | None = None
        self._poll_task: asyncio.Task | None = None  # type: ignore[type-arg]
        self._stop_event = asyncio.Event()
        self._latest: AccountSnapshot | None = None

    # ---------- Reference state init / boot recovery ----------

    def initialize_reference(self) -> ReferenceState:
        """Initialize from latest DB snapshot for this account, or seed
        fresh from current handle state if none exists. Idempotent —
        replaces self._ref. Returns the new ReferenceState.
        """
        with Session(self.analytics_engine) as session:
            row = session.execute(
                select(AccountStateSnapshotRow)
                .where(AccountStateSnapshotRow.account_id == self.account.account_id)
                .order_by(desc(AccountStateSnapshotRow.ts_utc))
                .limit(1)
            ).scalar_one_or_none()

        info = self.account.get_account_state()
        now = info.snapshot_time
        if now.tzinfo is None:
            now = now.replace(tzinfo=UTC)
        today = now.astimezone(UTC).date()

        if row is None:
            ref = ReferenceState(
                account_id=self.account.account_id,
                current_utc_date=today,
                day_start_balance=info.balance,
                day_start_equity=info.equity,
                peak_equity_today=info.equity,
                peak_equity_all_time=info.equity,
                initial_balance=info.balance,  # static total-DD anchor (#10)
            )
        else:
            ref = ReferenceState(
                account_id=self.account.account_id,
                current_utc_date=row.ts_utc.astimezone(UTC).date(),
                day_start_balance=row.day_start_balance,
                day_start_equity=row.day_start_equity,
                peak_equity_today=row.peak_equity_today,
                peak_equity_all_time=row.peak_equity_all_time,
                # initial_balance left 0 here (this published value is only the OBSERVED
                # fallback). 10.E made the gate's total-DD anchor CONFIG-FIRST: it reads the
                # account's nominal funded balance from manifest/platform.db, so the floor
                # survives a restart without needing this snapshot's value.
            )
        self._ref = ref
        return ref

    # ---------- Snapshots ----------

    def snapshot_now(self, *, trigger: str = "manual") -> AccountSnapshot:
        """Take a snapshot immediately. Persists to DB + updates reference
        state. Returns the in-memory snapshot.
        """
        if self._ref is None:
            self.initialize_reference()
        assert self._ref is not None

        info = self.account.get_account_state()
        positions = self.account.get_open_positions()

        # Advance reference (peaks + daily rollover detection)
        new_ref, rolled = apply_snapshot_to_reference(
            self._ref, info.balance, info.equity, info.snapshot_time
        )

        # If we rolled, write yesterday's daily summary BEFORE replacing ref
        if rolled:
            self._write_daily_summary(self._ref, info.balance, info.equity)

        self._ref = new_ref

        # Build positions with locked-at-entry risk lookup
        position_snaps = self._enrich_positions(positions)

        floating = info.equity - info.balance
        snap = AccountSnapshot(
            account_id=self.account.account_id,
            ts_utc=info.snapshot_time,
            balance=info.balance,
            equity=info.equity,
            margin=info.margin,
            free_margin=info.free_margin,
            margin_level_pct=info.margin_level_pct,
            floating_pnl_usd=floating,
            open_positions=position_snaps,
            day_start_balance=new_ref.day_start_balance,
            day_start_equity=new_ref.day_start_equity,
            peak_equity_today=new_ref.peak_equity_today,
            peak_equity_all_time=new_ref.peak_equity_all_time,
            initial_balance=new_ref.initial_balance,
            dd_today_pct=compute_dd_pct(new_ref.peak_equity_today, info.equity),
            dd_total_pct=compute_dd_pct(new_ref.peak_equity_all_time, info.equity),
            trigger=trigger,
        )
        self._persist_snapshot(snap)
        self._latest = snap
        if self.on_snapshot is not None:
            try:
                self.on_snapshot(snap)
            except Exception as e:  # noqa: BLE001
                _log.warning("on_snapshot callback raised for %s: %s", self.account.account_id, e)
        return snap

    def latest(self) -> AccountSnapshot | None:
        return self._latest

    # ---------- Event hooks ----------

    def on_trade_opened(self, trade_id: str | None = None) -> AccountSnapshot:
        """Called by paper-trader / broker-bridge after a fill. Triggers
        an event-snapshot guaranteed to capture the new position.
        """
        return self.snapshot_now(trigger="trade_open")

    def on_trade_closed(self, trade_id: str | None = None) -> AccountSnapshot:
        return self.snapshot_now(trigger="trade_close")

    def on_news_event(self, instrument: str | None = None) -> AccountSnapshot:
        return self.snapshot_now(trigger="news_event")

    def on_crisis(self, mode: str) -> AccountSnapshot:
        return self.snapshot_now(trigger="crisis")

    # ---------- Async polling loop ----------

    async def start(self) -> None:
        """Begin async polling. Initializes reference state first."""
        if self._ref is None:
            self.initialize_reference()
        if self._poll_task is not None:
            return
        self._stop_event.clear()
        self._poll_task = asyncio.create_task(
            self._poll_loop(), name=f"account-state-{self.account.account_id}"
        )

    async def stop(self) -> None:
        self._stop_event.set()
        if self._poll_task is not None:
            self._poll_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._poll_task
            self._poll_task = None

    async def _poll_loop(self) -> None:
        try:
            while not self._stop_event.is_set():
                try:
                    await asyncio.to_thread(self.snapshot_now, trigger="poll")
                except Exception as e:  # noqa: BLE001
                    _log.warning("snapshot_now failed for %s: %s", self.account.account_id, e)
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._stop_event.wait(), timeout=self.poll_interval_s)
        except asyncio.CancelledError:
            raise

    # ---------- Internals ----------

    def _enrich_positions(self, positions: list[PositionInfo]) -> list[PositionSnapshot]:
        """For each open position, lookup locked risk from journals.trades.
        Orphans (no matching trade_id) fall back to best-effort SL-distance.
        """
        if not positions:
            return []

        trade_ids = [p.trade_id for p in positions if p.trade_id]
        trades_by_id: dict[str, Trade] = {}
        if trade_ids:
            with Session(self.journals_engine) as session:
                rows = (
                    session.execute(select(Trade).where(Trade.trade_id.in_(trade_ids)))
                    .scalars()
                    .all()
                )
                trades_by_id = {r.trade_id: r for r in rows}

        out: list[PositionSnapshot] = []
        for p in positions:
            trade = trades_by_id.get(p.trade_id) if p.trade_id else None
            is_orphan = trade is None
            if trade is not None:
                risk = trade.risk_at_entry_usd
                target_usd = trade.target_at_entry_usd
                rr = trade.rr_at_entry
            else:
                _log.warning(
                    "Orphan position ticket=%d on %s (no matching trade row); "
                    "using best-effort SL-distance for risk",
                    p.ticket,
                    self.account.account_id,
                )
                # Best-effort: lots * (entry - SL) absolute value, no instrument
                # tick value here — accuracy is limited. paper-trader will
                # always provide trade_id so this only fires for orphans.
                risk = abs(p.entry_price - p.stop_price) * p.lots
                target_usd = abs(p.target_price - p.entry_price) * p.lots
                rr = target_usd / risk if risk > 0 else 0.0

            current_r = compute_position_r(
                direction=p.direction.value if hasattr(p.direction, "value") else p.direction,
                entry_price=p.entry_price,
                current_price=p.current_price,
                risk_at_entry_usd=risk,
                unrealized_pnl_usd=p.unrealized_pnl_usd,
            )
            dir_str = p.direction.value if hasattr(p.direction, "value") else p.direction
            pct_tp = compute_pct_to_tp(
                direction=dir_str,
                entry_price=p.entry_price,
                current_price=p.current_price,
                target_price=p.target_price,
            )
            pct_sl = compute_pct_to_sl(
                direction=dir_str,
                entry_price=p.entry_price,
                current_price=p.current_price,
                stop_price=p.stop_price,
            )
            out.append(
                PositionSnapshot(
                    ticket=p.ticket,
                    trade_id=p.trade_id,
                    instrument=p.instrument,
                    direction=dir_str,
                    lots=p.lots,
                    entry_price=p.entry_price,
                    current_price=p.current_price,
                    stop_price=p.stop_price,
                    target_price=p.target_price,
                    risk_at_entry_usd=risk,
                    target_at_entry_usd=target_usd,
                    rr_at_entry=rr,
                    unrealized_pnl_usd=p.unrealized_pnl_usd,
                    current_r=current_r,
                    pct_to_tp=pct_tp,
                    pct_to_sl=pct_sl,
                    opened_at=p.opened_at,
                    is_orphan=is_orphan,
                )
            )
        return out

    def _persist_snapshot(self, snap: AccountSnapshot) -> None:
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
        with Session(self.analytics_engine) as session:
            session.add(row)
            session.commit()

    def _write_daily_summary(
        self, ref: ReferenceState, closing_balance: float, closing_equity: float
    ) -> None:
        """Write DailyAccountSummary row for the day that just ended."""
        # Aggregate trades closed today to count + realized PnL
        day = ref.current_utc_date
        opening_balance = ref.day_start_balance
        # high/low watermarks: best-effort from snapshots taken today
        hwm, lwm = self._compute_day_water_marks(ref.account_id, day, opening_balance)
        max_dd = compute_dd_pct(max(opening_balance, hwm), lwm)

        trades_count, realized, volume = self._aggregate_day_trades(ref.account_id, day)

        row = DailyAccountSummary(
            account_id=ref.account_id,
            date=day,
            opening_balance=opening_balance,
            closing_balance=closing_balance,
            high_water_mark=max(opening_balance, hwm, closing_equity),
            low_water_mark=min(opening_balance, lwm, closing_equity),
            max_drawdown_today_pct=max_dd,
            trades_count=trades_count,
            realized_pnl_usd=realized,
            total_volume_lots=volume,
        )
        with Session(self.analytics_engine) as session:
            # Idempotent on (account_id, date) — if pre-existing row (rare,
            # e.g. boot after clock jump), update instead.
            existing = session.get(DailyAccountSummary, (ref.account_id, day))
            if existing is None:
                session.add(row)
            else:
                existing.closing_balance = row.closing_balance
                existing.high_water_mark = row.high_water_mark
                existing.low_water_mark = row.low_water_mark
                existing.max_drawdown_today_pct = row.max_drawdown_today_pct
                existing.trades_count = row.trades_count
                existing.realized_pnl_usd = row.realized_pnl_usd
                existing.total_volume_lots = row.total_volume_lots
            session.commit()

    def _compute_day_water_marks(
        self, account_id: str, day: date_cls, fallback: float
    ) -> tuple[float, float]:
        """Find min/max equity across today's snapshots. Returns (hwm, lwm)."""
        with Session(self.analytics_engine) as session:
            rows = (
                session.execute(
                    select(AccountStateSnapshotRow.equity).where(
                        AccountStateSnapshotRow.account_id == account_id,
                    )
                )
                .scalars()
                .all()
            )
        if not rows:
            return fallback, fallback
        return max(rows), min(rows)

    def _aggregate_day_trades(self, account_id: str, day: date_cls) -> tuple[int, float, float]:
        """Count trades closed on `day` + sum realized PnL + lots."""
        with Session(self.journals_engine) as session:
            rows = (
                session.execute(
                    select(Trade).where(
                        Trade.account_id == account_id,
                        Trade.status == "closed",
                    )
                )
                .scalars()
                .all()
            )
        count = 0
        pnl = 0.0
        volume = 0.0
        for t in rows:
            if t.exit_time is None:
                continue
            if t.exit_time.astimezone(UTC).date() != day:
                continue
            count += 1
            pnl += t.pnl_usd or 0.0
            volume += t.entry_size_lots
        return count, pnl, volume


def _position_to_json(p: PositionSnapshot) -> dict:
    """JSON-serializable form for analytics.account_state_snapshots column."""
    d = asdict(p)
    # asdict turns datetime into datetime; convert for JSON
    d["opened_at"] = p.opened_at.isoformat() if p.opened_at else None
    return d
