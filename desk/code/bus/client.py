"""WebSocket bus client. Used by every winglet to publish + subscribe.

Reliability contract (see ``bus/rpc.py`` for the wire format):

- ``publish`` fails loudly (``BusNotConnected``) instead of silently dropping.
- The reader reconnects with backoff and resubscribes every pattern, so a
  transient bus restart does not leave a winglet deaf.
- ``call`` is the one request/response helper: it subscribes to the reply
  topic, waits with a timeout, and returns a typed ``CommandResult``. A command
  with no handler fails fast (``no_subscriber``) instead of timing out.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import random
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

import websockets
from websockets.asyncio.client import ClientConnection, connect
from websockets.protocol import State

from .message import MessageEnvelope
from .rpc import (
    ERR_BUS_CLOSED,
    ERR_NO_SUBSCRIBER,
    ERR_NOT_CONNECTED,
    ERR_TIMEOUT,
    CommandResult,
    error_body,
    error_payload,
    parse_reply,
    reply_topic,
)

_log = logging.getLogger(__name__)

# Hard cap on a single frame. Keeps a runaway publisher from ballooning every
# subscriber's memory. Matches the server's limit.
MAX_MESSAGE_BYTES = 1 << 20  # 1 MiB


# Type alias for subscriber callbacks
MessageHandler = Callable[[MessageEnvelope], Awaitable[None]]


class BusNotConnected(RuntimeError):
    """Raised when publishing on a socket that is not open."""


class BusClient:
    """A single winglet's bus connection.

    Usage:
        client = BusClient(name="logging-module", url="ws://127.0.0.1:7777")
        await client.connect()
        await client.subscribe("trade.*", on_trade_event)
        await client.publish("logs.metrics", {"events_per_sec": 12})
        # ...
        await client.close()
    """

    def __init__(
        self,
        name: str,
        url: str = "ws://127.0.0.1:7777",
        *,
        auto_reconnect: bool = True,
        max_reconnect_delay_s: float = 10.0,
    ) -> None:
        self.name = name
        self.url = url
        self.auto_reconnect = auto_reconnect
        self.max_reconnect_delay_s = max_reconnect_delay_s
        self._ws: ClientConnection | None = None
        self._handlers: list[tuple[str, MessageHandler]] = []
        self._patterns: dict[str, int] = {}  # pattern -> subscriber refcount
        self._pending: dict[str, tuple[str, asyncio.Future[dict[str, Any]]]] = {}
        self._reader_task: asyncio.Task[None] | None = None
        self._closed = asyncio.Event()

    # ---------- Connection lifecycle ----------

    async def connect(self) -> None:
        """Open the connection. Raises on failure (callers own first-connect policy)."""
        self._closed.clear()
        self._ws = await self._open_socket()
        if self._reader_task is None or self._reader_task.done():
            self._reader_task = asyncio.create_task(self._reader_loop())
        if self._patterns:
            await self._resubscribe()

    async def close(self) -> None:
        self._closed.set()
        ws = self._ws
        self._ws = None
        if ws is not None:
            with contextlib.suppress(Exception):
                await ws.close()
        for _, fut in list(self._pending.values()):
            if not fut.done():
                fut.set_result(error_payload(ERR_BUS_CLOSED, "bus client closed"))
        self._pending.clear()
        if self._reader_task is not None:
            self._reader_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._reader_task
            self._reader_task = None

    @property
    def connected(self) -> bool:
        return self._ws is not None and self._ws.state is State.OPEN

    async def _open_socket(self) -> ClientConnection:
        return await connect(
            self.url,
            max_size=MAX_MESSAGE_BYTES,
            ping_interval=20,
            ping_timeout=20,
        )

    async def publish(
        self,
        topic: str,
        payload: dict[str, Any],
        *,
        correlation_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> None:
        await self._send(
            MessageEnvelope(
                topic=topic,
                sender=self.name,
                payload=payload,
                correlation_id=correlation_id,
                idempotency_key=idempotency_key,
            )
        )

    async def subscribe(self, pattern: str, handler: MessageHandler) -> None:
        if not self.connected:
            raise BusNotConnected(f"{self.name}: subscribe before connect")
        self._handlers.append((pattern, handler))
        await self._subscribe_counted(pattern)

    async def unsubscribe(self, pattern: str) -> None:
        self._handlers = [(p, h) for (p, h) in self._handlers if p != pattern]
        if self._patterns.pop(pattern, None) is not None:
            await self._send_control("unsubscribe", [pattern])

    # ---------- Request / response ----------

    async def call(
        self,
        topic: str,
        payload: dict[str, Any] | None = None,
        *,
        timeout_s: float = 5.0,
        idempotency_key: str | None = None,
        reply: str | None = None,
    ) -> CommandResult:
        """Send a command and wait for its canonical ``<topic>.response`` reply.

        Never raises for transport/timeout problems — the failure is encoded in
        ``CommandResult`` so callers (and the UI) always have something to show.
        """
        if not self.connected:
            return CommandResult(
                ok=False,
                error=error_body(ERR_NOT_CONNECTED, f"{self.name} is not connected to the bus"),
            )

        reply_topic_ = reply or reply_topic(topic)
        correlation_id = str(uuid.uuid4())
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()

        await self._subscribe_counted(reply_topic_)
        self._pending[correlation_id] = (reply_topic_, fut)
        try:
            await self.publish(
                topic,
                payload or {},
                correlation_id=correlation_id,
                idempotency_key=idempotency_key,
            )
            raw = await asyncio.wait_for(fut, timeout=timeout_s)
        except TimeoutError:
            return CommandResult(
                ok=False,
                error=error_body(
                    ERR_TIMEOUT,
                    f"no reply on {reply_topic_} within {timeout_s}s",
                ),
            )
        except BusNotConnected as exc:
            return CommandResult(ok=False, error=error_body(ERR_NOT_CONNECTED, str(exc)))
        finally:
            self._pending.pop(correlation_id, None)
            with contextlib.suppress(Exception):
                await self._unsubscribe_counted(reply_topic_)

        return parse_reply(raw)

    # ---------- Internals ----------

    async def _send(self, envelope: MessageEnvelope) -> None:
        ws = self._ws
        if ws is None or ws.state is not State.OPEN:
            raise BusNotConnected(f"{self.name}: not connected (topic={envelope.topic})")
        raw = envelope.to_json()
        if len(raw) > MAX_MESSAGE_BYTES:
            raise ValueError(
                f"refusing to publish {len(raw)}-byte frame on {envelope.topic} "
                f"(limit {MAX_MESSAGE_BYTES})"
            )
        await ws.send(raw)

    async def _send_control(self, kind: str, patterns: list[str]) -> None:
        ws = self._ws
        if ws is None or ws.state is not State.OPEN:
            return
        await ws.send(
            MessageEnvelope(
                topic=f"_control.{kind}",
                sender=self.name,
                payload={"patterns": patterns},
            ).to_json()
        )

    async def _subscribe_counted(self, pattern: str) -> None:
        count = self._patterns.get(pattern, 0)
        self._patterns[pattern] = count + 1
        if count == 0:
            await self._send_control("subscribe", [pattern])

    async def _unsubscribe_counted(self, pattern: str) -> None:
        count = self._patterns.get(pattern, 0)
        if count <= 1:
            self._patterns.pop(pattern, None)
            await self._send_control("unsubscribe", [pattern])
        else:
            self._patterns[pattern] = count - 1

    async def _resubscribe(self) -> None:
        if self._patterns:
            await self._send_control("subscribe", list(self._patterns))

    async def _reader_loop(self) -> None:
        while True:
            ws = self._ws
            if ws is None:
                return
            try:
                async for raw in ws:
                    if isinstance(raw, str):
                        await self._dispatch(raw)
                # A clean close ends the iterator.
                if self._closed.is_set() or not self.auto_reconnect:
                    return
                _log.warning("%s: bus connection closed; reconnecting", self.name)
                if not await self._reconnect_loop():
                    return
            except asyncio.CancelledError:
                raise
            except (websockets.exceptions.ConnectionClosed, OSError) as exc:
                if self._closed.is_set() or not self.auto_reconnect:
                    return
                _log.warning("%s: bus connection lost (%s); reconnecting", self.name, exc)
                if not await self._reconnect_loop():
                    return
            except Exception as exc:  # noqa: BLE001 — never let the reader die
                _log.warning("%s: reader error: %s", self.name, exc)
                if self._closed.is_set():
                    return

    async def _reconnect_loop(self) -> bool:
        """Retry until connected or closed. Returns True when reconnected."""
        attempt = 0
        while not self._closed.is_set():
            attempt += 1
            delay = min(self.max_reconnect_delay_s, 0.5 * (2 ** min(attempt - 1, 5)))
            delay += random.uniform(0.0, delay * 0.2)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._closed.wait(), timeout=delay)
            if self._closed.is_set():
                return False
            try:
                self._ws = await self._open_socket()
            except Exception as exc:  # noqa: BLE001 — keep retrying
                _log.warning("%s: reconnect attempt %d failed: %s", self.name, attempt, exc)
                continue
            await self._resubscribe()
            _log.info("%s: reconnected to %s (attempt %d)", self.name, self.url, attempt)
            return True
        return False

    async def _dispatch(self, raw: str) -> None:
        try:
            envelope = MessageEnvelope.from_json(raw)
        except Exception as exc:  # noqa: BLE001 — malformed frames are not fatal
            _log.warning("BusClient malformed frame: %s", exc)
            return

        if envelope.topic == "_control.unroutable":
            self._resolve_unroutable(envelope.payload)
            return

        # Resolve a pending command before handing the message to subscribers:
        # a reply is addressed, not broadcast.
        correlation_id = envelope.correlation_id
        if correlation_id:
            pending = self._pending.get(correlation_id)
            if pending is not None and envelope.topic == pending[0]:
                if not pending[1].done():
                    pending[1].set_result(envelope.payload)
                return

        # Dispatch to all matching handlers (sequentially: ordering per
        # connection is a platform guarantee the candle path relies on).
        from .message import topic_matches  # local to avoid cycle on cold import

        for pattern, handler in self._handlers:
            if topic_matches(pattern, envelope.topic):
                try:
                    await handler(envelope)
                except Exception as exc:  # noqa: BLE001 — observability
                    _log.warning("Handler raised: %s", exc)

    def _resolve_unroutable(self, payload: dict[str, Any]) -> None:
        correlation_id = payload.get("correlation_id")
        if not isinstance(correlation_id, str):
            return
        pending = self._pending.get(correlation_id)
        if pending is None or pending[1].done():
            return
        pending[1].set_result(
            error_payload(
                ERR_NO_SUBSCRIBER,
                f"no subscriber for {payload.get('topic')!r}",
                detail={"request_topic": payload.get("topic")},
            )
        )

    def _debug_state(self) -> dict[str, Any]:
        return {
            "connected": self.connected,
            "patterns": dict(self._patterns),
            "pending": list(self._pending),
            "handlers": len(self._handlers),
        }


__all__ = ["BusClient", "BusNotConnected", "MAX_MESSAGE_BYTES", "MessageHandler"]
