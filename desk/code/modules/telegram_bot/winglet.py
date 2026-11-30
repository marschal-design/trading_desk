"""TelegramBotWinglet — bus interface + polling loop.

Per BUS_TOPICS.md:
  - SUBSCRIBES `notify.send.telegram` — outbound from notification-module
  - SUBSCRIBES `claude_admin.chat.response.tg-<corr>` — chat passthrough responses
  - SUBSCRIBES `winglet.<name>.{online,offline,heartbeat}` for /status counts
  - SUBSCRIBES `crisis.<mode>` to track crisis flag
  - PUBLISHES `crisis.kill_all` / `crisis.cleared` / `strategy.close_position_request.<n>`
    on user action commands (after dual-token confirm)
  - PUBLISHES `claude_admin.chat.<corr>` for /ask passthrough
  - PUBLISHES `logs.audit` for whitelist-rejection findings

Polling loop runs in its own asyncio task. Each update with a valid
command from the whitelisted user triggers a handler → reply → publish.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import TYPE_CHECKING

from bus.message import MessageEnvelope
from winglets.base import BaseWinglet

from .client import TelegramApiError, TelegramClient
from .commands import (
    BusAction,
    CommandContext,
    CommandRegistry,
    default_registry,
    parse_command,
)

if TYPE_CHECKING:
    from sqlalchemy.engine import Engine

_log = logging.getLogger(__name__)

DEFAULT_POLL_TIMEOUT_S = 30


class TelegramBotWinglet(BaseWinglet):
    name = "telegram-bot"

    def __init__(
        self,
        *,
        bot_token: str,
        admin_user_id: int,
        platform_engine: Engine,
        journals_engine: Engine,
        analytics_engine: Engine,
        bus_url: str = "ws://127.0.0.1:7777",
        registry: CommandRegistry | None = None,
        client: TelegramClient | None = None,
        poll_timeout_s: int = DEFAULT_POLL_TIMEOUT_S,
    ) -> None:
        super().__init__(bus_url=bus_url)
        self.admin_user_id = admin_user_id
        self.platform_engine = platform_engine
        self.journals_engine = journals_engine
        self.analytics_engine = analytics_engine
        self.registry = registry or default_registry()
        self.client = client or TelegramClient(bot_token)
        self.poll_timeout_s = poll_timeout_s
        self._owns_client = client is None

        # Cached state populated by bus subscriptions
        self._modules: dict[str, bool] = {}  # name → online?
        self._crisis_active = False
        self._bot_name: str = "(unknown)"
        self._next_offset: int | None = None
        self._poll_task: asyncio.Task | None = None
        self._chat_corr_futures: dict[str, asyncio.Future] = {}

    # ---------- Lifecycle ----------

    async def on_start(self) -> None:
        # Health check + bot identity
        try:
            me = await self.client.get_me()
            self._bot_name = me.get("username", "(no-username)")
            _log.info("Telegram bot connected as @%s", self._bot_name)
        except TelegramApiError as e:
            _log.error("Telegram getMe failed: %s", e)
            raise

        # Bus subscriptions
        await self.subscribe("notify.send.telegram")
        await self.subscribe("winglet.**")
        await self.subscribe("crisis.kill_all")
        await self.subscribe("crisis.kick_credentials")
        await self.subscribe("crisis.nuclear")
        await self.subscribe("crisis.cleared")
        await self.subscribe("claude_admin.chat.response.**")

        self._poll_task = asyncio.create_task(self._poll_loop(), name="telegram-poll")

    async def on_stop(self) -> None:
        if self._poll_task is not None:
            self._poll_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._poll_task
            self._poll_task = None
        if self._owns_client:
            await self.client.aclose()
        # Fail any in-flight chat futures
        for fut in self._chat_corr_futures.values():
            if not fut.done():
                fut.cancel()
        self._chat_corr_futures.clear()

    async def on_message(self, envelope: MessageEnvelope) -> None:
        topic = envelope.topic
        if topic == "notify.send.telegram":
            await self._handle_notify_send(envelope.payload)
        elif topic.startswith("winglet."):
            self._handle_winglet(topic)
        elif topic.startswith("crisis."):
            self._handle_crisis(topic)
        elif topic.startswith("claude_admin.chat.response."):
            self._handle_chat_response(topic, envelope.payload)

    # ---------- Bus → Telegram (outbound) ----------

    async def _handle_notify_send(self, payload: dict) -> None:
        """notification-module publishes this when severity warrants Telegram."""
        text = str(payload.get("text", "")).strip()
        if not text:
            return
        try:
            await self.client.send_message(
                chat_id=self.admin_user_id,
                text=text,
                parse_mode=payload.get("parse_mode", "MarkdownV2"),
            )
        except TelegramApiError as e:
            _log.warning("Telegram send failed: %s", e)

    # ---------- Bus state caches ----------

    def _handle_winglet(self, topic: str) -> None:
        parts = topic.split(".")
        if len(parts) < 3:
            return
        event = parts[-1]
        name = ".".join(parts[1:-1])
        if event == "online" or event == "heartbeat":
            self._modules[name] = True
        elif event == "offline":
            self._modules[name] = False

    def _handle_crisis(self, topic: str) -> None:
        if topic == "crisis.cleared":
            self._crisis_active = False
        else:
            self._crisis_active = True

    def _handle_chat_response(self, topic: str, payload: dict) -> None:
        corr = topic.split(".")[-1]
        fut = self._chat_corr_futures.pop(corr, None)
        if fut is not None and not fut.done():
            fut.set_result(payload)

    # ---------- Polling loop (Telegram → Bus) ----------

    async def _poll_loop(self) -> None:
        try:
            while True:
                try:
                    updates = await self.client.get_updates(
                        offset=self._next_offset,
                        timeout_s=self.poll_timeout_s,
                    )
                except TelegramApiError as e:
                    _log.warning("getUpdates API error: %s", e)
                    await asyncio.sleep(5.0)
                    continue
                except Exception as e:  # noqa: BLE001
                    _log.warning("getUpdates failed: %s", e)
                    await asyncio.sleep(2.0)
                    continue

                for upd in updates:
                    upd_id = upd.get("update_id")
                    try:
                        await self._dispatch_update(upd)
                    except Exception as e:  # noqa: BLE001
                        _log.warning("dispatch_update raised: %s", e)
                        # Dead-letter instead of silent loss: the offset advances
                        # below, so this update is never retried (audit M4).
                        await self._publish_dispatch_failure(upd, e)
                    finally:
                        if isinstance(upd_id, int):
                            self._next_offset = upd_id + 1
        except asyncio.CancelledError:
            raise

    async def _publish_dispatch_failure(self, update: dict, error: Exception) -> None:
        with contextlib.suppress(Exception):
            await self.publish(
                "logs.audit",
                {
                    "action_category": "system",
                    "actor": "telegram-bot",
                    "action_type": "TELEGRAM_DISPATCH_FAILED",
                    "severity": "warn",
                    "context_json": {
                        "update_id": update.get("update_id"),
                        "error": str(error)[:300],
                    },
                },
            )

    async def _dispatch_update(self, update: dict) -> None:
        msg = update.get("message") or update.get("edited_message")
        if not msg:
            return
        from_user = msg.get("from") or {}
        user_id = from_user.get("id")
        chat = msg.get("chat") or {}
        chat_id = chat.get("id")
        text = msg.get("text") or ""

        # Whitelisting
        if user_id != self.admin_user_id:
            await self._log_unauthorized(user_id, text)
            return

        parsed = parse_command(text)
        if parsed is None:
            return  # not a command — ignore

        handler = self.registry.get(parsed.command)
        if handler is None:
            # Unknown command — silent + audit-log
            await self.publish(
                "logs.audit",
                {
                    "action_category": "security",
                    "actor": "telegram-bot",
                    "action_type": "TELEGRAM_UNKNOWN_COMMAND",
                    "user_id": user_id,
                    "command": parsed.command,
                },
            )
            return

        ctx = CommandContext(
            user_id=int(user_id),
            chat_id=int(chat_id),
            bot_name=self._bot_name,
            parsed=parsed,
            platform_engine=self.platform_engine,
            journals_engine=self.journals_engine,
            analytics_engine=self.analytics_engine,
            modules_online=sum(1 for v in self._modules.values() if v),
            modules_total=max(len(self._modules), 1),
            crisis_active=self._crisis_active,
            chat_request=self._chat_request,
        )
        result = await handler(ctx)

        if result.reply is not None:
            try:
                # Always answer the ADMIN in their private chat: replying to the
                # incoming chat_id leaked balances/positions into a group if the
                # admin ever messaged the bot there (audit M5).
                await self.client.send_message(
                    chat_id=int(self.admin_user_id),
                    text=result.reply,
                )
            except TelegramApiError as e:
                _log.warning("send_message failed for %s: %s", parsed.command, e)

        if result.bus_action is not None:
            await self._publish_action(result.bus_action)

    async def _publish_action(self, action: BusAction) -> None:
        try:
            await self.publish(action.topic, dict(action.payload))
        except Exception as e:  # noqa: BLE001
            _log.warning("bus publish %s failed: %s", action.topic, e)

    async def _log_unauthorized(self, user_id, text: str) -> None:  # noqa: ANN001
        await self.publish(
            "logs.audit",
            {
                "action_category": "security",
                "actor": "telegram-bot",
                "action_type": "TELEGRAM_UNAUTHORIZED_MESSAGE",
                "user_id": user_id,
                "text_snippet": text[:80],
            },
        )

    async def _chat_request(self, correlation_id: str, payload: dict) -> dict:
        """Chat passthrough for /ask. Publishes claude_admin.chat.<corr> +
        waits for response on claude_admin.chat.response.<corr>.
        """
        prefixed = f"tg-{correlation_id}"
        fut: asyncio.Future = asyncio.get_event_loop().create_future()
        self._chat_corr_futures[prefixed] = fut
        try:
            await self.publish(f"claude_admin.chat.{prefixed}", payload)
            return await asyncio.wait_for(fut, timeout=float(payload.get("timeout_s", 60.0)))
        except TimeoutError:
            return {"ok": False, "error": "chat_timeout"}
        except Exception as e:  # noqa: BLE001 — a publish failure must not leak the future
            _log.warning("chat publish failed: %s", e)
            return {"ok": False, "error": "chat_publish_failed"}
        finally:
            self._chat_corr_futures.pop(prefixed, None)
