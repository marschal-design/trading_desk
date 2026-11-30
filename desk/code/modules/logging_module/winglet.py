"""LoggingModuleWinglet — subscribes to logs.* topics and persists.

Topic subscriptions:
  - logs.event   payload: severity/source/event_type/message/payload/etc.
                  → writes to logs.events
  - logs.audit   payload: action_category/action_type/severity/actor/etc.
                  → writes to logs.audit_log (hash-chained)
  - winglet.*.heartbeat  → writes as INFO event (Phase 1: every heartbeat;
                            Phase 2: state-change-only via Approach B)

Future enhancements (Phase 2):
  - 4-layer flooding protection
  - Heartbeat optimization (Approach B)
  - Async batch writes for INFO tier
  - Periodic logs.metrics publish
"""

from __future__ import annotations

import asyncio
import logging

from sqlalchemy import Engine

from bus.message import MessageEnvelope
from winglets.base import BaseWinglet

from .module import LoggingModule

_log = logging.getLogger(__name__)


class LoggingModuleWinglet(BaseWinglet):
    name = "logging-module"

    def __init__(
        self,
        *,
        engine: Engine,
        bus_url: str = "ws://127.0.0.1:7777",
    ) -> None:
        super().__init__(bus_url=bus_url)
        self.module = LoggingModule(engine)
        # Heartbeats are persisted only when the reported state changes
        # (audit M11): one row per winglet per 5 s grew logs.db without bound.
        self._last_heartbeat_state: dict[str, str] = {}

    async def on_start(self) -> None:
        await self.subscribe("logs.event")
        await self.subscribe("logs.audit")
        await self.subscribe("winglet.*.heartbeat")
        await self.subscribe("winglet.*.online")
        await self.subscribe("winglet.*.offline")

    async def on_message(self, envelope: MessageEnvelope) -> None:
        topic = envelope.topic
        if topic == "logs.event":
            await self._handle_event(envelope)
        elif topic == "logs.audit":
            await self._handle_audit(envelope)
        elif topic.startswith("winglet.") and topic.endswith(".heartbeat"):
            await self._handle_heartbeat(envelope)
        elif topic.startswith("winglet.") and (
            topic.endswith(".online") or topic.endswith(".offline")
        ):
            await self._handle_lifecycle(envelope)

    # ---------- Handlers ----------

    async def _handle_event(self, envelope: MessageEnvelope) -> None:
        p = envelope.payload
        await asyncio.to_thread(
            self.module.events.write,
            severity=p.get("severity", "info"),
            source=p.get("source", envelope.sender),
            event_type=p.get("event_type", "generic"),
            message=p.get("message", ""),
            payload=p.get("payload"),
            strategy_name=p.get("strategy_name"),
            account_id=p.get("account_id"),
            correlation_id=envelope.correlation_id,
        )

    async def _handle_audit(self, envelope: MessageEnvelope) -> None:
        p = envelope.payload
        # Never drop an audit row because a publisher forgot a field: the trail is
        # the last thing that must survive (audit H6).
        await self.module.audit.write(
            action_category=str(p.get("action_category") or "system"),
            action_type=str(p.get("action_type") or "UNKNOWN"),
            severity=p.get("severity", "info"),
            actor=p.get("actor", "system"),
            target=p.get("target"),
            correlation_id=envelope.correlation_id,
            account_type=p.get("account_type"),
            context=p.get("context_json", {}),
        )

    async def _handle_heartbeat(self, envelope: MessageEnvelope) -> None:
        # Extract winglet name from topic: "winglet.<name>.heartbeat"
        parts = envelope.topic.split(".")
        winglet_name = parts[1] if len(parts) >= 3 else envelope.sender
        state = str((envelope.payload or {}).get("state", ""))
        if state and self._last_heartbeat_state.get(winglet_name) == state:
            return  # unchanged heartbeat: nothing to persist (audit M11)
        if state:
            self._last_heartbeat_state[winglet_name] = state
        await asyncio.to_thread(
            self.module.events.write,
            severity="info",
            source=winglet_name,
            event_type="heartbeat",
            message=f"heartbeat from {winglet_name}",
            payload=envelope.payload,
        )

    async def _handle_lifecycle(self, envelope: MessageEnvelope) -> None:
        parts = envelope.topic.split(".")
        winglet_name = parts[1] if len(parts) >= 3 else envelope.sender
        event = parts[2] if len(parts) >= 3 else "lifecycle"
        await asyncio.to_thread(
            self.module.events.write,
            severity="info",
            source=winglet_name,
            event_type=f"lifecycle_{event}",
            message=f"{winglet_name} {event}",
            payload=envelope.payload,
        )
