"""PaperLifecycleWinglet — auto-spawn paper instances for approved strategies.

Per BUS_TOPICS.md + doctrine §17.8:
  - SUBSCRIBES `analytics.approved_strategies.changed` — registry-change event
  - PUBLISHES `strategy.spawn_request` for approved-but-unassigned strategies

Idempotent: keeps a memory of which strategy IDs have already had a spawn
request issued in this session. Prevents duplicate spawns when multiple
registry-changed events fire close together.

Per-account assignment of new paper instances: defaults to the configured
`paper_account_id` (typically `paper_demo1`). All paper instances share
one paper account in MVP — multi-account splitting deferred to post-MVP.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from sqlalchemy.engine import Engine

from bus.message import MessageEnvelope
from modules.analytics import ApprovedStrategyRegistry
from winglets.base import BaseWinglet

if TYPE_CHECKING:
    pass

_log = logging.getLogger(__name__)


class PaperLifecycleWinglet(BaseWinglet):
    """One winglet per platform. Auto-spawns paper instances on registry change."""

    name = "paper-lifecycle-manager"

    def __init__(
        self,
        *,
        analytics_engine: Engine,
        bus_url: str = "ws://127.0.0.1:7777",
        paper_account_id: str = "paper_demo1",
        run_tag: str = "auto-paper",
    ) -> None:
        super().__init__(bus_url=bus_url)
        self.registry = ApprovedStrategyRegistry(analytics_engine)
        self.paper_account_id = paper_account_id
        self.run_tag = run_tag
        # Track which strategy_ids we've already issued spawn requests for
        # in this session (anti-duplicate).
        self._spawned_this_session: set[str] = set()

    async def on_start(self) -> None:
        await self.subscribe("analytics.approved_strategies.changed")
        # On boot: do a scan immediately so we catch strategies that were
        # already unassigned when we started.
        await self._scan_and_spawn()

    async def on_stop(self) -> None:
        pass

    async def on_message(self, envelope: MessageEnvelope) -> None:
        if envelope.topic == "analytics.approved_strategies.changed":
            await self._scan_and_spawn()

    async def _scan_and_spawn(self) -> None:
        """Find approved + unassigned strategies; publish spawn_request for each."""
        try:
            unassigned = self.registry.list_unassigned()
        except Exception as e:  # noqa: BLE001
            _log.warning("registry.list_unassigned failed: %s", e)
            return

        for row in unassigned:
            if row.strategy_id in self._spawned_this_session:
                continue
            self._spawned_this_session.add(row.strategy_id)
            payload = {
                "strategy_id": row.strategy_id,
                "account_id": self.paper_account_id,
                "run_tag": self.run_tag,
                "auto_start": True,
                "source": "paper-lifecycle-manager",
                "approval_date": row.approval_date.isoformat(),
            }
            try:
                await self.publish("strategy.spawn_request", payload)
                _log.info(
                    "paper-lifecycle: spawn requested for %s (run_tag=%s)",
                    row.strategy_id,
                    self.run_tag,
                )
            except Exception as e:  # noqa: BLE001
                _log.warning("spawn_request publish failed for %s: %s", row.strategy_id, e)

        # silence unused-import linter
        _ = datetime, UTC
