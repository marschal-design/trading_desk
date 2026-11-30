"""TelegramBotWinglet integration with real bus + fake Telegram client."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from bus.client import BusClient
from bus.message import MessageEnvelope
from bus.server import BusServer
from db.base import (
    AnalyticsBase,
    JournalsBase,
    PlatformBase,
    create_engine_for_db,
)
from db.models import AccountStateSnapshot
from modules.telegram_bot.winglet import TelegramBotWinglet

_TEST_PORT = 28800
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


class FakeTelegramClient:
    """Stand-in for TelegramClient. Tests push updates via push_update();
    sent messages collected in sent_messages.
    """

    def __init__(self, *, bot_username: str = "test_bot") -> None:
        self.bot_username = bot_username
        self._update_queue: asyncio.Queue[dict] = asyncio.Queue()
        self.sent_messages: list[dict] = []

    async def get_me(self) -> dict:
        return {"id": 1, "username": self.bot_username, "first_name": "Test"}

    async def get_updates(self, *, offset=None, timeout_s=30, allowed_updates=None) -> list[dict]:  # noqa: ANN001
        # Block until at least one update OR sleep brief
        try:
            update = await asyncio.wait_for(self._update_queue.get(), timeout=0.2)
            return [update]
        except TimeoutError:
            return []

    async def send_message(
        self,
        *,
        chat_id: int,
        text: str,
        parse_mode="MarkdownV2",
        disable_web_page_preview: bool = True,
    ) -> dict:  # noqa: ANN001
        self.sent_messages.append({"chat_id": chat_id, "text": text, "parse_mode": parse_mode})
        return {"message_id": len(self.sent_messages), "text": text}

    async def aclose(self) -> None:
        pass

    # Test helper
    def push_message(self, *, user_id: int, chat_id: int, text: str) -> None:
        self._update_queue.put_nowait(
            {
                "update_id": int(datetime.now().timestamp() * 1000) % 1_000_000,
                "message": {
                    "from": {"id": user_id, "first_name": "user"},
                    "chat": {"id": chat_id, "type": "private"},
                    "text": text,
                },
            }
        )


@pytest.fixture
def engines(tmp_path: Path):
    p = create_engine_for_db(tmp_path / "platform.db")
    j = create_engine_for_db(tmp_path / "journals.db")
    a = create_engine_for_db(tmp_path / "analytics.db")
    PlatformBase.metadata.create_all(p)
    JournalsBase.metadata.create_all(j)
    AnalyticsBase.metadata.create_all(a)
    yield p, j, a
    p.dispose()
    j.dispose()
    a.dispose()


ADMIN_ID = 12345678


def _make_winglet(engines, fake_client) -> TelegramBotWinglet:
    p, j, a = engines
    return TelegramBotWinglet(
        bot_token="fake",
        admin_user_id=ADMIN_ID,
        platform_engine=p,
        journals_engine=j,
        analytics_engine=a,
        bus_url=_TEST_URL,
        client=fake_client,  # type: ignore[arg-type]
    )


@pytest.mark.asyncio
async def test_winglet_reads_status_and_replies(engines) -> None:
    """Telegram /status from admin → bot calls send_message with status text."""
    p, j, a = engines
    with Session(a) as s:
        s.add(
            AccountStateSnapshot(
                account_id="paper_demo1",
                ts_utc=datetime(2026, 5, 13, 10, tzinfo=UTC),
                balance=10000.0,
                equity=10100.0,
                floating_pnl_usd=100.0,
                day_start_balance=10000.0,
                day_start_equity=10000.0,
                peak_equity_today=10100.0,
                peak_equity_all_time=10100.0,
                dd_today_pct=0.0,
                open_positions_count=0,
            )
        )
        s.commit()

    async with _running_server():
        fake = FakeTelegramClient()
        wg = _make_winglet(engines, fake)
        await wg.start()

        fake.push_message(user_id=ADMIN_ID, chat_id=ADMIN_ID, text="/status")
        await _wait_for(lambda: len(fake.sent_messages) >= 1, timeout=3.0)

        text = fake.sent_messages[0]["text"]
        assert "Desk Platform Status" in text
        assert "`paper_demo1`" in text

        await wg.stop()


@pytest.mark.asyncio
async def test_winglet_kill_all_publishes_crisis(engines) -> None:
    async with _running_server():
        # External listener for crisis topic
        listener = BusClient(name="t-listen", url=_TEST_URL)
        await listener.connect()
        crisis_events: list[MessageEnvelope] = []

        async def on_crisis(env: MessageEnvelope) -> None:
            crisis_events.append(env)

        await listener.subscribe("crisis.trigger", on_crisis)

        fake = FakeTelegramClient()
        wg = _make_winglet(engines, fake)
        await wg.start()
        await asyncio.sleep(0.1)

        fake.push_message(user_id=ADMIN_ID, chat_id=ADMIN_ID, text="/kill_all CONFIRM")
        await _wait_for(lambda: len(crisis_events) >= 1, timeout=3.0)
        assert crisis_events[0].payload["source"] == "telegram"
        assert crisis_events[0].payload["user_id"] == ADMIN_ID

        # Bot replied with confirmation
        await _wait_for(lambda: len(fake.sent_messages) >= 1, timeout=2.0)
        assert "published" in fake.sent_messages[-1]["text"]

        await wg.stop()
        await listener.close()


@pytest.mark.asyncio
async def test_winglet_kill_all_without_token_does_not_publish(engines) -> None:
    async with _running_server():
        listener = BusClient(name="t-listen2", url=_TEST_URL)
        await listener.connect()
        crisis_events: list[MessageEnvelope] = []

        async def on_crisis(env: MessageEnvelope) -> None:
            crisis_events.append(env)

        await listener.subscribe("crisis.trigger", on_crisis)

        fake = FakeTelegramClient()
        wg = _make_winglet(engines, fake)
        await wg.start()
        await asyncio.sleep(0.1)

        fake.push_message(user_id=ADMIN_ID, chat_id=ADMIN_ID, text="/kill_all")
        await _wait_for(lambda: len(fake.sent_messages) >= 1, timeout=2.0)
        # Reply received but NO bus publish
        assert "Confirm required" in fake.sent_messages[-1]["text"]
        await asyncio.sleep(0.5)
        assert crisis_events == []

        await wg.stop()
        await listener.close()


@pytest.mark.asyncio
async def test_winglet_unauthorized_user_silently_ignored(engines) -> None:
    """Non-admin user_id → no reply, no publish, just audit log."""
    async with _running_server():
        listener = BusClient(name="t-listen3", url=_TEST_URL)
        await listener.connect()
        audit_events: list[MessageEnvelope] = []
        crisis_events: list[MessageEnvelope] = []

        async def on_audit(env: MessageEnvelope) -> None:
            audit_events.append(env)

        async def on_crisis(env: MessageEnvelope) -> None:
            crisis_events.append(env)

        await listener.subscribe("logs.audit", on_audit)
        await listener.subscribe("crisis.trigger", on_crisis)

        fake = FakeTelegramClient()
        wg = _make_winglet(engines, fake)
        await wg.start()
        await asyncio.sleep(0.1)

        # Random hostile user_id
        fake.push_message(user_id=999999, chat_id=999999, text="/kill_all CONFIRM")
        await _wait_for(lambda: len(audit_events) >= 1, timeout=3.0)
        assert audit_events[0].payload["action_type"] == "TELEGRAM_UNAUTHORIZED_MESSAGE"

        # NO reply sent + NO crisis publish
        await asyncio.sleep(0.3)
        assert fake.sent_messages == []
        assert crisis_events == []

        await wg.stop()
        await listener.close()


@pytest.mark.asyncio
async def test_winglet_unknown_command_silent_with_audit(engines) -> None:
    async with _running_server():
        listener = BusClient(name="t-listen4", url=_TEST_URL)
        await listener.connect()
        audit_events: list[MessageEnvelope] = []

        async def on_audit(env: MessageEnvelope) -> None:
            audit_events.append(env)

        await listener.subscribe("logs.audit", on_audit)

        fake = FakeTelegramClient()
        wg = _make_winglet(engines, fake)
        await wg.start()
        await asyncio.sleep(0.1)

        fake.push_message(user_id=ADMIN_ID, chat_id=ADMIN_ID, text="/wat_is_dit")
        await _wait_for(lambda: len(audit_events) >= 1, timeout=3.0)
        assert audit_events[0].payload["action_type"] == "TELEGRAM_UNKNOWN_COMMAND"
        # No reply sent
        await asyncio.sleep(0.2)
        assert fake.sent_messages == []

        await wg.stop()
        await listener.close()


@pytest.mark.asyncio
async def test_winglet_outbound_notify_send_telegram(engines) -> None:
    """notification-module publishes notify.send.telegram → bot calls send."""
    async with _running_server():
        publisher = BusClient(name="t-pub", url=_TEST_URL)
        await publisher.connect()

        fake = FakeTelegramClient()
        wg = _make_winglet(engines, fake)
        await wg.start()
        await asyncio.sleep(0.1)

        await publisher.publish(
            "notify.send.telegram",
            {"text": "*Test alert*", "parse_mode": "MarkdownV2"},
        )
        await _wait_for(lambda: len(fake.sent_messages) >= 1, timeout=2.0)
        assert fake.sent_messages[0]["chat_id"] == ADMIN_ID
        assert fake.sent_messages[0]["text"] == "*Test alert*"

        await wg.stop()
        await publisher.close()


@pytest.mark.asyncio
async def test_winglet_chat_passthrough_request_response(engines) -> None:
    """/ask → publishes claude_admin.chat.tg-<corr>; response posts back to user."""
    async with _running_server():
        # Stand-in for claude-cli-admin winglet — subscribes chat requests, echoes
        admin_client = BusClient(name="t-admin", url=_TEST_URL)
        await admin_client.connect()

        async def echo(env: MessageEnvelope) -> None:
            # Don't echo on response topics (would loop)
            if env.topic.startswith("claude_admin.chat.response."):
                return
            corr = env.topic.split(".")[-1]
            await admin_client.publish(
                f"claude_admin.chat.response.{corr}",
                {"ok": True, "response": "hello back"},
            )

        # Pattern segments must be whole-wildcards — `tg-*` would be a
        # literal segment named "tg-*". Use `**` for any-chat subscribe.
        await admin_client.subscribe("claude_admin.chat.**", echo)

        fake = FakeTelegramClient()
        wg = _make_winglet(engines, fake)
        await wg.start()
        await asyncio.sleep(0.15)

        fake.push_message(user_id=ADMIN_ID, chat_id=ADMIN_ID, text="/ask wat is de status?")
        await _wait_for(lambda: len(fake.sent_messages) >= 1, timeout=3.0)
        # The response from "claude" is forwarded to telegram
        assert "hello back" in fake.sent_messages[-1]["text"]

        await wg.stop()
        await admin_client.close()
