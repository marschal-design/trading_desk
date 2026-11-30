"""Notification channel interface + implementations.

Channels:
  - BusTelegramChannel: publishes notify.send.telegram on bus →
    telegram-bot winglet calls Telegram API. This is the PRODUCTION path
    since Phase 6c.1 (single owner of the Telegram credentials).
  - BusUIToastChannel: publishes notify.send.ui_toast on bus → UI
    consumes via Electron renderer. Replaces the in-memory UIToastChannel
    queue for the production path.
  - TelegramChannel: DEPRECATED HTTP-direct Telegram API path. Predates
    telegram-bot winglet. Kept only for the now-disused Phase 1 wiring;
    do not register in new code. See SUGGESTIONS for full removal.
  - MockTelegramChannel: captures sent messages — used by routing tests
    (TestRouting in test_module.py) that exercise NotificationModule.deliver
    behaviour independently of bus plumbing.
  - UIToastChannel: in-memory queue stub — used by the same routing tests.
"""

from __future__ import annotations

import html
import logging
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime

import aiohttp

from errors.taxonomy import ObservabilityError

_log = logging.getLogger(__name__)

# Publisher callable injected by the winglet — bus.publish(topic, payload).
BusPublisher = Callable[[str, dict], Awaitable[None]]


@dataclass(frozen=True)
class NotificationMessage:
    severity: str  # info / warn / critical / catastrophic
    title: str
    body: str
    source: str  # winglet name or "user"
    ts_utc: datetime = field(default_factory=lambda: datetime.now(tz=UTC))
    # Optional explicit channel override. When set, routing uses THESE channels instead
    # of the severity default (e.g. trade INFO alerts that should still reach Telegram
    # without making ALL info severity push to Telegram). None = severity-based routing.
    channels: tuple[str, ...] | None = None


class NotificationChannel(ABC):
    """One delivery channel. Channels are registered with NotificationModule."""

    name: str

    @abstractmethod
    async def send(self, msg: NotificationMessage) -> None:
        """Deliver one message. Should not raise on transient errors;
        wrap as ObservabilityError if persistent.
        """


# ---------- Telegram (real) ----------


class TelegramChannel(NotificationChannel):
    """HTTP-based Telegram Bot API channel.

    Bot token + chat_id supplied at init. Token would normally come
    from credential-manager via @dpapi: reference resolved at startup.
    """

    name = "telegram"

    def __init__(self, *, bot_token: str, chat_id: str | int) -> None:
        self.bot_token = bot_token
        self.chat_id = chat_id
        self._base_url = f"https://api.telegram.org/bot{bot_token}"

    async def send(self, msg: NotificationMessage) -> None:
        text = self._format(msg)
        url = f"{self._base_url}/sendMessage"
        payload = {
            "chat_id": self.chat_id,
            "text": text,
            "parse_mode": "HTML",
        }
        try:
            async with (
                aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session,
                session.post(url, json=payload) as resp,
            ):
                if resp.status >= 400:
                    body = await resp.text()
                    raise ObservabilityError(
                        f"Telegram send failed: HTTP {resp.status}",
                        context={"body": body[:200]},
                    )
        except aiohttp.ClientError as e:
            raise ObservabilityError(
                "Telegram HTTP error", context={"error": str(e)}, cause=e
            ) from e

    @staticmethod
    def _format(msg: NotificationMessage) -> str:
        prefix = {
            "info": "ℹ️",
            "warn": "⚠️",
            "critical": "🚨",
            "catastrophic": "🆘",
        }.get(msg.severity, "•")
        # Escape: Telegram rejects the whole message with a 400 on a stray `<`/`&`
        # (audit H11), and the body is free text.
        return (
            f"{prefix} <b>{html.escape(msg.severity.upper())}</b> — "
            f"<i>{html.escape(msg.source)}</i>\n"
            f"<b>{html.escape(msg.title)}</b>\n"
            f"{html.escape(msg.body)}"
        )


# ---------- Mock (for tests) ----------


class MockTelegramChannel(NotificationChannel):
    """Captures messages instead of sending. Used in CI."""

    name = "telegram"

    def __init__(self) -> None:
        self.sent: list[NotificationMessage] = []
        self.fail_next: int = 0  # if > 0, raise N times then succeed

    async def send(self, msg: NotificationMessage) -> None:
        if self.fail_next > 0:
            self.fail_next -= 1
            raise ObservabilityError("Mock-induced telegram failure")
        self.sent.append(msg)

    def reset(self) -> None:
        self.sent.clear()
        self.fail_next = 0


# ---------- UI toast queue (stub) ----------


class UIToastChannel(NotificationChannel):
    """In-memory toast queue. Used in routing tests only."""

    name = "ui_toast"

    def __init__(self, max_size: int = 100) -> None:
        self.queue: list[NotificationMessage] = []
        self.max_size = max_size

    async def send(self, msg: NotificationMessage) -> None:
        self.queue.append(msg)
        if len(self.queue) > self.max_size:
            # Drop oldest
            self.queue = self.queue[-self.max_size :]


# ---------- Production bus-publishing channels (Phase 6c.1) ----------


def _format_html(msg: NotificationMessage) -> str:
    """HTML-formatted Telegram message body — matches old TelegramChannel.

    All interpolated values are escaped: `parse_mode="HTML"` means an unescaped
    `<` or `&` makes the Bot API reject the whole message (audit H11).
    """
    prefix = {
        "info": "ℹ️",
        "warn": "⚠️",
        "critical": "🚨",
        "catastrophic": "🆘",
    }.get(msg.severity, "•")
    return (
        f"{prefix} <b>{html.escape(msg.severity.upper())}</b> — "
        f"<i>{html.escape(msg.source)}</i>\n"
        f"<b>{html.escape(msg.title)}</b>\n"
        f"{html.escape(msg.body)}"
    )


class BusTelegramChannel(NotificationChannel):
    """Publishes `notify.send.telegram` on the bus.

    The telegram-bot winglet (Phase 6c.1) subscribes this topic and calls
    the Telegram Bot API. Routing + rate-limiting decisions stay in
    NotificationModule; the actual HTTP call lives in telegram-bot which
    owns the bot credentials.
    """

    name = "telegram"

    def __init__(self, publish: BusPublisher) -> None:
        self._publish = publish

    async def send(self, msg: NotificationMessage) -> None:
        payload = {
            "text": _format_html(msg),
            "parse_mode": "HTML",
            "severity": msg.severity,
            "source": msg.source,
        }
        try:
            await self._publish("notify.send.telegram", payload)
        except Exception as e:  # noqa: BLE001 — observability tier; never break sender
            raise ObservabilityError(
                "notify.send.telegram publish failed", context={"error": str(e)}, cause=e
            ) from e


class BusUIToastChannel(NotificationChannel):
    """Publishes `notify.send.ui_toast` on the bus for the Electron UI."""

    name = "ui_toast"

    def __init__(self, publish: BusPublisher) -> None:
        self._publish = publish

    async def send(self, msg: NotificationMessage) -> None:
        payload = {
            "severity": msg.severity,
            "title": msg.title,
            "body": msg.body,
            "source": msg.source,
            "ts_utc": msg.ts_utc.isoformat(),
        }
        try:
            await self._publish("notify.send.ui_toast", payload)
        except Exception as e:  # noqa: BLE001
            raise ObservabilityError(
                "notify.send.ui_toast publish failed", context={"error": str(e)}, cause=e
            ) from e
