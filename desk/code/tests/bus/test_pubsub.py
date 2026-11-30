"""Integration tests for bus server + client. End-to-end pub/sub."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator

import pytest

from bus.client import BusClient
from bus.message import MessageEnvelope
from bus.server import BusServer

# Use a high port to avoid 7777 collision in case anything's listening
_TEST_PORT = 28777


@contextlib.asynccontextmanager
async def _running_server() -> AsyncIterator[BusServer]:
    server = BusServer(host="127.0.0.1", port=_TEST_PORT)
    await server.start()
    try:
        yield server
    finally:
        await server.stop()


async def _wait_for(predicate, timeout: float = 2.0, interval: float = 0.02) -> None:
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        if predicate():
            return
        await asyncio.sleep(interval)
    raise AssertionError(f"predicate did not become true within {timeout}s")


@pytest.mark.asyncio
async def test_basic_pub_sub_delivery() -> None:
    async with _running_server() as _:
        received: list[MessageEnvelope] = []

        async def on_msg(env: MessageEnvelope) -> None:
            received.append(env)

        publisher = BusClient(name="publisher", url=f"ws://127.0.0.1:{_TEST_PORT}")
        subscriber = BusClient(name="subscriber", url=f"ws://127.0.0.1:{_TEST_PORT}")

        await publisher.connect()
        await subscriber.connect()
        try:
            await subscriber.subscribe("logs.*", on_msg)
            # Allow subscribe control frame to register
            await asyncio.sleep(0.1)

            await publisher.publish("logs.metrics", {"x": 1})
            await _wait_for(lambda: len(received) == 1)

            assert received[0].topic == "logs.metrics"
            assert received[0].payload == {"x": 1}
            assert received[0].sender == "publisher"
        finally:
            await publisher.close()
            await subscriber.close()


@pytest.mark.asyncio
async def test_pattern_matching_filters_unsubscribed_topics() -> None:
    async with _running_server() as _:
        received: list[MessageEnvelope] = []

        async def on_msg(env: MessageEnvelope) -> None:
            received.append(env)

        pub = BusClient(name="pub", url=f"ws://127.0.0.1:{_TEST_PORT}")
        sub = BusClient(name="sub", url=f"ws://127.0.0.1:{_TEST_PORT}")
        await pub.connect()
        await sub.connect()
        try:
            await sub.subscribe("logs.*", on_msg)
            await asyncio.sleep(0.1)

            await pub.publish("logs.metrics", {"a": 1})
            await pub.publish("trade.entry", {"b": 2})  # NOT delivered
            await pub.publish("logs.events", {"c": 3})

            await _wait_for(lambda: len(received) == 2)
            topics = {e.topic for e in received}
            assert topics == {"logs.metrics", "logs.events"}
        finally:
            await pub.close()
            await sub.close()


@pytest.mark.asyncio
async def test_multi_subscriber_fanout() -> None:
    async with _running_server() as _:
        a_received: list[MessageEnvelope] = []
        b_received: list[MessageEnvelope] = []

        async def on_a(env: MessageEnvelope) -> None:
            a_received.append(env)

        async def on_b(env: MessageEnvelope) -> None:
            b_received.append(env)

        pub = BusClient(name="pub", url=f"ws://127.0.0.1:{_TEST_PORT}")
        sub_a = BusClient(name="sub_a", url=f"ws://127.0.0.1:{_TEST_PORT}")
        sub_b = BusClient(name="sub_b", url=f"ws://127.0.0.1:{_TEST_PORT}")

        await pub.connect()
        await sub_a.connect()
        await sub_b.connect()
        try:
            await sub_a.subscribe("event.*", on_a)
            await sub_b.subscribe("event.*", on_b)
            await asyncio.sleep(0.1)

            await pub.publish("event.boot", {"v": 1})

            await _wait_for(lambda: len(a_received) == 1 and len(b_received) == 1)
            assert a_received[0].payload == {"v": 1}
            assert b_received[0].payload == {"v": 1}
        finally:
            await pub.close()
            await sub_a.close()
            await sub_b.close()


@pytest.mark.asyncio
async def test_unsubscribe_stops_delivery() -> None:
    async with _running_server() as _:
        received: list[MessageEnvelope] = []

        async def on_msg(env: MessageEnvelope) -> None:
            received.append(env)

        pub = BusClient(name="pub", url=f"ws://127.0.0.1:{_TEST_PORT}")
        sub = BusClient(name="sub", url=f"ws://127.0.0.1:{_TEST_PORT}")
        await pub.connect()
        await sub.connect()
        try:
            await sub.subscribe("logs.*", on_msg)
            await asyncio.sleep(0.1)
            await pub.publish("logs.metrics", {"x": 1})
            await _wait_for(lambda: len(received) == 1)

            await sub.unsubscribe("logs.*")
            await asyncio.sleep(0.1)
            await pub.publish("logs.events", {"x": 2})
            await asyncio.sleep(0.2)
            assert len(received) == 1  # no new delivery
        finally:
            await pub.close()
            await sub.close()


@pytest.mark.asyncio
async def test_correlation_id_preserved() -> None:
    async with _running_server() as _:
        received: list[MessageEnvelope] = []

        async def on_msg(env: MessageEnvelope) -> None:
            received.append(env)

        pub = BusClient(name="pub", url=f"ws://127.0.0.1:{_TEST_PORT}")
        sub = BusClient(name="sub", url=f"ws://127.0.0.1:{_TEST_PORT}")
        await pub.connect()
        await sub.connect()
        try:
            await sub.subscribe("**", on_msg)
            await asyncio.sleep(0.1)
            await pub.publish("trade.entry", {"x": 1}, correlation_id="trade-uuid")
            await _wait_for(lambda: len(received) == 1)
            assert received[0].correlation_id == "trade-uuid"
        finally:
            await pub.close()
            await sub.close()


@pytest.mark.asyncio
async def test_a_probe_that_never_speaks_does_not_log_an_error() -> None:
    """Readiness probes connect and vanish; that must not look like a brain fault."""
    import logging
    import socket

    records: list[logging.LogRecord] = []

    class _Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    ws_log = logging.getLogger("websockets.server")
    handler = _Capture()
    ws_log.addHandler(handler)
    try:
        async with _running_server():
            for _ in range(3):
                sock = socket.create_connection(("127.0.0.1", _TEST_PORT))
                sock.close()
            await asyncio.sleep(0.4)
    finally:
        ws_log.removeHandler(handler)

    errors = [r for r in records if r.levelno >= logging.ERROR]
    assert errors == [], [r.getMessage() for r in errors]
