"""RuntimeControlWinglet — process-level control over the bus.

Two questions an operator tool cannot answer from the outside:

  * **Is this process the brain I started?** A listening port proves nothing: it
    could be a leftover from a previous run, or another app entirely. `system.status`
    answers with this process' own pid, boot time and live winglet states.
  * **Is it finished booting?** Answering proves the bus is up; `boot_complete` is
    what says every winglet of the composition has subscribed. A supervisor or
    cockpit that skips this will query modules that are not listening yet.
  * **Can it stop cleanly?** `system.shutdown` lets the brain run its normal
    shutdown path (stop winglets in reverse order, close the bus, dispose engines)
    instead of being killed. A supervisor falls back to terminating the pid only
    when this does not answer.

Ownership of the actual shutdown lives with the entry point (it owns the stop
event), so this winglet takes a callback rather than reaching into the loop.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from bus.message import MessageEnvelope
from winglets.base import BaseWinglet

if TYPE_CHECKING:
    from winglets.base import WingletState

_log = logging.getLogger(__name__)


class RuntimeControlWinglet(BaseWinglet):
    """Answers `system.status` and triggers a graceful `system.shutdown`."""

    name = "runtime-control"

    def __init__(
        self,
        *,
        on_shutdown: Callable[[], None],
        bus_url: str = "ws://127.0.0.1:7777",
        state_dir: str | None = None,
        db_root: str | None = None,
        version: str = "0.1.0.dev0",
    ) -> None:
        super().__init__(bus_url=bus_url)
        self._on_shutdown = on_shutdown
        self.state_dir = state_dir
        self.db_root = db_root
        self.version = version
        self.started_at = datetime.now(tz=UTC)
        self.boot_complete = False
        self._downstream: Callable[[], list[tuple[str, WingletState]]] | None = None

    def watch(self, provider: Callable[[], list[tuple[str, WingletState]]]) -> None:
        """Register how to enumerate the other winglets (set by the entry point)."""
        self._downstream = provider

    def mark_boot_complete(self) -> None:
        """The entry point finished starting every winglet: answers are now complete.

        Answering `system.status` proves the bus is up, not that the brain is
        finished booting — this winglet starts second, so a supervisor that treats
        the first answer as readiness sees a half-started platform. Only the entry
        point knows when its own composition is done, so it calls this.
        """
        self.boot_complete = True
        _log.info(
            "boot complete: %d winglets online", len(self._downstream() if self._downstream else ())
        )

    async def on_start(self) -> None:
        await self.subscribe("system.status")
        await self.subscribe("system.shutdown")

    async def on_message(self, envelope: MessageEnvelope) -> None:
        if envelope.topic == "system.status":
            await self.run_command(envelope, self._status)
        elif envelope.topic == "system.shutdown":
            await self._shutdown(envelope)

    def _status(self) -> dict:
        winglets = self._downstream() if self._downstream is not None else []
        return {
            "pid": os.getpid(),
            "started_at": self.started_at.isoformat(),
            "bus_url": self.bus_url,
            "version": self.version,
            "state_dir": self.state_dir,
            "db_root": self.db_root,
            # False while the entry point is still starting winglets: an answer is
            # not a readiness signal until this flips.
            "boot_complete": self.boot_complete,
            "winglets": [
                {"name": name, "state": str(state.value if hasattr(state, "value") else state)}
                for name, state in winglets
            ],
        }

    async def _shutdown(self, envelope: MessageEnvelope) -> None:
        _log.info("system.shutdown received from %s", envelope.sender)
        # Answer first: the caller must learn "accepted" before the bus disappears.
        await self.reply_command(envelope, ok=True, result={"stopping": True})
        await self.audit_command(envelope, "SYSTEM_SHUTDOWN", severity="warning")
        self._on_shutdown()
