"""TerminalManagerWinglet — bus interface to terminal-manager.

Subscribes:
  - crisis.activated   → if mode in (kick_credentials, nuclear): kick all
  - terminal.spawn     → payload {account_id} → spawn one
  - terminal.resume    → payload {account_id} → clear crisis_paused + spawn
  - terminal.status    → query: respond with status() snapshot

Publishes:
  - terminal.spawned        payload {account_id, pid}
  - terminal.crashed        payload {account_id, retry_count}
  - terminal.giving_up      payload {account_id}  → CRITICAL audit + alert
  - logs.audit              for each lifecycle event
  - notify.send             on giving_up (CRITICAL)
"""

from __future__ import annotations

import logging

from bus.message import MessageEnvelope
from winglets.base import BaseWinglet

from .module import TerminalManager
from .restart_policy import Decision
from .spawner import TerminalConfig

_log = logging.getLogger(__name__)


class TerminalManagerWinglet(BaseWinglet):
    name = "terminal-manager"

    def __init__(
        self,
        configs: list[TerminalConfig],
        *,
        bus_url: str = "ws://127.0.0.1:7777",
        monitor_interval_s: float = 10.0,
    ) -> None:
        super().__init__(bus_url=bus_url)
        self.terminal_mgr = TerminalManager(
            configs=configs,
            monitor_interval_s=monitor_interval_s,
        )
        # Wire callbacks to bus publishes
        self.terminal_mgr.on_spawned = self._on_spawned
        self.terminal_mgr.on_crashed = self._on_crashed
        self.terminal_mgr.on_giving_up = self._on_giving_up

    async def on_start(self) -> None:
        await self.subscribe("crisis.activated")
        await self.subscribe("terminal.spawn")
        await self.subscribe("terminal.resume")
        await self.subscribe("terminal.status")
        # NOTE: we do NOT auto-start MT5s here. Spawn must be explicit
        # via `terminal.spawn` requests, OR via UI/CLI on demand.
        # Reason: cold-start in crisis = don't want auto-spawn

    async def on_stop(self) -> None:
        await self.terminal_mgr.stop_all()

    async def on_message(self, envelope: MessageEnvelope) -> None:
        topic = envelope.topic
        if topic == "crisis.activated":
            await self._handle_crisis(envelope)
        elif topic == "terminal.spawn":
            await self._handle_spawn(envelope)
        elif topic == "terminal.resume":
            await self._handle_resume(envelope)
        elif topic == "terminal.status":
            await self._handle_status(envelope)

    # ---------- Handlers ----------

    async def _handle_crisis(self, envelope: MessageEnvelope) -> None:
        mode = envelope.payload.get("mode")
        if mode in ("kick_credentials", "nuclear"):
            await self.terminal_mgr.kick_credentials()
            await self._publish_audit(
                action_type="TERMINAL_KICK_ALL",
                severity="critical",
                correlation_id=envelope.correlation_id,
                target=None,
                context={"crisis_mode": mode},
            )

    async def _handle_spawn(self, envelope: MessageEnvelope) -> None:
        account_id = envelope.payload.get("account_id")
        if not account_id:
            return
        try:
            await self.terminal_mgr.spawn(account_id)
            await self.publish(
                "terminal.spawn.response",
                {"account_id": account_id, "status": "ok"},
                correlation_id=envelope.correlation_id,
            )
        except Exception as e:  # noqa: BLE001
            await self.publish(
                "terminal.spawn.response",
                {"account_id": account_id, "status": "error", "message": str(e)},
                correlation_id=envelope.correlation_id,
            )

    async def _handle_resume(self, envelope: MessageEnvelope) -> None:
        account_id = envelope.payload.get("account_id")
        if not account_id:
            return
        try:
            await self.terminal_mgr.resume(account_id)
            await self.publish(
                "terminal.resume.response",
                {"account_id": account_id, "status": "ok"},
                correlation_id=envelope.correlation_id,
            )
            await self._publish_audit(
                action_type="TERMINAL_RESUMED",
                severity="warn",
                correlation_id=envelope.correlation_id,
                target=account_id,
                context={},
            )
        except Exception as e:  # noqa: BLE001
            await self.publish(
                "terminal.resume.response",
                {"account_id": account_id, "status": "error", "message": str(e)},
                correlation_id=envelope.correlation_id,
            )

    async def _handle_status(self, envelope: MessageEnvelope) -> None:
        await self.publish(
            "terminal.status.response",
            {"terminals": self.terminal_mgr.status()},
            correlation_id=envelope.correlation_id,
        )

    # ---------- Callbacks (called from TerminalManager monitor loop) ----------

    async def _on_spawned(self, account_id: str, pid: int) -> None:
        await self.publish(
            "terminal.spawned",
            {"account_id": account_id, "pid": pid},
        )
        await self._publish_audit(
            action_type="TERMINAL_SPAWNED",
            severity="info",
            correlation_id=None,
            target=account_id,
            context={"pid": pid},
        )

    async def _on_crashed(self, account_id: str, decision: Decision) -> None:
        await self.publish(
            "terminal.crashed",
            {"account_id": account_id, "retry_count": decision.retry_count},
        )
        await self._publish_audit(
            action_type="TERMINAL_CRASHED",
            severity="warn",
            correlation_id=None,
            target=account_id,
            context={"retry_count": decision.retry_count, "action": decision.action},
        )

    async def _on_giving_up(self, account_id: str) -> None:
        await self.publish(
            "terminal.giving_up",
            {"account_id": account_id},
        )
        await self._publish_audit(
            action_type="TERMINAL_GIVING_UP",
            severity="critical",
            correlation_id=None,
            target=account_id,
            context={"reason": "exceeded retry budget"},
        )
        await self.publish(
            "notify.send",
            {
                "severity": "critical",
                "title": f"Terminal {account_id} gave up",
                "body": (
                    "MT5 terminal exceeded retry budget. Manual intervention required.\n"
                    "Investigate then send terminal.resume to reset retry counter."
                ),
                "source": self.name,
            },
        )

    # ---------- Audit helper ----------

    async def _publish_audit(
        self,
        *,
        action_type: str,
        severity: str,
        correlation_id: str | None,
        target: str | None,
        context: dict,
    ) -> None:
        await self.publish(
            "logs.audit",
            {
                "action_category": "system",
                "action_type": action_type,
                "severity": severity,
                "actor": "system",
                "target": target,
                "context_json": context,
            },
            correlation_id=correlation_id,
        )
