"""Tests for scripts.deploy_common — the shared deploy helpers.

Focus: the V1 A0 persistent-boot wiring — `_spawn_instances` must propagate the
`allow_existing` flag into the `strategy.spawn_request` payload, so the operator's
persistent boot reloads instances in place (keeping state.json) instead of clean-spawning.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator

import pytest

from bus.client import BusClient
from bus.message import MessageEnvelope
from bus.server import BusServer
from scripts.deploy_common import _spawn_instances

_TEST_PORT = 28841
_TEST_URL = f"ws://127.0.0.1:{_TEST_PORT}"


@contextlib.asynccontextmanager
async def _running_server() -> AsyncIterator[BusServer]:
    server = BusServer(host="127.0.0.1", port=_TEST_PORT)
    await server.start()
    try:
        yield server
    finally:
        await server.stop()


async def _run_with_fake_orchestrator(*, allow_existing: bool) -> list[dict]:
    """Boot a bus + a stand-in orchestrator that records each spawn_request and
    immediately replies spawn_completed. Returns the captured request payloads."""
    desired = [
        ("v2-btc-simpel", "ic_demo_5", "run1", "v2-btc-simpel.18001.ic_demo_5.run1"),
        ("v2-eth-simpel", "ic_demo_6", "run1", "v2-eth-simpel.18002.ic_demo_6.run1"),
    ]
    captured: list[dict] = []

    async with _running_server():
        fake = BusClient(name="fake-orch", url=_TEST_URL)
        await fake.connect()

        async def _on_request(env: MessageEnvelope) -> None:
            captured.append(dict(env.payload))
            iid = (
                f"{env.payload['strategy_id']}."
                f"{'18001' if 'btc' in env.payload['strategy_id'] else '18002'}."
                f"{env.payload['account_id']}.{env.payload['run_tag']}"
            )
            await fake.publish(f"strategy.spawn_completed.{iid}", {"instance_id": iid})

        await fake.subscribe("strategy.spawn_request", _on_request)
        await asyncio.sleep(0.1)

        pub = BusClient(name="deploy-pub", url=_TEST_URL)
        await pub.connect()
        count = await _spawn_instances(pub, desired, url=_TEST_URL, allow_existing=allow_existing)
        await pub.close()
        await fake.close()

    assert count == 2
    return captured


@pytest.mark.asyncio
async def test_persistent_boot_passes_allow_existing_true() -> None:
    captured = await _run_with_fake_orchestrator(allow_existing=True)
    assert len(captured) == 2
    assert all(p["allow_existing"] is True for p in captured)
    assert all(p["auto_start"] is True for p in captured)


@pytest.mark.asyncio
async def test_clean_boot_passes_allow_existing_false() -> None:
    captured = await _run_with_fake_orchestrator(allow_existing=False)
    assert len(captured) == 2
    assert all(p["allow_existing"] is False for p in captured)


@pytest.mark.asyncio
async def test_default_is_clean_when_flag_omitted() -> None:
    """Back-compat: the CI/soak runner calls _spawn_instances without the flag →
    must default to clean (allow_existing False), not silently reload."""
    desired = [("v2-btc-simpel", "ic_demo_5", "run1", "v2-btc-simpel.18001.ic_demo_5.run1")]
    captured: list[dict] = []
    async with _running_server():
        fake = BusClient(name="fake-orch2", url=_TEST_URL)
        await fake.connect()

        async def _on_request(env: MessageEnvelope) -> None:
            captured.append(dict(env.payload))
            await fake.publish(
                "strategy.spawn_completed.v2-btc-simpel.18001.ic_demo_5.run1",
                {"instance_id": "v2-btc-simpel.18001.ic_demo_5.run1"},
            )

        await fake.subscribe("strategy.spawn_request", _on_request)
        await asyncio.sleep(0.1)
        pub = BusClient(name="deploy-pub2", url=_TEST_URL)
        await pub.connect()
        await _spawn_instances(pub, desired, url=_TEST_URL)  # no allow_existing kwarg
        await pub.close()
        await fake.close()
    assert captured[0]["allow_existing"] is False
