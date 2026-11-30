"""WebSocket bus server on localhost:7777.

Asyncio + websockets library. Topic-based pub/sub broker.

Hardening (2026-11):
- Frames are capped at ``MAX_MESSAGE_BYTES`` (incoming and outgoing).
- A command (envelope with ``correlation_id``) that matches no subscriber gets
  an immediate ``_control.unroutable`` reply to its sender, so clients fail with
  ``no_subscriber`` instead of waiting for a timeout.
- A command carrying ``idempotency_key`` is deduplicated per sender: a retry
  within ``IDEMPOTENCY_TTL_S`` gets the cached reply, not a second execution.
- Fan-out sends have a per-connection timeout so one slow/stuck consumer cannot
  stall delivery to everybody else.

Still deliberately absent: authentication (localhost-only, documented in
SECURITY.md) and a replay buffer.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Any

import websockets
from websockets.asyncio.server import ServerConnection, serve

from .message import MessageEnvelope, topic_matches
from .rpc import REPLY_SUFFIX, error_payload, is_reply_topic

_log = logging.getLogger(__name__)

MAX_MESSAGE_BYTES = 1 << 20  # 1 MiB
IDEMPOTENCY_TTL_S = 300.0
SEND_TIMEOUT_S = 5.0


class _DropAbortedHandshake(logging.Filter):
    """Silence "opening handshake failed" for clients that simply went away.

    Every readiness probe (the supervisor's `probe_port`, the cockpit, `desk status`)
    opens a TCP connection and closes it without a handshake, and `websockets` logs
    each one at ERROR with a full EOFError traceback. That is the client leaving, not
    a server fault — and it buried the real errors in the brain log. Genuine handshake
    failures (protocol violations) still surface.
    """

    _ABORT = (EOFError, ConnectionError, asyncio.IncompleteReadError)

    def filter(self, record: logging.LogRecord) -> bool:
        exc = record.exc_info[1] if record.exc_info else None
        return not isinstance(exc, self._ABORT)


def _quiet_aborted_handshakes() -> None:
    logger = logging.getLogger("websockets.server")
    if not any(isinstance(f, _DropAbortedHandshake) for f in logger.filters):
        logger.addFilter(_DropAbortedHandshake())


@dataclass
class _Subscription:
    connection: ServerConnection
    patterns: set[str] = field(default_factory=set)


class BusServer:
    """In-process bus server. One instance per platform.

    Usage:
        server = BusServer(host="127.0.0.1", port=7777)
        await server.start()
        # ...
        await server.stop()
    """

    def __init__(self, host: str = "127.0.0.1", port: int = 7777) -> None:
        self.host = host
        self.port = port
        self._subs: dict[ServerConnection, _Subscription] = {}
        self._server: Any = None  # websockets.Server when running
        self._lock = asyncio.Lock()
        # Idempotency: (sender, key) -> (reply topic, reply payload, expiry)
        self._idem_replies: dict[tuple[str, str], tuple[str, dict[str, Any], float]] = {}
        # In-flight commands: (sender, key) -> (correlation_id, deadline). The
        # deadline is what keeps a handler that never answers from blocking its
        # key forever (audit H15).
        self._inflight: dict[tuple[str, str], tuple[str, float]] = {}
        # correlation_id -> (requester sender, idempotency key, deadline)
        self._corr_idem: dict[str, tuple[str, str, float]] = {}

    async def start(self) -> None:
        # Probes connect and vanish constantly; their EOFs are not brain errors.
        _quiet_aborted_handshakes()
        self._server = await serve(
            self._handle,
            self.host,
            self.port,
            max_size=MAX_MESSAGE_BYTES,
            max_queue=32,
            ping_interval=20,
            ping_timeout=20,
        )
        _log.info("BusServer listening on %s:%d", self.host, self.port)

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
            _log.info("BusServer stopped")

    @property
    def address(self) -> str:
        return f"ws://{self.host}:{self.port}"

    @property
    def subscription_count(self) -> int:
        return len(self._subs)

    async def _handle(self, connection: ServerConnection) -> None:
        sub = _Subscription(connection=connection)
        async with self._lock:
            self._subs[connection] = sub
        try:
            async for raw in connection:
                if not isinstance(raw, str):
                    # Bus speaks JSON only; binary frames are protocol violations
                    continue
                await self._on_frame(sub, raw)
        except (websockets.exceptions.ConnectionClosed, EOFError, ConnectionResetError):
            pass
        finally:
            async with self._lock:
                self._subs.pop(connection, None)

    async def _on_frame(self, sub: _Subscription, raw: str) -> None:
        """Parse incoming control frames (subscribe/unsubscribe) or publishes."""
        if len(raw) > MAX_MESSAGE_BYTES:
            _log.warning(
                "BusServer dropped oversized frame (%d bytes) from %s",
                len(raw),
                sub.connection.remote_address,
            )
            return
        try:
            envelope = MessageEnvelope.from_json(raw)
        except Exception as e:
            _log.warning("BusServer received malformed frame: %s", e)
            return

        if envelope.topic == "_control.subscribe":
            patterns = envelope.payload.get("patterns", [])
            if not isinstance(patterns, list):
                _log.warning("BusServer ignored non-list subscribe payload")
                return
            for p in patterns:
                if isinstance(p, str) and p:
                    sub.patterns.add(p)
            return

        if envelope.topic == "_control.unsubscribe":
            patterns = envelope.payload.get("patterns", [])
            if not isinstance(patterns, list):
                _log.warning("BusServer ignored non-list unsubscribe payload")
                return
            for p in patterns:
                if isinstance(p, str):
                    sub.patterns.discard(p)
            return

        # A reply closes the idempotency window: remember what the requester got.
        if is_reply_topic(envelope.topic) and envelope.correlation_id:
            self._cache_idempotent_reply(envelope)

        # Deduplicate retried commands before they reach a handler.
        if await self._is_duplicate_command(sub, envelope):
            return

        # Publication — fan out to matching subscribers
        await self._fanout(envelope, sub)

    def _cache_idempotent_reply(self, envelope: MessageEnvelope) -> None:
        correlation_id = envelope.correlation_id
        if not correlation_id:
            return
        pending = self._corr_idem.pop(correlation_id, None)
        if pending is None:
            return
        sender, key = pending[0], pending[1]
        self._inflight.pop((sender, key), None)
        self._idem_replies[(sender, key)] = (
            envelope.topic,
            dict(envelope.payload),
            time.monotonic() + IDEMPOTENCY_TTL_S,
        )
        self._prune_idempotency()

    async def _is_duplicate_command(self, sub: _Subscription, envelope: MessageEnvelope) -> bool:
        """True when the frame was answered here and must not be fanned out."""
        key = envelope.idempotency_key
        if not key or not envelope.correlation_id or is_reply_topic(envelope.topic):
            return False

        sender = envelope.sender
        self._prune_idempotency()
        cached = self._idem_replies.get((sender, key))
        if cached is not None:
            reply_topic, payload, _ = cached
            # Re-stamp the cached result with the retry's correlation id so the
            # caller can match it; the application itself is NOT repeated.
            replay = dict(payload)
            replay["correlation_id"] = envelope.correlation_id
            frame = MessageEnvelope(
                topic=reply_topic,
                sender="bus-server",
                payload=replay,
                correlation_id=envelope.correlation_id,
            )
            await self._safe_send(sub.connection, frame.to_json())
            _log.info("BusServer replayed idempotent reply for %s/%s", sender, key)
            return True

        if (sender, key) in self._inflight:
            await self._reply_error(
                sub,
                envelope,
                "duplicate_in_flight",
                f"command {envelope.topic!r} with the same idempotency key is still running",
            )
            return True

        deadline = time.monotonic() + IDEMPOTENCY_TTL_S
        self._inflight[(sender, key)] = (envelope.correlation_id, deadline)
        self._corr_idem[envelope.correlation_id] = (sender, key, deadline)
        return False

    def _prune_idempotency(self) -> None:
        now = time.monotonic()
        expired = [k for k, (_, _, expiry) in self._idem_replies.items() if expiry <= now]
        for k in expired:
            self._idem_replies.pop(k, None)
        # An unanswered command must not block its key forever, and must not leak
        # (audit H15): release both halves once the deadline passes.
        stale = [k for k, (_, deadline) in self._inflight.items() if deadline <= now]
        for k in stale:
            self._inflight.pop(k, None)
        stale_corr = [cid for cid, (_, _, deadline) in self._corr_idem.items() if deadline <= now]
        for cid in stale_corr:
            self._corr_idem.pop(cid, None)

    async def _fanout(self, envelope: MessageEnvelope, sender: _Subscription) -> None:
        raw = envelope.to_json()
        async with self._lock:
            targets = [
                s.connection
                for s in self._subs.values()
                if any(topic_matches(p, envelope.topic) for p in s.patterns)
            ]
        if not targets:
            # A command nobody handles must fail fast, not time out.
            if envelope.correlation_id:
                self._release_idempotency_window(envelope)
                await self._reply_error(
                    sender,
                    envelope,
                    "no_subscriber",
                    f"no subscriber for {envelope.topic!r}",
                )
            return  # events with no listener are allowed to be dropped
        # Send outside the lock to avoid blocking new connects
        await asyncio.gather(
            *(self._safe_send(c, raw) for c in targets),
            return_exceptions=True,
        )

    def _release_idempotency_window(self, envelope: MessageEnvelope) -> None:
        """Close the window ONLY for the command that opened it.

        Winglets publish follow-up events carrying the command's correlation id (e.g.
        `strategy.spawn_completed.<id>` with the spawn's `correlation_id`). Releasing
        the cache on any frame with that id would let a retry re-execute an
        already-answered command. Both halves have to be released together, otherwise
        an unroutable command would answer `duplicate_in_flight` forever after.
        """
        correlation_id = envelope.correlation_id
        if not correlation_id:
            return
        pending = self._corr_idem.get(correlation_id)
        if (
            pending is None
            or pending[0] != envelope.sender
            or pending[1] != envelope.idempotency_key
        ):
            return
        self._corr_idem.pop(correlation_id, None)
        self._inflight.pop((pending[0], pending[1]), None)

    async def _reply_error(
        self,
        sender: _Subscription,
        request: MessageEnvelope,
        code: str,
        message: str,
    ) -> None:
        """Answer a command that never reached a handler (or was deduplicated)."""
        frame = MessageEnvelope(
            topic=f"{request.topic}{REPLY_SUFFIX}",
            sender="bus-server",
            payload=error_payload(code, message, detail={"request_topic": request.topic}),
            correlation_id=request.correlation_id,
        )
        await self._safe_send(sender.connection, frame.to_json())

    async def _safe_send(self, connection: ServerConnection, raw: str) -> None:
        try:
            await asyncio.wait_for(connection.send(raw), timeout=SEND_TIMEOUT_S)
        except websockets.exceptions.ConnectionClosed:
            pass
        except TimeoutError:
            _log.warning(
                "BusServer send timed out after %.1fs to %s — dropping frame",
                SEND_TIMEOUT_S,
                connection.remote_address,
            )
        except Exception as e:
            _log.warning("BusServer send failed: %s", e)
