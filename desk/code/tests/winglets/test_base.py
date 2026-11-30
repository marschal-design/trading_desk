"""Tests for winglets.base — BaseWinglet lifecycle, heartbeat, error catch."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator

import pytest

from bus.client import BusClient
from bus.message import MessageEnvelope
from bus.server import BusServer
from errors.taxonomy import ProgrammingBug
from winglets.base import BaseWinglet, WingletState

_TEST_PORT = 28778
_TEST_URL = f"ws://127.0.0.1:{_TEST_PORT}"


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


# ---------- minimal subclass for tests ----------


class _NullWinglet(BaseWinglet):
    name = "null-winglet"
    heartbeat_interval_s = 0.1  # fast for tests

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self.start_called = False
        self.stop_called = False
        self.received: list[MessageEnvelope] = []

    async def on_start(self) -> None:
        self.start_called = True

    async def on_stop(self) -> None:
        self.stop_called = True

    async def on_message(self, envelope: MessageEnvelope) -> None:
        self.received.append(envelope)


class _RaisingWinglet(BaseWinglet):
    name = "raising-winglet"
    heartbeat_interval_s = 0.1

    async def on_start(self) -> None:
        raise RuntimeError("boom on start")


class _MessageRaisingWinglet(BaseWinglet):
    name = "msg-raising-winglet"
    heartbeat_interval_s = 0.1

    async def on_message(self, envelope: MessageEnvelope) -> None:
        raise RuntimeError("handler boom")


# ---------- tests ----------


class TestBaseWingletLifecycle:
    @pytest.mark.asyncio
    async def test_state_transitions(self) -> None:
        async with _running_server() as _:
            w = _NullWinglet(bus_url=_TEST_URL)
            assert w.state is WingletState.INIT

            await w.start()
            assert w.state is WingletState.RUNNING
            assert w.start_called is True

            await w.stop()
            assert w.state is WingletState.STOPPED
            assert w.stop_called is True

    @pytest.mark.asyncio
    async def test_double_start_raises(self) -> None:
        async with _running_server() as _:
            w = _NullWinglet(bus_url=_TEST_URL)
            await w.start()
            try:
                with pytest.raises(ProgrammingBug):
                    await w.start()
            finally:
                await w.stop()

    @pytest.mark.asyncio
    async def test_stop_idempotent(self) -> None:
        async with _running_server() as _:
            w = _NullWinglet(bus_url=_TEST_URL)
            await w.start()
            await w.stop()
            await w.stop()  # second call no-op
            assert w.state is WingletState.STOPPED

    @pytest.mark.asyncio
    async def test_start_failure_sets_error_state(self) -> None:
        async with _running_server() as _:
            w = _RaisingWinglet(bus_url=_TEST_URL)
            with pytest.raises(ProgrammingBug):
                await w.start()
            assert w.state is WingletState.ERROR


class TestHeartbeat:
    @pytest.mark.asyncio
    async def test_heartbeat_published_periodically(self) -> None:
        async with _running_server() as _:
            heartbeats: list[MessageEnvelope] = []

            async def on_hb(env: MessageEnvelope) -> None:
                heartbeats.append(env)

            observer = BusClient(name="observer", url=_TEST_URL)
            await observer.connect()
            try:
                await observer.subscribe("winglet.null-winglet.heartbeat", on_hb)
                await asyncio.sleep(0.1)

                w = _NullWinglet(bus_url=_TEST_URL)
                await w.start()
                try:
                    # Expect 3+ heartbeats within 0.4s (interval 0.1s)
                    await _wait_for(lambda: len(heartbeats) >= 3, timeout=1.0)
                finally:
                    await w.stop()
            finally:
                await observer.close()

    @pytest.mark.asyncio
    async def test_lifecycle_online_offline_published(self) -> None:
        async with _running_server() as _:
            events: list[str] = []

            async def on_lifecycle(env: MessageEnvelope) -> None:
                events.append(env.topic)

            observer = BusClient(name="observer", url=_TEST_URL)
            await observer.connect()
            try:
                await observer.subscribe("winglet.null-winglet.online", on_lifecycle)
                await observer.subscribe("winglet.null-winglet.offline", on_lifecycle)
                await asyncio.sleep(0.1)

                w = _NullWinglet(bus_url=_TEST_URL)
                await w.start()
                await _wait_for(lambda: "winglet.null-winglet.online" in events)
                await w.stop()
                await _wait_for(lambda: "winglet.null-winglet.offline" in events)

                assert "winglet.null-winglet.online" in events
                assert "winglet.null-winglet.offline" in events
            finally:
                await observer.close()


class TestMessageDispatch:
    @pytest.mark.asyncio
    async def test_subscribe_routes_to_on_message(self) -> None:
        async with _running_server() as _:
            w = _NullWinglet(bus_url=_TEST_URL)
            await w.start()
            try:
                await w.subscribe("test.*")
                await asyncio.sleep(0.1)

                pub = BusClient(name="pub", url=_TEST_URL)
                await pub.connect()
                try:
                    await pub.publish("test.hello", {"x": 1})
                    await _wait_for(lambda: len(w.received) == 1)
                    assert w.received[0].payload == {"x": 1}
                finally:
                    await pub.close()
            finally:
                await w.stop()

    @pytest.mark.asyncio
    async def test_handler_exception_caught_at_boundary(self) -> None:
        """Handler raising must NOT crash the winglet — boundary catch
        wraps as ProgrammingBug + logs, then continues."""
        async with _running_server() as _:
            w = _MessageRaisingWinglet(bus_url=_TEST_URL)
            await w.start()
            try:
                await w.subscribe("test.*")
                await asyncio.sleep(0.1)

                pub = BusClient(name="pub", url=_TEST_URL)
                await pub.connect()
                try:
                    await pub.publish("test.boom", {})
                    await asyncio.sleep(0.2)  # let handler run + boundary catch
                    # Winglet still running — the key invariant
                    assert w.state is WingletState.RUNNING
                finally:
                    await pub.close()
            finally:
                await w.stop()


class TestRequiredAttributes:
    def test_subclass_without_name_raises(self) -> None:
        class _BadWinglet(BaseWinglet):
            pass  # no name attribute

        with pytest.raises(ProgrammingBug):
            _BadWinglet()
