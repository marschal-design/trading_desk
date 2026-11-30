"""`system.status` / `system.shutdown` — the brain's own runtime answers."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator

import pytest

from bus.client import BusClient
from bus.server import BusServer
from modules.runtime_control import RuntimeControlWinglet
from winglets.base import WingletState

_TEST_PORT = 28833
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
async def test_status_reports_the_brain_identity_and_winglets() -> None:
    async with _bus() as url:
        client = BusClient(name="ui", url=url)
        await client.connect()
        wg = RuntimeControlWinglet(on_shutdown=lambda: None, bus_url=url, state_dir="C:/tmp/state")
        wg.watch(lambda: [("logging-module", WingletState.RUNNING)])
        await wg.start()
        try:
            result = await client.call("system.status", timeout_s=2.0)
            assert result.ok is True, result.raw
            import os

            assert result.result["pid"] == os.getpid()
            assert result.result["bus_url"] == url
            assert result.result["boot_complete"] is False
            assert result.result["winglets"] == [{"name": "logging-module", "state": "running"}]
        finally:
            await wg.stop()
            await client.close()


@pytest.mark.asyncio
async def test_boot_complete_flips_only_when_the_entry_point_says_so() -> None:
    """An answer is not a readiness signal until the composition is finished."""
    async with _bus() as url:
        client = BusClient(name="ui", url=url)
        await client.connect()
        wg = RuntimeControlWinglet(on_shutdown=lambda: None, bus_url=url)
        await wg.start()
        try:
            before = await client.call("system.status", timeout_s=2.0)
            assert before.result["boot_complete"] is False

            wg.mark_boot_complete()

            after = await client.call("system.status", timeout_s=2.0)
            assert after.result["boot_complete"] is True
        finally:
            await wg.stop()
            await client.close()


@pytest.mark.asyncio
async def test_shutdown_answers_before_it_triggers_the_callback() -> None:
    async with _bus() as url:
        client = BusClient(name="ui", url=url)
        await client.connect()
        requested = asyncio.Event()
        wg = RuntimeControlWinglet(on_shutdown=requested.set, bus_url=url)
        await wg.start()
        try:
            result = await client.call("system.shutdown", timeout_s=2.0)
            assert result.ok is True, result.raw
            assert result.result == {"stopping": True}
            await asyncio.wait_for(requested.wait(), timeout=2.0)
        finally:
            await wg.stop()
            await client.close()
