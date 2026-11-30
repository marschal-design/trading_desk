"""NotificationModule — multi-channel routing with severity-aware
rate limiting. Doctrine §16.5.

Routing rules:
  INFO          → UI toast only
  WARN          → UI toast + Telegram (rate-limited per error_type)
  CRITICAL      → UI toast + Telegram + sound (no rate-limit)
  CATASTROPHIC  → UI toast + Telegram + sound + (future: SMS fallback)
"""

from __future__ import annotations

import asyncio
import logging

from .channel import NotificationChannel, NotificationMessage
from .rate_limiter import WarnRateLimiter

_log = logging.getLogger(__name__)


class NotificationModule:
    """Routes notifications to channels per severity.

    Phase 1 MVP: 2 channels max (Telegram + UI toast). Future channels
    (SMS, Discord, sound trigger) plug in via register_channel().
    """

    def __init__(self) -> None:
        self.channels: dict[str, NotificationChannel] = {}
        self.rate_limiter = WarnRateLimiter()

    def register_channel(self, channel: NotificationChannel) -> None:
        self.channels[channel.name] = channel

    async def deliver(self, msg: NotificationMessage, *, error_type: str | None = None) -> bool:
        """Route msg to appropriate channels.

        Args:
          msg: the notification
          error_type: classification key for rate-limiting (e.g. the
            event_type that triggered the notification). Required for WARN.

        Returns:
          True if at least one channel was attempted (delivery may still
          have failed observability-tier; we don't propagate). False if
          rate-limited and not emitted.
        """
        severity = msg.severity.lower()
        # An explicit channel override (msg.channels) wins over severity-based routing —
        # e.g. trade INFO alerts that should reach Telegram without pushing ALL info there.
        targets = list(msg.channels) if msg.channels else self._resolve_channels(severity)

        if severity == "warn":
            # Rate-limit per error_type. Never collapse unrelated sources into one
            # shared "unknown" bucket (audit M10).
            key = error_type or f"{msg.source}:{msg.severity}"
            decision = self.rate_limiter.evaluate(key)
            if not decision.emit:
                return False
            if decision.aggregated_count > 0:
                # Augment body with aggregation note
                msg = NotificationMessage(
                    severity=msg.severity,
                    title=msg.title,
                    body=f"{msg.body}\n(+ {decision.aggregated_count} aggregated since last alert)",
                    source=msg.source,
                    ts_utc=msg.ts_utc,
                    channels=msg.channels,
                )

        any_attempted = False
        delivered = 0
        attempts = 2 if severity in ("critical", "catastrophic") else 1
        for attempt in range(attempts):
            for ch_name in targets:
                ch = self.channels.get(ch_name)
                if ch is None:
                    continue
                any_attempted = True
                try:
                    await ch.send(msg)
                    delivered += 1
                except Exception as e:  # noqa: BLE001 — observability tier
                    _log.warning(
                        "Channel %s send failed (attempt %d/%d): %s",
                        ch_name,
                        attempt + 1,
                        attempts,
                        e,
                    )
            if delivered > 0:
                break
            if attempt + 1 < attempts:
                await asyncio.sleep(0.5)
        if any_attempted and delivered == 0:
            # Every channel failed: the caller must not believe this was delivered
            # (a lost CRITICAL alert was reported as success — audit H11).
            _log.error("Notification delivery failed on every channel: %s", msg.title)
            return False
        return any_attempted

    @staticmethod
    def _resolve_channels(severity: str) -> list[str]:
        if severity == "info":
            return ["ui_toast"]
        if severity == "warn":
            return ["ui_toast", "telegram"]
        if severity in ("critical", "catastrophic"):
            return ["ui_toast", "telegram"]  # sound = future channel registration
        return ["ui_toast"]  # default
