"""Tests for the bus-publishing channels added in Phase 6c.1.

Validates that notify.send → notification-module → notify.send.telegram /
notify.send.ui_toast flow works end-to-end over a real bus server.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator

import pytest

from bus.client import BusClient
from bus.message import MessageEnvelope
from bus.server import BusServer
from modules.notification_module import (
    BusTelegramChannel,
    BusUIToastChannel,
    NotificationMessage,
)
from modules.notification_module.winglet import NotificationModuleWinglet

_TEST_PORT = 28803
_TEST_URL = f"ws://127.0.0.1:{_TEST_PORT}"


@contextlib.asynccontextmanager
async def _running_server() -> AsyncIterator[BusServer]:
    server = BusServer(host="127.0.0.1", port=_TEST_PORT)
    await server.start()
    try:
        yield server
    finally:
        await server.stop()


async def _wait_for(predicate, timeout: float = 3.0, interval: float = 0.05) -> None:
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        if predicate():
            return
        await asyncio.sleep(interval)
    raise AssertionError(f"predicate did not become true within {timeout}s")


class TestBusTelegramChannel:
    @pytest.mark.asyncio
    async def test_publishes_notify_send_telegram(self) -> None:
        captured: list[tuple[str, dict]] = []

        async def fake_publish(topic: str, payload: dict) -> None:
            captured.append((topic, payload))

        ch = BusTelegramChannel(publish=fake_publish)
        await ch.send(
            NotificationMessage(severity="critical", title="boom", body="oh no", source="t")
        )
        assert len(captured) == 1
        topic, payload = captured[0]
        assert topic == "notify.send.telegram"
        assert "boom" in payload["text"]
        assert "oh no" in payload["text"]
        assert payload["parse_mode"] == "HTML"
        assert payload["severity"] == "critical"


class TestBusUIToastChannel:
    @pytest.mark.asyncio
    async def test_publishes_notify_send_ui_toast(self) -> None:
        captured: list[tuple[str, dict]] = []

        async def fake_publish(topic: str, payload: dict) -> None:
            captured.append((topic, payload))

        ch = BusUIToastChannel(publish=fake_publish)
        await ch.send(NotificationMessage(severity="info", title="hi", body="hello", source="x"))
        assert len(captured) == 1
        topic, payload = captured[0]
        assert topic == "notify.send.ui_toast"
        assert payload["severity"] == "info"
        assert payload["title"] == "hi"
        assert payload["body"] == "hello"
        assert payload["source"] == "x"


@pytest.mark.asyncio
async def test_winglet_default_channels_publish_to_bus() -> None:
    """End-to-end: notify.send → winglet → notify.send.telegram + notify.send.ui_toast."""
    async with _running_server():
        publisher = BusClient(name="t-pub", url=_TEST_URL)
        await publisher.connect()
        listener = BusClient(name="t-listen", url=_TEST_URL)
        await listener.connect()

        telegram_msgs: list[MessageEnvelope] = []
        ui_msgs: list[MessageEnvelope] = []

        await listener.subscribe("notify.send.telegram", lambda env: telegram_msgs.append(env))
        await listener.subscribe("notify.send.ui_toast", lambda env: ui_msgs.append(env))

        # Default channels (no channels= kwarg) — uses BusTelegramChannel + BusUIToastChannel
        wg = NotificationModuleWinglet(bus_url=_TEST_URL)
        await wg.start()
        await asyncio.sleep(0.1)

        # CRITICAL → routes to both ui_toast + telegram
        await publisher.publish(
            "notify.send",
            {
                "severity": "critical",
                "title": "tradedesk down",
                "body": "MT5 disconnected",
                "source": "terminal-manager",
            },
        )

        await _wait_for(lambda: len(telegram_msgs) >= 1 and len(ui_msgs) >= 1, timeout=3.0)

        assert telegram_msgs[0].payload["severity"] == "critical"
        assert "tradedesk down" in telegram_msgs[0].payload["text"]
        assert ui_msgs[0].payload["title"] == "tradedesk down"

        await wg.stop()
        await publisher.close()
        await listener.close()


@pytest.mark.asyncio
async def test_winglet_info_only_publishes_ui_toast() -> None:
    """INFO severity → only notify.send.ui_toast, no telegram."""
    async with _running_server():
        publisher = BusClient(name="t-pub2", url=_TEST_URL)
        await publisher.connect()
        listener = BusClient(name="t-listen2", url=_TEST_URL)
        await listener.connect()

        telegram_msgs: list[MessageEnvelope] = []
        ui_msgs: list[MessageEnvelope] = []
        await listener.subscribe("notify.send.telegram", lambda env: telegram_msgs.append(env))
        await listener.subscribe("notify.send.ui_toast", lambda env: ui_msgs.append(env))

        wg = NotificationModuleWinglet(bus_url=_TEST_URL)
        await wg.start()
        await asyncio.sleep(0.1)

        await publisher.publish(
            "notify.send",
            {
                "severity": "info",
                "title": "heartbeat",
                "body": "all green",
                "source": "logging-module",
            },
        )

        await _wait_for(lambda: len(ui_msgs) >= 1, timeout=2.0)
        await asyncio.sleep(0.2)  # give time for any (unwanted) telegram pub to land
        assert len(telegram_msgs) == 0

        await wg.stop()
        await publisher.close()
        await listener.close()
