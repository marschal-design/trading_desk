"""Tests for the canonical bus command/response contract (bus/rpc.py)."""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import AsyncIterator

import pytest

from bus.client import BusClient, BusNotConnected
from bus.rpc import (
    ERR_NOT_CONNECTED,
    ERR_TIMEOUT,
    error_payload,
    ok_payload,
    parse_reply,
    reply_topic,
)
from bus.server import BusServer

# One port per test so a stuck reconnect can never bleed into another test.
_PORTS = {
    "call_ok": 28811,
    "no_subscriber": 28812,
    "timeout": 28813,
    "idempotent": 28814,
    "in_flight": 28815,
    "reconnect": 28816,
    "unroutable_retry": 28817,
    "event_evict": 28818,
}


def _url(port: int) -> str:
    return f"ws://127.0.0.1:{port}"


@contextlib.asynccontextmanager
async def _bus(port: int) -> AsyncIterator[str]:
    server = BusServer(host="127.0.0.1", port=port)
    await server.start()
    try:
        yield _url(port)
    finally:
        await server.stop()


async def _wait_for(predicate, timeout: float = 3.0, interval: float = 0.02) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return
        await asyncio.sleep(interval)
    raise AssertionError(f"predicate did not become true within {timeout}s")


# ---------- Pure contract helpers ----------


def test_reply_topic_is_request_plus_response() -> None:
    assert reply_topic("cred.list") == "cred.list.response"
    assert reply_topic("strategy.start_request.v2-btc.ic_demo_5") == (
        "strategy.start_request.v2-btc.ic_demo_5.response"
    )


def test_parse_reply_ok() -> None:
    parsed = parse_reply(ok_payload({"pong": 1}, correlation_id="c1"))
    assert parsed.ok is True
    assert parsed.result == {"pong": 1}
    assert parsed.applied_at is not None


def test_parse_reply_error() -> None:
    parsed = parse_reply(error_payload("denied", "crisis lock is active"))
    assert parsed.ok is False
    assert parsed.code == "denied"
    assert parsed.message == "crisis lock is active"


def test_parse_reply_legacy_shapes() -> None:
    assert parse_reply({"status": "ok", "key_names": ["a"]}).ok is True
    legacy_error = parse_reply({"status": "not_found", "message": "missing"})
    assert legacy_error.ok is False
    assert legacy_error.code == "not_found"


def test_parse_reply_unknown_payload_is_not_success() -> None:
    parsed = parse_reply({"unexpected": "shape"})
    assert parsed.ok is False
    assert parsed.code == "internal"


# ---------- Request / response over a live server ----------


@pytest.mark.asyncio
async def test_call_returns_the_handler_ack() -> None:
    async with _bus(_PORTS["call_ok"]) as url:
        handler = BusClient(name="handler", url=url)
        caller = BusClient(name="caller", url=url)
        await handler.connect()
        await caller.connect()

        async def on_ping(env) -> None:  # noqa: ANN001
            await handler.publish(
                reply_topic(env.topic),
                ok_payload({"pong": 1}, correlation_id=env.correlation_id),
                correlation_id=env.correlation_id,
            )

        try:
            await handler.subscribe("demo.ping", on_ping)
            await asyncio.sleep(0.1)

            result = await caller.call("demo.ping", {"n": 1}, timeout_s=2.0)

            assert result.ok is True
            assert result.result == {"pong": 1}
            assert result.raw["correlation_id"]
        finally:
            await caller.close()
            await handler.close()


@pytest.mark.asyncio
async def test_call_fails_fast_when_nobody_handles_the_command() -> None:
    async with _bus(_PORTS["no_subscriber"]) as url:
        caller = BusClient(name="caller", url=url)
        await caller.connect()
        try:
            started = time.monotonic()
            result = await caller.call("demo.nobody", timeout_s=5.0)
            elapsed = time.monotonic() - started

            assert result.ok is False
            assert result.code == "no_subscriber"
            assert elapsed < 1.0, "server must answer immediately, not wait for the timeout"
        finally:
            await caller.close()


