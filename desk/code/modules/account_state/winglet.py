"""AccountStateProviderWinglet — bus interface to AccountStateProvider.

Per BUS_TOPICS.md:
  - PUBLISHES `account.state.<account_id>` after each snapshot
  - SUBSCRIBES `account.state.refresh.<account_id>` for on-demand snapshot

One winglet per (broker, account). Shares the MT5 process with the
candle-importer for the same broker (per Phase 4 kickoff decision).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from dataclasses import asdict
from typing import TYPE_CHECKING

from sqlalchemy.engine import Engine

from bus.message import MessageEnvelope
from winglets.base import BaseWinglet

from .models import AccountSnapshot
from .provider import AccountStateProvider

if TYPE_CHECKING:
    from modules.strategy_harness.account_handle import AccountHandle

_log = logging.getLogger(__name__)


class AccountStateProviderWinglet(BaseWinglet):
    """One winglet per (broker, account). Publishes snapshots; responds to
    on-demand refresh requests.

    `name` includes the account_id so multiple providers (per account) can
    co-exist as separate winglet identities on the bus.
    """

    def __init__(
        self,
        *,
        account_handle: AccountHandle,
        journals_engine: Engine,
        analytics_engine: Engine,
        bus_url: str = "ws://127.0.0.1:7777",
        poll_interval_s: float = 10.0,
    ) -> None:
        self.name = f"account-state-{account_handle.account_id}"
        super().__init__(bus_url=bus_url)
        self.account_id = account_handle.account_id
        self.provider = AccountStateProvider(
            account_handle=account_handle,
            journals_engine=journals_engine,
            analytics_engine=analytics_engine,
            poll_interval_s=poll_interval_s,
            on_snapshot=self._on_snapshot_sync,
        )
        # Deferred publishes: on_snapshot is sync; we enqueue + flush on the
        # winglet's loop via an asyncio.Queue.
        self._publish_queue: asyncio.Queue[AccountSnapshot] = asyncio.Queue()
        self._publisher_task: asyncio.Task | None = None

    async def on_start(self) -> None:
        await self.subscribe(f"account.state.refresh.{self.account_id}")
        self.provider.initialize_reference()
        self._publisher_task = asyncio.create_task(
            self._publisher_loop(), name=f"{self.name}-publisher"
        )
        await self.provider.start()

    async def on_stop(self) -> None:
        await self.provider.stop()
        if self._publisher_task is not None:
            self._publisher_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._publisher_task
            self._publisher_task = None

    async def on_message(self, envelope: MessageEnvelope) -> None:
        if envelope.topic == f"account.state.refresh.{self.account_id}":
            # Trigger an immediate snapshot off-event-loop (sync I/O)
            await asyncio.to_thread(self.provider.snapshot_now, trigger="manual")

    # ---------- Internals ----------

    def _on_snapshot_sync(self, snap: AccountSnapshot) -> None:
        """Called sync from provider.snapshot_now — enqueue for async publish."""
        try:
            self._publish_queue.put_nowait(snap)
        except asyncio.QueueFull:
            _log.warning("account.state publish queue full for %s, dropping", self.account_id)

    async def _publisher_loop(self) -> None:
        """Consume from queue + publish to bus."""
        try:
            while True:
                snap = await self._publish_queue.get()
                try:
                    await self.publish(
                        f"account.state.{self.account_id}",
                        _snapshot_to_payload(snap),
                    )
                except Exception as e:  # noqa: BLE001
                    _log.warning("publish account.state.%s failed: %s", self.account_id, e)
        except asyncio.CancelledError:
            raise


def _snapshot_to_payload(snap: AccountSnapshot) -> dict:
    """JSON-safe dict for the bus envelope."""
    d = asdict(snap)
    d["ts_utc"] = snap.ts_utc.isoformat()
    # Flatten datetime fields inside open_positions
    flat_positions = []
    for p in d.get("open_positions", []):
        if "opened_at" in p and p["opened_at"] is not None and not isinstance(p["opened_at"], str):
            p = dict(p)
            p["opened_at"] = (
                p["opened_at"].isoformat()
                if hasattr(p["opened_at"], "isoformat")
                else str(p["opened_at"])
            )
        flat_positions.append(p)
    d["open_positions"] = flat_positions
    return d
