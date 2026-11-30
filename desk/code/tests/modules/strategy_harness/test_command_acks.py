"""Command acks over the real bus (canonical contract, bus/rpc.py)."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator

import pytest

from bus.client import BusClient
from bus.server import BusServer
from modules.strategy_harness.winglet import OrchestratorWinglet

_TEST_PORT = 28820
_TEST_URL = f"ws://127.0.0.1:{_TEST_PORT}"


@contextlib.asynccontextmanager
async def _bus() -> AsyncIterator[str]:
    server = BusServer(host="127.0.0.1", port=_TEST_PORT)
    await server.start()
    try:
        yield _TEST_URL
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_start_request_for_unknown_instance_is_not_found() -> None:
    async with _bus() as url:
        client = BusClient(name="ui", url=url)
        await client.connect()
        wg = OrchestratorWinglet(bus_url=url, heartbeat_publish_interval_s=999.0)
        await wg.start()
        try:
            result = await client.call("strategy.start_request.does.not.exist", timeout_s=2.0)
            assert result.ok is False
            assert result.code == "not_found"
            assert "spawn it first" in (result.message or "")
        finally:
            await wg.stop()
            await client.close()


@pytest.mark.asyncio
async def test_stop_request_for_unknown_instance_is_an_idempotent_noop() -> None:
    async with _bus() as url:
        client = BusClient(name="ui", url=url)
        await client.connect()
        wg = OrchestratorWinglet(bus_url=url, heartbeat_publish_interval_s=999.0)
        await wg.start()
        try:
            result = await client.call("strategy.stop_request.does.not.exist", timeout_s=2.0)
            assert result.ok is True
            assert result.result == {
                "instance_id": "does.not.exist",
                "action": "stop",
                "applied": False,
                "reason": "not_running",
            }
        finally:
            await wg.stop()
            await client.close()


@pytest.mark.asyncio
async def test_restart_command_answers_instead_of_silently_ignoring() -> None:
    async with _bus() as url:
        client = BusClient(name="ui", url=url)
        await client.connect()
        wg = OrchestratorWinglet(bus_url=url, heartbeat_publish_interval_s=999.0)
        await wg.start()
        try:
            result = await client.call(
                f"winglet.{wg.name}.restart", {"source": "test"}, timeout_s=2.0
            )
            assert result.ok is False
            assert result.code == "bad_request"
            assert "restart the brain" in (result.message or "")
        finally:
            await wg.stop()
            await client.close()


@pytest.mark.asyncio
async def test_command_without_subscriber_fails_fast() -> None:
    """The orchestrator without spawn_config does not subscribe to spawn requests."""
    async with _bus() as url:
        client = BusClient(name="ui", url=url)
        await client.connect()
        wg = OrchestratorWinglet(bus_url=url, heartbeat_publish_interval_s=999.0)
        await wg.start()
        try:
            started = asyncio.get_running_loop().time()
            result = await client.call(
                "strategy.spawn_request",
                {"strategy_id": "x", "account_id": "y", "run_tag": "z"},
                timeout_s=5.0,
            )
            elapsed = asyncio.get_running_loop().time() - started
            assert result.ok is False
            assert result.code == "no_subscriber"
            assert elapsed < 1.0
        finally:
            await wg.stop()
            await client.close()


@pytest.mark.asyncio
async def test_pause_answers_with_the_verb_that_was_asked_for() -> None:
    """pause is stop-with-state, but the reply must not claim a plain "stop"."""
    async with _bus() as url:
        client = BusClient(name="ui", url=url)
        await client.connect()
        wg = OrchestratorWinglet(bus_url=url, heartbeat_publish_interval_s=999.0)
        await wg.start()
        try:
            result = await client.call("strategy.pause_request.does.not.exist", timeout_s=2.0)
            assert result.ok is True
            assert result.result["action"] == "pause"
            assert result.result["applied"] is False
            assert result.result["reason"] == "not_running"
        finally:
            await wg.stop()
            await client.close()