@pytest.mark.asyncio
async def test_call_times_out_when_handler_never_replies() -> None:
    async with _bus(_PORTS["timeout"]) as url:
        handler = BusClient(name="handler", url=url)
        caller = BusClient(name="caller", url=url)
        await handler.connect()
        await caller.connect()

        async def ignore(env) -> None:  # noqa: ANN001
            return

        try:
            await handler.subscribe("demo.silent", ignore)
            await asyncio.sleep(0.1)

            result = await caller.call("demo.silent", timeout_s=0.3)

            assert result.ok is False
            assert result.code == ERR_TIMEOUT
        finally:
            await caller.close()
            await handler.close()


@pytest.mark.asyncio
async def test_call_without_a_connection_fails_with_not_connected() -> None:
    """No socket, no server: the caller still gets a usable answer, not an exception."""
    caller = BusClient(name="offline", url="ws://127.0.0.1:1")

    result = await caller.call("demo.ping", {"n": 1}, timeout_s=0.5)

    assert result.ok is False
    assert result.code == ERR_NOT_CONNECTED


@pytest.mark.asyncio
async def test_an_unroutable_command_is_retryable_not_stuck_in_flight() -> None:
    """No subscriber → no_subscriber; a retry must say the same, not duplicate_in_flight."""
    async with _bus(_PORTS["unroutable_retry"]) as url:
        caller = BusClient(name="retry", url=url)
        await caller.connect()
        try:
            first = await caller.call("demo.nobody", {}, timeout_s=2.0, idempotency_key="k1")
            second = await caller.call("demo.nobody", {}, timeout_s=2.0, idempotency_key="k1")

            assert first.code == "no_subscriber"
            assert second.code == "no_subscriber", second.raw
        finally:
            await caller.close()


@pytest.mark.asyncio
async def test_an_in_flight_event_cannot_evict_the_idempotent_reply() -> None:
    """The window this fixes: a handler publishes a follow-up event carrying the
    command's correlation id *before* it replies. If that event has no subscriber, the
    old code cleared the idempotency bookkeeping, the reply was never cached, and a
    retry re-executed the command.
    """
    async with _bus(_PORTS["event_evict"]) as url:
        handler = BusClient(name="handler", url=url)
        caller = BusClient(name="caller", url=url)
        await handler.connect()
        await caller.connect()
        invocations = 0

        async def on_cmd(env) -> None:  # noqa: ANN001
            nonlocal invocations
            invocations += 1
            # Progress event first (nobody subscribes to it), reply after — the same
            # ordering the platform uses for "publish the event, then acknowledge".
            await handler.publish("demo.progress", {"step": 1}, correlation_id=env.correlation_id)
            await asyncio.sleep(0.05)
            await handler.publish(
                reply_topic(env.topic),
                ok_payload({"n": invocations}, correlation_id=env.correlation_id),
                correlation_id=env.correlation_id,
            )

        try:
            await handler.subscribe("demo.work", on_cmd)
            await asyncio.sleep(0.1)

            first = await caller.call("demo.work", {}, timeout_s=2.0, idempotency_key="k1")
            assert first.ok is True
            assert invocations == 1

            retry = await caller.call("demo.work", {}, timeout_s=2.0, idempotency_key="k1")

            assert retry.ok is True
            assert retry.result == {"n": 1}
            assert invocations == 1, "the command ran twice: the window was reopened"
        finally:
            await caller.close()
            await handler.close()


@pytest.mark.asyncio
async def test_idempotency_key_replays_reply_without_re_executing() -> None:
    async with _bus(_PORTS["idempotent"]) as url:
        handler = BusClient(name="handler", url=url)
        caller = BusClient(name="caller", url=url)
        await handler.connect()
        await caller.connect()
        invocations = 0

        async def on_cmd(env) -> None:  # noqa: ANN001
            nonlocal invocations
            invocations += 1
            await handler.publish(
                reply_topic(env.topic),
                ok_payload({"invocation": invocations}, correlation_id=env.correlation_id),
                correlation_id=env.correlation_id,
            )

        try:
            await handler.subscribe("demo.cmd", on_cmd)
            await asyncio.sleep(0.1)

            first = await caller.call("demo.cmd", {}, idempotency_key="key-1")
            second = await caller.call("demo.cmd", {}, idempotency_key="key-1")

            assert invocations == 1
            assert first.ok is True
            assert second.ok is True
            assert second.result == {"invocation": 1}
            # The replay is re-stamped so the retry can still correlate it.
            assert second.raw["correlation_id"] != first.raw["correlation_id"]
        finally:
            await caller.close()
            await handler.close()


