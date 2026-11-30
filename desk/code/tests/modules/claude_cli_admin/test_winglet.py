"""ClaudeCliAdminWinglet tests with real bus + mocked CLI runner."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from sqlalchemy.orm import Session

from bus.client import BusClient
from bus.message import MessageEnvelope
from bus.server import BusServer
from db.base import (
    AnalyticsBase,
    LogsBase,
    PlatformBase,
    create_engine_for_db,
)
from db.models import InstanceOverride
from modules.claude_cli_admin import ClaudeCliResult
from modules.claude_cli_admin.winglet import ClaudeCliAdminWinglet

_TEST_PORT = 28798
_TEST_URL = f"ws://127.0.0.1:{_TEST_PORT}"


@contextlib.asynccontextmanager
async def _running_server() -> AsyncIterator[BusServer]:
    server = BusServer(host="127.0.0.1", port=_TEST_PORT)
    await server.start()
    try:
        yield server
    finally:
        await server.stop()


async def _wait_for(predicate, timeout: float = 3.0, interval: float = 0.05) -> None:
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        if predicate():
            return
        await asyncio.sleep(interval)
    raise AssertionError(f"predicate did not become true within {timeout}s")


@pytest.fixture
def engines(tmp_path: Path):
    platform = create_engine_for_db(tmp_path / "platform.db")
    logs = create_engine_for_db(tmp_path / "logs.db")
    analytics = create_engine_for_db(tmp_path / "analytics.db")
    PlatformBase.metadata.create_all(platform)
    LogsBase.metadata.create_all(logs)
    AnalyticsBase.metadata.create_all(analytics)
    # Seed an InstanceOverride that targets a bucket-A key → triggers
    # override_drift cross-check
    with Session(platform) as s:
        s.add(
            InstanceOverride(
                instance_id="dummy.9999.demo1.run1",
                param_key="signal_every_n_candles",  # bucket-A
                param_value={"v": 1},
            )
        )
        s.commit()
    yield platform, logs, analytics
    platform.dispose()
    logs.dispose()
    analytics.dispose()


def _mock_runner(stdout: str = "ok", returncode: int = 0) -> MagicMock:
    runner = MagicMock()
    runner.run_prompt.return_value = ClaudeCliResult(
        prompt_chars=10,
        stdout=stdout,
        stderr="",
        returncode=returncode,
        duration_s=0.05,
    )
    return runner


@pytest.mark.asyncio
async def test_winglet_audit_run_now_writes_findings(engines) -> None:
    platform, logs, analytics = engines
    async with _running_server():
        client = BusClient(name="t", url=_TEST_URL)
        await client.connect()
        events: list[MessageEnvelope] = []

        async def on_event(env: MessageEnvelope) -> None:
            events.append(env)

        await client.subscribe("analytics.audit_findings.created", on_event)

        wg = ClaudeCliAdminWinglet(
            platform_engine=platform,
            logs_engine=logs,
            analytics_engine=analytics,
            runner=None,  # chat disabled
            bus_url=_TEST_URL,
            audit_interval_s=999.0,
        )
        await wg.start()

        # Trigger immediate audit instead of waiting for cron
        await client.publish("claude_admin.audit.run_now", {})
        await _wait_for(lambda: len(events) >= 1, timeout=3.0)
        body = events[0].payload
        assert body["source_module"] == "claude-cli-admin"
        assert body["count"] >= 1  # override_drift fired

        await wg.stop()
        await client.close()


@pytest.mark.asyncio
async def test_winglet_chat_one_shot(engines) -> None:
    platform, logs, analytics = engines
    runner = _mock_runner(stdout="hello back")
    async with _running_server():
        client = BusClient(name="t2", url=_TEST_URL)
        await client.connect()
        responses: list[MessageEnvelope] = []

        async def on_resp(env: MessageEnvelope) -> None:
            responses.append(env)

        await client.subscribe("claude_admin.chat.response.**", on_resp)

        wg = ClaudeCliAdminWinglet(
            platform_engine=platform,
            logs_engine=logs,
            analytics_engine=analytics,
            runner=runner,
            bus_url=_TEST_URL,
            audit_interval_s=999.0,
        )
        await wg.start()

        await client.publish(
            "claude_admin.chat.req-42",
            {"message": "hi", "timeout_s": 5.0},
        )
        await _wait_for(lambda: len(responses) >= 1, timeout=3.0)
        body = responses[0].payload
        assert body["ok"] is True
        assert body["response"] == "hello back"
        assert body["returncode"] == 0

        await wg.stop()
        await client.close()


@pytest.mark.asyncio
async def test_winglet_chat_without_runner_returns_error(engines) -> None:
    platform, logs, analytics = engines
    async with _running_server():
        client = BusClient(name="t3", url=_TEST_URL)
        await client.connect()
        responses: list[MessageEnvelope] = []

        async def on_resp(env: MessageEnvelope) -> None:
            responses.append(env)

        await client.subscribe("claude_admin.chat.response.**", on_resp)

        wg = ClaudeCliAdminWinglet(
            platform_engine=platform,
            logs_engine=logs,
            analytics_engine=analytics,
            runner=None,
            bus_url=_TEST_URL,
            audit_interval_s=999.0,
        )
        await wg.start()

        await client.publish("claude_admin.chat.req-99", {"message": "hi"})
        await _wait_for(lambda: len(responses) >= 1, timeout=3.0)
        assert responses[0].payload["ok"] is False
        assert "not_configured" in responses[0].payload["error"]

        await wg.stop()
        await client.close()
