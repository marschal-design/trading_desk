"""TelegramClient tests with httpx MockTransport."""

from __future__ import annotations

import json

import httpx
import pytest

from modules.telegram_bot import TelegramApiError, TelegramClient


def _make_client(handler) -> TelegramClient:
    """Build TelegramClient against an in-memory MockTransport."""
    transport = httpx.MockTransport(handler)
    http = httpx.AsyncClient(transport=transport, timeout=5.0)
    return TelegramClient("fake_token", http=http)


@pytest.mark.asyncio
async def test_get_me_success() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/botfake_token/getMe"
        return httpx.Response(
            200,
            json={
                "ok": True,
                "result": {"id": 123, "username": "test_bot", "first_name": "Test"},
            },
        )

    client = _make_client(handler)
    me = await client.get_me()
    assert me["username"] == "test_bot"
    await client.aclose()


@pytest.mark.asyncio
async def test_get_me_returns_api_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            401,
            text=json.dumps({"ok": False, "error_code": 401, "description": "Unauthorized"}),
        )

    client = _make_client(handler)
    with pytest.raises(TelegramApiError):
        await client.get_me()
    await client.aclose()


@pytest.mark.asyncio
async def test_get_updates_returns_list() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode())
        assert body["timeout"] == 30
        assert body["offset"] == 42
        return httpx.Response(
            200,
            json={
                "ok": True,
                "result": [
                    {"update_id": 42, "message": {"text": "/status"}},
                    {"update_id": 43, "message": {"text": "/help"}},
                ],
            },
        )

    client = _make_client(handler)
    updates = await client.get_updates(offset=42, timeout_s=30)
    assert len(updates) == 2
    assert updates[1]["update_id"] == 43
    await client.aclose()


@pytest.mark.asyncio
async def test_send_message_posts_payload() -> None:
    received: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode())
        received.append(body)
        return httpx.Response(
            200,
            json={"ok": True, "result": {"message_id": 1, "text": body["text"]}},
        )

    client = _make_client(handler)
    await client.send_message(chat_id=42, text="*hello*")
    assert received[0]["chat_id"] == 42
    assert received[0]["text"] == "*hello*"
    assert received[0]["parse_mode"] == "MarkdownV2"
    await client.aclose()


@pytest.mark.asyncio
async def test_empty_token_rejected() -> None:
    with pytest.raises(TelegramApiError):
        TelegramClient("")


@pytest.mark.asyncio
async def test_ok_false_raises() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"ok": False, "description": "bad chat id"},
        )

    client = _make_client(handler)
    with pytest.raises(TelegramApiError):
        await client.send_message(chat_id=1, text="x")
    await client.aclose()