@pytest.mark.asyncio
async def test_duplicate_in_flight_command_is_rejected_not_executed_twice() -> None:
    async with _bus(_PORTS["in_flight"]) as url:
        handler = BusClient(name="handler", url=url)
        caller = BusClient(name="caller", url=url)
        await handler.connect()
        await caller.connect()
        invocations = 0

        async def on_slow(env) -> None:  # noqa: ANN001
            nonlocal invocations
            invocations += 1
            await asyncio.sleep(0.3)
            await handler.publish(
                reply_topic(env.topic),
                ok_payload({"done": True}, correlation_id=env.correlation_id),
                correlation_id=env.correlation_id,
            )

        try:
            await handler.subscribe("demo.slow", on_slow)
            await asyncio.sleep(0.1)

            first = asyncio.create_task(
                caller.call("demo.slow", {}, timeout_s=2.0, idempotency_key="key-2")
            )
            await asyncio.sleep(0.1)
            duplicate = await caller.call("demo.slow", {}, timeout_s=2.0, idempotency_key="key-2")

            assert duplicate.ok is False
            assert duplicate.code == "duplicate_in_flight"
            assert (await first).ok is True
            assert invocations == 1
        finally:
            await caller.close()
            await handler.close()


@pytest.mark.asyncio
async def test_publish_while_disconnected_raises() -> None:
    client = BusClient(name="offline", url=_url(28999))
    with pytest.raises(BusNotConnected):
        await client.publish("demo.event", {"x": 1})


@pytest.mark.asyncio
async def test_client_resubscribes_after_bus_restart() -> None:
    port = _PORTS["reconnect"]
    url = _url(port)
    server = BusServer(host="127.0.0.1", port=port)
    await server.start()

    subscriber = BusClient(
        name="subscriber", url=url, auto_reconnect=True, max_reconnect_delay_s=0.2
    )
    await subscriber.connect()
    received: list[str] = []

    async def on_event(env) -> None:  # noqa: ANN001
        received.append(env.topic)

    try:
        await subscriber.subscribe("demo.event", on_event)
        await asyncio.sleep(0.05)

        await server.stop()
        await asyncio.sleep(0.05)

        restarted = BusServer(host="127.0.0.1", port=port)
        for attempt in range(20):
            try:
                await restarted.start()
                break
            except OSError:
                if attempt == 19:
                    raise
                await asyncio.sleep(0.1)
        try:
            await _wait_for(lambda: subscriber.connected, timeout=5.0)
            await asyncio.sleep(0.2)  # let the resubscribe control frame land

            publisher = BusClient(name="publisher", url=url)
            await publisher.connect()
            try:
                await publisher.publish("demo.event", {"x": 1})
                await _wait_for(lambda: len(received) == 1, timeout=3.0)
            finally:
                await publisher.close()
        finally:
            await restarted.stop()
    finally:
        await subscriber.close()


@pytest.mark.asyncio
async def test_unanswered_command_releases_its_key_after_ttl(monkeypatch) -> None:
    """A handler that never answers must not block the key forever (audit H15)."""
    from bus import server as server_module

    monkeypatch.setattr(server_module, "IDEMPOTENCY_TTL_S", 0.6)
    async with _bus(_PORTS["in_flight"]) as url:
        handler = BusClient(name="handler", url=url)
        await handler.connect()

        seen: list[str] = []

        async def _swallow(env) -> None:  # noqa: ANN001 — deliberately never replies
            seen.append(env.correlation_id or "")

        await handler.subscribe("demo.silent", _swallow)
        caller = BusClient(name="caller", url=url)
        await caller.connect()
        try:
            first = await caller.call("demo.silent", {}, timeout_s=0.2, idempotency_key="k-ttl")
            assert first.code == "timeout"

            blocked = await caller.call("demo.silent", {}, timeout_s=0.2, idempotency_key="k-ttl")
            assert blocked.code == "duplicate_in_flight"

            await asyncio.sleep(0.7)  # let the TTL expire + pruning run
            again = await caller.call("demo.silent", {}, timeout_s=0.2, idempotency_key="k-ttl")
            # The window was released: the retry reaches the handler and times out
            # again instead of being refused for the life of the process.
            assert again.code == "timeout"
            assert len(seen) == 2
        finally:
            await caller.close()
            await handler.close()
