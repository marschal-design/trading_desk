"""Minimal async Telegram Bot API client built on httpx.

Implements only the 3 methods we need:
  - get_me        — health check, returns bot identity
  - get_updates   — long-polling, returns array of new updates
  - send_message  — outbound, MarkdownV2 by default

Why no `python-telegram-bot`? Keeps deps lean, matches our policy of
direct HTTP for narrow integrations (see news-importer FTMO client).
"""

from __future__ import annotations

import logging
from typing import Any

import httpx

from errors.taxonomy import PersistentError, TransientError

_log = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://api.telegram.org"
DEFAULT_POLL_TIMEOUT_S = 30
DEFAULT_REQUEST_TIMEOUT_S = 35  # poll_timeout + 5s margin


class TelegramApiError(PersistentError):
    """Telegram API returned ok=false or 4xx/5xx."""


class TelegramClient:
    """Async client. Caller owns lifecycle — call `aclose()` on shutdown."""

    def __init__(
        self,
        token: str,
        *,
        base_url: str = DEFAULT_BASE_URL,
        request_timeout_s: float = DEFAULT_REQUEST_TIMEOUT_S,
        http: httpx.AsyncClient | None = None,
    ) -> None:
        if not token:
            raise TelegramApiError("bot token is empty")
        self.token = token
        self.base_url = f"{base_url.rstrip('/')}/bot{token}"
        self._owns_client = http is None
        self._http = http or httpx.AsyncClient(timeout=request_timeout_s)

    async def aclose(self) -> None:
        if self._owns_client:
            await self._http.aclose()

    def _redact(self, text: str) -> str:
        """Strip the bot token out of anything that may end up in a log."""
        return text.replace(self.token, "<redacted>") if self.token else text

    # ---------- Public API ----------

    async def get_me(self) -> dict[str, Any]:
        """Returns bot identity dict (id, username, first_name, ...). Raises
        TelegramApiError if the token is invalid.
        """
        return await self._call("getMe", {})

    async def get_updates(
        self,
        *,
        offset: int | None = None,
        timeout_s: int = DEFAULT_POLL_TIMEOUT_S,
        allowed_updates: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Long-polling pull. Returns a list of update dicts (may be empty
        if the server timed out without new updates). Caller tracks offset
        as `max(u['update_id']) + 1` from the last batch.
        """
        params: dict[str, Any] = {"timeout": timeout_s}
        if offset is not None:
            params["offset"] = offset
        if allowed_updates is not None:
            params["allowed_updates"] = allowed_updates
        result = await self._call("getUpdates", params)
        return list(result) if isinstance(result, list) else []

    async def send_message(
        self,
        *,
        chat_id: int,
        text: str,
        parse_mode: str | None = "MarkdownV2",
        disable_web_page_preview: bool = True,
    ) -> dict[str, Any]:
        """Send a message to a chat. Returns the sent Message object."""
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "text": text,
            "disable_web_page_preview": disable_web_page_preview,
        }
        if parse_mode is not None:
            payload["parse_mode"] = parse_mode
        return await self._call("sendMessage", payload)

    # ---------- Internals ----------

    async def _call(self, method: str, payload: dict[str, Any]) -> Any:
        url = f"{self.base_url}/{method}"
        try:
            resp = await self._http.post(url, json=payload)
        except httpx.TimeoutException as e:
            raise TransientError(f"Telegram {method} timed out", context={"method": method}) from e
        except httpx.HTTPError as e:
            # httpx errors often embed the request URL, which contains the bot token.
            raise TransientError(
                f"Telegram {method} network error: {self._redact(str(e))}",
                context={"method": method},
            ) from e

        if resp.status_code >= 500:
            raise TransientError(
                f"Telegram {method} HTTP {resp.status_code}",
                context={"status": resp.status_code, "body": resp.text[:512]},
            )
        if resp.status_code >= 400:
            raise TelegramApiError(
                f"Telegram {method} HTTP {resp.status_code}: {resp.text[:200]}",
                context={"status": resp.status_code, "body": resp.text[:512]},
            )

        try:
            data = resp.json()
        except ValueError as e:
            raise TelegramApiError(
                f"Telegram {method} returned non-JSON body",
                context={"body": resp.text[:512]},
            ) from e

        if not data.get("ok"):
            raise TelegramApiError(
                f"Telegram {method} returned ok=false: {data.get('description', '')}",
                context={"data": data},
            )
        return data.get("result")
