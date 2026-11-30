"""BrokerAccountStateWinglet — demo/live account.state source (Phase 9.H).

The demo/live counterpart of PaperTrader's account-state path (9.C). Runs in the
per-account EXECUTION SUBPROCESS, next to the BrokerBridgeWinglet, sharing the SAME
BrokerClient (one MT5 connection per process). On a poll it reads broker.account_info(),
advances the per-account reference (peaks + daily rollover) with the SAME pure helpers
the paper/MT5 provider uses, and PUBLISHES `account.state.<account_id>` on the bus.

Decision #1 (single-writer): this is PUBLISH-ONLY — it never touches analytics.db. The
SEC1 compliance gate (PropDemoManager) reads the bus publish from its cache, so demo
trades are no longer rejected with `account_state_missing`. The brain persists snapshots
to analytics.db for the equity curve via a separate consumer (mirrors JournalWriter:
subprocess publishes, brain persists — no cross-process SQLite contention).

Peak recovery across restarts (seeding the all-time peak from the last DB snapshot) is a
soak/L5 concern; here the reference seeds fresh from the first poll's equity.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
from datetime import UTC, datetime
from datetime import date as date_cls
from pathlib import Path

from modules.account_state.computed import (
    ReferenceState,
    apply_snapshot_to_reference,
    compute_dd_pct,
)
from modules.account_state.models import AccountSnapshot
from modules.account_state.winglet import _snapshot_to_payload
from winglets.base import BaseWinglet

from .broker_client import BrokerClient, BrokerError

_log = logging.getLogger(__name__)

# desk/state/account_refs — next to the rest of the runtime state.
# This is what makes drawdown survive an execution-process restart (audit C6).
DEFAULT_REFERENCE_DIR = Path(__file__).resolve().parents[3] / "state" / "account_refs"


class BrokerAccountStateWinglet(BaseWinglet):
    """Polls one demo/live account's broker.account_info() → publishes account.state.<id>.

    Publish-only (no DB). One per account × terminal, sharing the bridge's BrokerClient.
    """

    def __init__(
        self,
        *,
        account_id: str,
        broker: BrokerClient,
        bus_url: str = "ws://127.0.0.1:7777",
        poll_interval_s: float = 5.0,
        clock=None,  # noqa: ANN001 — optional () -> datetime (tests inject)
        reference_dir: Path | None = None,
    ) -> None:
        self.name = f"account-state-{account_id}"
        super().__init__(bus_url=bus_url)
        self.account_id = account_id
        self.broker = broker
        self.poll_interval_s = poll_interval_s
        self._clock = clock
        self._ref: ReferenceState | None = None
        self._poll_task: asyncio.Task | None = None  # type: ignore[type-arg]
        self._stop = asyncio.Event()
        ref_dir = Path(
            os.environ.get("DESK_ACCOUNT_REF_DIR") or reference_dir or DEFAULT_REFERENCE_DIR
        )
        self.reference_path = ref_dir / f"{account_id}.json"

    def _now(self) -> datetime:
        return self._clock() if self._clock is not None else datetime.now(tz=UTC)

    # ---------- Reference persistence (survives a process restart) ----------

    def _load_reference(self) -> ReferenceState | None:
        try:
            raw = json.loads(self.reference_path.read_text(encoding="utf-8"))
            return ReferenceState(
                account_id=self.account_id,
                current_utc_date=date_cls.fromisoformat(str(raw["current_utc_date"])),
                day_start_balance=float(raw["day_start_balance"]),
                day_start_equity=float(raw["day_start_equity"]),
                peak_equity_today=float(raw["peak_equity_today"]),
                peak_equity_all_time=float(raw["peak_equity_all_time"]),
                initial_balance=float(raw.get("initial_balance", 0.0) or 0.0),
            )
        except (OSError, ValueError, KeyError, TypeError) as e:
            if self.reference_path.exists():
                _log.warning(
                    "account-state[%s] unreadable reference %s: %s — seeding fresh",
                    self.account_id,
                    self.reference_path,
                    e,
                )
            return None

    def _save_reference(self, ref: ReferenceState) -> None:
        payload = {
            "account_id": ref.account_id,
            "current_utc_date": ref.current_utc_date.isoformat(),
            "day_start_balance": ref.day_start_balance,
            "day_start_equity": ref.day_start_equity,
            "peak_equity_today": ref.peak_equity_today,
            "peak_equity_all_time": ref.peak_equity_all_time,
            "initial_balance": ref.initial_balance,
            "saved_at_utc": datetime.now(tz=UTC).isoformat(),
        }
        try:
            self.reference_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.reference_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            tmp.replace(self.reference_path)
        except OSError as e:  # never let bookkeeping break the poll loop
            _log.warning("account-state[%s] could not persist reference: %s", self.account_id, e)

    async def on_start(self) -> None:
        # On-demand refresh (e.g. on trade open/close) so the gate sees fresh equity.
        await self.subscribe(f"account.state.refresh.{self.account_id}")
        # Publish once immediately so the gate has state before the first signal.
        await self._publish_once()
        self._poll_task = asyncio.create_task(self._poll_loop(), name=f"{self.name}-poll")

    async def on_stop(self) -> None:
        self._stop.set()
        if self._poll_task is not None:
            self._poll_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._poll_task
            self._poll_task = None

    async def on_message(self, envelope) -> None:  # noqa: ANN001
        if envelope.topic == f"account.state.refresh.{self.account_id}":
            await self._publish_once()

    async def _poll_loop(self) -> None:
        try:
            while not self._stop.is_set():
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(self._stop.wait(), timeout=self.poll_interval_s)
                if self._stop.is_set():
                    break
                await self._publish_once()
        except asyncio.CancelledError:
            raise

    async def _publish_once(self) -> None:
        try:
            info = await asyncio.to_thread(self.broker.account_info)
        except BrokerError as e:
            _log.warning("account-state[%s] account_info failed: %s", self.account_id, e)
            return
        now = self._now()
        if self._ref is None:
            # Hydrate from disk first (audit C6): a restart must not reset the
            # day-start/peak/initial anchors, otherwise both DD gates reopen.
            self._ref = self._load_reference()
        if self._ref is None:
            self._ref = ReferenceState(
                account_id=self.account_id,
                current_utc_date=now.astimezone(UTC).date(),
                day_start_balance=info.balance,
                day_start_equity=info.equity,
                peak_equity_today=info.equity,
                peak_equity_all_time=info.equity,
                initial_balance=info.balance,  # static total-DD anchor (#10)
            )
        new_ref, _rolled = apply_snapshot_to_reference(self._ref, info.balance, info.equity, now)
        if new_ref.initial_balance <= 0:
            # A legacy/corrupt file without the static anchor: use the first
            # observed value once, then keep it forever.
            new_ref.initial_balance = self._ref.initial_balance or info.balance
        self._ref = new_ref
        self._save_reference(new_ref)
        snap = AccountSnapshot(
            account_id=self.account_id,
            ts_utc=now,
            balance=info.balance,
            equity=info.equity,
            margin=info.margin,
            free_margin=info.free_margin,
            margin_level_pct=info.margin_level_pct,
            floating_pnl_usd=info.equity - info.balance,
            open_positions=[],  # gate uses equity/DD; position detail not needed here
            day_start_balance=new_ref.day_start_balance,
            day_start_equity=new_ref.day_start_equity,
            peak_equity_today=new_ref.peak_equity_today,
            peak_equity_all_time=new_ref.peak_equity_all_time,
            initial_balance=new_ref.initial_balance,
            dd_today_pct=compute_dd_pct(new_ref.peak_equity_today, info.equity),
            dd_total_pct=compute_dd_pct(new_ref.peak_equity_all_time, info.equity),
            trigger="poll",
        )
        with contextlib.suppress(Exception):
            await self.publish(f"account.state.{self.account_id}", _snapshot_to_payload(snap))
