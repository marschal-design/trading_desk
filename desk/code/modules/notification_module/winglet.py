"""NotificationModuleWinglet — bus interface to the notification module.

Subscribes to:
  - notify.send  payload: {severity, title, body, source, error_type?}

Modules + winglets call notify.send instead of channel APIs directly,
keeping channel selection + rate-limiting + audit centralized.

Default channels (Phase 6c.1):
  - BusTelegramChannel → publishes notify.send.telegram (telegram-bot consumes)
  - BusUIToastChannel  → publishes notify.send.ui_toast  (Electron UI consumes)

Both production paths flow over the bus; the legacy HTTP-direct
TelegramChannel is deprecated. Pass `channels=` explicitly to override
for tests.
"""

from __future__ import annotations

import logging

from bus.message import MessageEnvelope
from winglets.base import BaseWinglet

from .channel import (
    BusTelegramChannel,
    BusUIToastChannel,
    NotificationChannel,
    NotificationMessage,
)
from .module import NotificationModule

_log = logging.getLogger(__name__)


class NotificationModuleWinglet(BaseWinglet):
    name = "notification-module"

    def __init__(
        self,
        *,
        channels: list[NotificationChannel] | None = None,
        bus_url: str = "ws://127.0.0.1:7777",
    ) -> None:
        super().__init__(bus_url=bus_url)
        self.module = NotificationModule()
        if channels is None:
            # Production default: route everything via bus.
            channels = [
                BusTelegramChannel(publish=self.publish),
                BusUIToastChannel(publish=self.publish),
            ]
        for ch in channels:
            self.module.register_channel(ch)

    async def on_start(self) -> None:
        await self.subscribe("notify.send")

    async def on_message(self, envelope: MessageEnvelope) -> None:
        if envelope.topic != "notify.send":
            return

        p = envelope.payload
        chans = p.get("channels")
        msg = NotificationMessage(
            severity=p.get("severity", "info"),
            title=p.get("title", ""),
            body=p.get("body", ""),
            source=p.get("source", envelope.sender),
            channels=tuple(chans) if chans else None,
        )
        await self.module.deliver(msg, error_type=p.get("error_type"))
