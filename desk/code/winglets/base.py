"""BaseWinglet — lifecycle + bus + heartbeat scaffold for every module.

Subclass + implement:
  - async def on_start(self) -> None
  - async def on_stop(self) -> None

Optionally:
  - async def on_message(self, envelope: MessageEnvelope) -> None
    (default no-op; subclass calls self.subscribe() to add patterns)

The winglet:
  - connects to the bus on start()
  - publishes a `winglet.<name>.online` message
  - publishes `winglet.<name>.heartbeat` every heartbeat_interval_s
  - publishes `winglet.<name>.offline` on stop()
  - catches all unexpected exceptions at the boundary and wraps them
    as ProgrammingBug (logged + alerted, never silently swallowed)

State machine:
  starting → running → stopping → stopped
  (or → error if start fails; or → crashed if uncaught exception)
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Callable
from enum import StrEnum
from typing import Any

from bus.client import BusClient
from bus.message import MessageEnvelope
from bus.rpc import (
    ERR_BAD_REQUEST,
    ERR_INTERNAL,
    CommandRejected,
    error_payload,
    is_reply_topic,
    ok_payload,
    reply_topic,
)
from errors.taxonomy import ProgrammingBug

_log = logging.getLogger(__name__)


def require_int(value: object, field: str) -> int:
    """Coerce a command-payload field to int, or reject the command."""
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        raise CommandRejected(
            ERR_BAD_REQUEST, f"{field} must be an integer, got {value!r}"
        ) from None


def require_float(value: object, field: str) -> float:
    """Coerce a command-payload field to float, or reject the command."""
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        raise CommandRejected(ERR_BAD_REQUEST, f"{field} must be a number, got {value!r}") from None


def with_instance_id(envelope: MessageEnvelope, prefix: str) -> dict[str, Any]:
    """Payload for a per-instance command topic.

    The instance id is authoritative in the topic (`<prefix><instance_id>`); the
    payload copy is optional sugar. Filling it in means an operator command can
    never be rejected because the caller forgot the field.
    """
    payload = dict(envelope.payload)
    if not payload.get("instance_id"):
        payload["instance_id"] = envelope.topic[len(prefix) :]
    return payload


class WingletState(StrEnum):
    INIT = "init"
    STARTING = "starting"
    RUNNING = "running"
    STOPPING = "stopping"
    STOPPED = "stopped"
    ERROR = "error"
    CRASHED = "crashed"


class BaseWinglet:
    """Base class for every platform-module winglet.

    Subclass overrides on_start / on_stop / on_message. Lifecycle is
    managed here; subclass code shouldn't touch state directly.
    """

    name: str  # subclass must set, e.g. "logging-module"
    heartbeat_interval_s: float = 5.0
    # In-process restart is opt-in: only winglets whose on_restart() is safe
    # (no duplicate subscriptions, no half-open resources) should set this.
    supports_restart: bool = False

    def __init__(self, *, bus_url: str = "ws://127.0.0.1:7777") -> None:
        if not getattr(self, "name", None):
            raise ProgrammingBug(f"{type(self).__name__} must set class attribute `name`")
        self.bus_url = bus_url
        self.bus: BusClient = BusClient(name=self.name, url=bus_url)
        self.state: WingletState = WingletState.INIT
        self._stop_event: asyncio.Event = asyncio.Event()
        self._heartbeat_task: asyncio.Task | None = None  # type: ignore[type-arg]

    # ----- Lifecycle hooks (subclass overrides) -----

    async def on_start(self) -> None:
        """Subclass-specific startup. Connect to dbs, subscribe to topics, etc."""

    async def on_stop(self) -> None:
        """Subclass-specific cleanup. Close dbs, flush buffers, etc."""

    async def on_message(self, envelope: MessageEnvelope) -> None:
        """Default no-op. Override to handle subscribed messages."""

    async def on_restart(self) -> None:
        """Optional in-process restart hook (only used when supports_restart=True).

        Implementations must be idempotent: stop any loop, drop caches, and
        return ready-to-serve. Do NOT re-subscribe — the bus already routes to
        the existing handler.
        """

    # ----- Public lifecycle API -----

    async def start(self) -> None:
        """Connect to bus, run on_start, begin heartbeat loop. Returns
        once running; the winglet stays up until stop() or run_forever()
        unblocks.
        """
        if self.state is not WingletState.INIT:
            raise ProgrammingBug(
                f"start() called in state {self.state}",
                context={"winglet": self.name},
            )
        self.state = WingletState.STARTING
        try:
            await self.bus.connect()
            # Management-tab control channel: a dedicated handler so subclasses
            # never have to think about it.
            await self.bus.subscribe(f"winglet.{self.name}.restart", self._handle_restart_command)
            await self.on_start()
            await self._publish_lifecycle("online")
            self._heartbeat_task = asyncio.create_task(
                self._heartbeat_loop(),
                name=f"{self.name}-heartbeat",
            )
            self.state = WingletState.RUNNING
        except Exception as e:
            self.state = WingletState.ERROR
            with contextlib.suppress(Exception):
                await self.bus.close()
            if isinstance(e, ProgrammingBug):
                raise
            raise ProgrammingBug.wrap(e, context={"winglet": self.name, "phase": "start"}) from e

    async def stop(self) -> None:
        """Graceful shutdown. Idempotent."""
        if self.state in (WingletState.STOPPED, WingletState.STOPPING):
            return
        self.state = WingletState.STOPPING
        self._stop_event.set()

        if self._heartbeat_task is not None:
            self._heartbeat_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._heartbeat_task
            self._heartbeat_task = None

        with contextlib.suppress(Exception):
            await self._publish_lifecycle("offline")

        try:
            await self.on_stop()
        except Exception as e:  # noqa: BLE001 — observability
            _log.warning("on_stop raised: %s", e)

        with contextlib.suppress(Exception):
            await self.bus.close()

        self.state = WingletState.STOPPED

    async def run_forever(self) -> None:
        """Block until stop() is called or stop_event triggered externally."""
        await self._stop_event.wait()

    # ----- Subscribe helper (proxies to bus client) -----

    async def subscribe(self, pattern: str) -> None:
        """Subscribe to a topic pattern; messages route to self.on_message."""
        await self.bus.subscribe(pattern, self._handle_message)

    async def publish(
        self,
        topic: str,
        payload: dict[str, Any],
        *,
        correlation_id: str | None = None,
    ) -> None:
        await self.bus.publish(topic, payload, correlation_id=correlation_id)

    async def audit_command(
        self,
        envelope: MessageEnvelope,
        action_type: str,
        *,
        severity: str = "info",
        target: str | None = None,
        context: dict[str, Any] | None = None,
    ) -> None:
        """Write one audit line for a bus command (actor = the envelope sender)."""
        await self.publish(
            "logs.audit",
            {
                "action_category": "command",
                "action_type": action_type,
                "severity": severity,
                "actor": envelope.sender,
                "target": target,
                "context_json": {
                    "topic": envelope.topic,
                    "correlation_id": envelope.correlation_id,
                    **(context or {}),
                },
            },
            correlation_id=envelope.correlation_id,
        )

    async def reply_command(
        self,
        envelope: MessageEnvelope | None,
        *,
        ok: bool,
        result: object = None,
        code: str | None = None,
        message: str | None = None,
        detail: object = None,
    ) -> None:
        """Send the canonical `<topic>.response` reply (no-op without an envelope)."""
        if envelope is None:
            return
        cid = envelope.correlation_id
        payload = (
            ok_payload(result, correlation_id=cid)
            if ok
            else error_payload(
                code or ERR_INTERNAL,
                message or "command failed",
                detail=detail,
                correlation_id=cid,
            )
        )
        await self.publish(reply_topic(envelope.topic), payload, correlation_id=cid)

    async def run_command(
        self,
        envelope: MessageEnvelope,
        handler: Callable[[], Any],
    ) -> None:
        """Run a command body and answer the caller — always.

        The handler returns a JSON-able result, or raises ``CommandRejected`` to
        answer with a specific error. Anything else becomes ``internal``. This is
        what makes a UI button able to report what actually happened.
        """
        try:
            result = handler()
            if asyncio.iscoroutine(result):
                result = await result
        except CommandRejected as rejected:
            await self.reply_command(
                envelope,
                ok=False,
                code=rejected.code,
                message=rejected.message,
                detail=rejected.detail,
            )
            return
        except Exception as e:  # noqa: BLE001 — the caller must hear about this
            _log.warning("%s: command %s failed: %s", self.name, envelope.topic, e)
            await self.reply_command(envelope, ok=False, code=ERR_INTERNAL, message=str(e))
            return
        await self.reply_command(envelope, ok=True, result=result)

    # ----- Internals -----

    async def _handle_restart_command(self, envelope: MessageEnvelope) -> None:
        """Answer `winglet.<name>.restart` honestly.

        In-process restart is only safe for winglets that opt in via
        `supports_restart`; for everything else a silent no-op is worse than a
        clear answer, so we reply with the reason and the action to take.
        """
        cid = envelope.correlation_id
        reply_to = reply_topic(envelope.topic)
        if not self.supports_restart:
            await self.publish(
                reply_to,
                error_payload(
                    ERR_BAD_REQUEST,
                    f"{self.name} cannot be restarted in-process; restart the brain "
                    "(Management -> (Re)start bus)",
                    correlation_id=cid,
                ),
                correlation_id=cid,
            )
            return
        try:
            await self.on_restart()
        except Exception as e:  # noqa: BLE001 — the caller must hear about this
            _log.warning("on_restart for %s failed: %s", self.name, e)
            await self.publish(
                reply_to,
                error_payload(ERR_INTERNAL, str(e), correlation_id=cid),
                correlation_id=cid,
            )
            return
        await self.publish(
            reply_to, ok_payload({"restarted": True}, correlation_id=cid), correlation_id=cid
        )
        await self.audit_command(envelope, f"{self.name.upper().replace('-', '_')}_RESTARTED")

    async def _handle_message(self, envelope: MessageEnvelope) -> None:
        """Dispatch incoming message to subclass with boundary error catch."""
        if is_reply_topic(envelope.topic):
            # A command reply. Callers wait for these through BusClient.call();
            # dispatching one to on_message would let a `topic.**` subscription
            # treat its own reply as a new command and answer it forever.
            return
        try:
            await self.on_message(envelope)
        except Exception as e:
            wrapped = (
                e
                if isinstance(e, ProgrammingBug)
                else ProgrammingBug.wrap(e, context={"winglet": self.name, "topic": envelope.topic})
            )
            _log.warning("Winglet %s message handler error: %s", self.name, wrapped)
            # Don't re-raise — observability tier; bus stays up

    async def _heartbeat_loop(self) -> None:
        try:
            while not self._stop_event.is_set():
                try:
                    await self.publish(
                        f"winglet.{self.name}.heartbeat",
                        {"state": self.state.value},
                    )
                except Exception as e:  # noqa: BLE001
                    _log.warning("Heartbeat publish failed: %s", e)
                # Sleep, but wake immediately on stop
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(
                        self._stop_event.wait(),
                        timeout=self.heartbeat_interval_s,
                    )
        except asyncio.CancelledError:
            raise

    async def _publish_lifecycle(self, event: str) -> None:
        await self.publish(
            f"winglet.{self.name}.{event}",
            {"state": self.state.value, "name": self.name},
        )
