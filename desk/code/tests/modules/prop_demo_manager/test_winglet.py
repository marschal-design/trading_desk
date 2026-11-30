"""PropDemoManagerWinglet tests with real bus server."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from bus.client import BusClient
from bus.server import BusServer
from modules.prop_demo_manager import (
    ActionType,
    ComplianceRules,
    TradeActionRequest,
)
from modules.prop_demo_manager.winglet import PropDemoManagerWinglet

_TEST_PORT = 28794
_TEST_URL = f"ws://127.0.0.1:{_TEST_PORT}"
REPO_ROOT = Path(__file__).resolve().parents[5]
FTMO_RULES_PATH = REPO_ROOT / "desk" / "compliance" / "ftmo_rules.json"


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


def _snap(
    *,
    account_id: str = "paper_demo1",
    ts: datetime,
    dd_today_pct: float = 0.0,
) -> dict:
    """Bus payload shape matching AccountStateProviderWinglet output."""
    return {
        "account_id": account_id,
        "ts_utc": ts.isoformat(),
        "balance": 10000.0,
        "equity": 10000.0 - 100 * dd_today_pct,
        "margin": 0.0,
        "free_margin": 10000.0,
        "margin_level_pct": 0.0,
        "floating_pnl_usd": 0.0,
        "open_positions": [],
        "day_start_balance": 10000.0,
        "day_start_equity": 10000.0,
        "peak_equity_today": 10000.0,
        "peak_equity_all_time": 10000.0,
        "dd_today_pct": dd_today_pct,
        "dd_total_pct": 0.0,
        "trigger": "poll",
    }


@pytest.fixture
def rules() -> ComplianceRules:
    return ComplianceRules.load(FTMO_RULES_PATH)


@pytest.mark.asyncio
async def test_winglet_cache_receives_account_state(rules) -> None:
    """Publishing account.state.<id> updates the winglet's cache,
    so subsequent is_action_allowed calls find a fresh snapshot.
    """
    async with _running_server():
        publisher = BusClient(name="test-pub", url=_TEST_URL)
        await publisher.connect()

        wg = PropDemoManagerWinglet(
            rules=rules,
            restriction_checker=None,
            account_ids=["paper_demo1"],
            bus_url=_TEST_URL,
        )
        await wg.start()

        # Before any snapshot → gate rejects
        when = datetime(2026, 5, 11, 9, 0, tzinfo=UTC)  # Monday
        decision = wg.manager.is_action_allowed(
            TradeActionRequest(
                action=ActionType.OPEN_TRADE,
                account_id="paper_demo1",
                instrument="AUDUSD",
                when=when,
                direction="long",
                lots=0.1,
            )
        )
        assert decision.reason == "account_state_missing"

        # Publish a snapshot
        await publisher.publish(
            "account.state.paper_demo1",
            _snap(account_id="paper_demo1", ts=when),
        )
        await _wait_for(lambda: wg._cache_lookup("paper_demo1") is not None, timeout=2.0)

        # Now gate passes (clean state, weekday, no news, no crisis)
        decision2 = wg.manager.is_action_allowed(
            TradeActionRequest(
                action=ActionType.OPEN_TRADE,
                account_id="paper_demo1",
                instrument="AUDUSD",
                when=when,
                direction="long",
                lots=0.1,
            )
        )
        assert decision2.allowed is True
        assert decision2.reason == "ok"

        await wg.stop()
        await publisher.close()


@pytest.mark.asyncio
async def test_winglet_crisis_topic_locks_gate(rules) -> None:
    """A crisis.* publish flips the in-cache crisis flag → gate refuses."""
    async with _running_server():
        publisher = BusClient(name="test-pub-2", url=_TEST_URL)
        await publisher.connect()

        wg = PropDemoManagerWinglet(
            rules=rules,
            restriction_checker=None,
            account_ids=["paper_demo1"],
            bus_url=_TEST_URL,
        )
        await wg.start()

        # Seed snapshot so the only reason to reject is crisis
        when = datetime(2026, 5, 11, 9, 0, tzinfo=UTC)
        await publisher.publish(
            "account.state.paper_demo1",
            _snap(account_id="paper_demo1", ts=when),
        )
        await _wait_for(lambda: wg._cache_lookup("paper_demo1") is not None, timeout=2.0)

        # Publish crisis
        await publisher.publish("crisis.kill_all", {"mode": "kill_all"})
        await _wait_for(lambda: wg._is_crisis_active() is True, timeout=2.0)

        decision = wg.manager.is_action_allowed(
            TradeActionRequest(
                action=ActionType.OPEN_TRADE,
                account_id="paper_demo1",
                instrument="AUDUSD",
                when=when,
                direction="long",
                lots=0.1,
            )
        )
        assert decision.reason == "crisis_locked"

        # crisis.cleared resets
        await publisher.publish("crisis.cleared", {})
        await _wait_for(lambda: wg._is_crisis_active() is False, timeout=2.0)
        decision2 = wg.manager.is_action_allowed(
            TradeActionRequest(
                action=ActionType.OPEN_TRADE,
                account_id="paper_demo1",
                instrument="AUDUSD",
                when=when,
                direction="long",
                lots=0.1,
            )
        )
        assert decision2.allowed is True

        await wg.stop()
        await publisher.close()


@pytest.mark.asyncio
async def test_winglet_dd_breach_via_bus_blocks(rules) -> None:
    """Publish a snapshot with DD ≥ safety margin, then gate-check rejects."""
    async with _running_server():
        publisher = BusClient(name="test-pub-3", url=_TEST_URL)
        await publisher.connect()

        wg = PropDemoManagerWinglet(
            rules=rules,
            restriction_checker=None,
            account_ids=["paper_demo1"],
            bus_url=_TEST_URL,
        )
        await wg.start()

        when = datetime(2026, 5, 11, 9, 0, tzinfo=UTC)
        await publisher.publish(
            "account.state.paper_demo1",
            _snap(account_id="paper_demo1", ts=when, dd_today_pct=4.6),
        )
        await _wait_for(lambda: wg._cache_lookup("paper_demo1") is not None, timeout=2.0)

        decision = wg.manager.is_action_allowed(
            TradeActionRequest(
                action=ActionType.OPEN_TRADE,
                account_id="paper_demo1",
                instrument="AUDUSD",
                when=when,
                direction="long",
                lots=0.1,
            )
        )
        assert decision.reason == "dd_daily_breach"

        await wg.stop()
        await publisher.close()


@pytest.mark.asyncio
async def test_winglet_stale_snapshot_blocks(rules) -> None:
    """Snapshot older than stale_snapshot_seconds → account_state_stale."""
    async with _running_server():
        publisher = BusClient(name="test-pub-4", url=_TEST_URL)
        await publisher.connect()

        wg = PropDemoManagerWinglet(
            rules=rules,
            restriction_checker=None,
            account_ids=["paper_demo1"],
            bus_url=_TEST_URL,
            stale_snapshot_seconds=20.0,
        )
        await wg.start()

        # Snapshot 60s ago
        when_check = datetime(2026, 5, 11, 9, 0, tzinfo=UTC)
        when_snap = when_check - timedelta(seconds=60)
        await publisher.publish(
            "account.state.paper_demo1",
            _snap(account_id="paper_demo1", ts=when_snap),
        )
        await _wait_for(lambda: wg._cache_lookup("paper_demo1") is not None, timeout=2.0)

        decision = wg.manager.is_action_allowed(
            TradeActionRequest(
                action=ActionType.OPEN_TRADE,
                account_id="paper_demo1",
                instrument="AUDUSD",
                when=when_check,
                direction="long",
                lots=0.1,
            )
        )
        assert decision.reason == "account_state_stale"

        await wg.stop()
        await publisher.close()


@pytest.mark.asyncio
async def test_crisis_lock_at_boot_blocks_entries(rules, tmp_path) -> None:
    """A lock left by a previous run is authoritative from the first gate call.

    Regression (audit C2): the gate's crisis flag was in-memory only, so a restart
    during a crisis silently re-opened trading.
    """
    from modules.credential_manager.crisis_gate import CrisisGate

    lock = tmp_path / "crisis.lock"
    lock.write_text("{}", encoding="utf-8")

    async with _running_server():
        publisher = BusClient(name="test-pub", url=_TEST_URL)
        await publisher.connect()
        wg = PropDemoManagerWinglet(
            rules=rules,
            restriction_checker=None,
            account_ids=["paper_demo1"],
            bus_url=_TEST_URL,
            crisis_gate=CrisisGate(lock_path=lock),
        )
        await wg.start()
        try:
            when = datetime(2026, 5, 11, 9, 0, tzinfo=UTC)
            await publisher.publish(
                "account.state.paper_demo1", _snap(account_id="paper_demo1", ts=when)
            )
            await _wait_for(lambda: wg._cache_lookup("paper_demo1") is not None, timeout=2.0)
            decision = wg.manager.is_action_allowed(
                TradeActionRequest(
                    action=ActionType.OPEN_TRADE,
                    account_id="paper_demo1",
                    instrument="AUDUSD",
                    when=when,
                    direction="long",
                    lots=0.1,
                )
            )
            assert decision.allowed is False
            assert decision.reason == "crisis_locked"
        finally:
            await wg.stop()


@pytest.mark.asyncio
async def test_crisis_activated_event_blocks_entries(rules) -> None:
    """`kick_credentials` publishes `crisis.activated` (no kill_all) — it must gate."""
    async with _running_server():
        publisher = BusClient(name="test-pub", url=_TEST_URL)
        await publisher.connect()
        wg = PropDemoManagerWinglet(
            rules=rules,
            restriction_checker=None,
            account_ids=["paper_demo1"],
            bus_url=_TEST_URL,
        )
        await wg.start()
        try:
            when = datetime(2026, 5, 11, 9, 0, tzinfo=UTC)
            await publisher.publish(
                "account.state.paper_demo1", _snap(account_id="paper_demo1", ts=when)
            )
            await _wait_for(lambda: wg._cache_lookup("paper_demo1") is not None, timeout=2.0)
            await publisher.publish("crisis.activated", {"mode": "kick_credentials"})
            await _wait_for(lambda: wg._crisis_active, timeout=2.0)
            decision = wg.manager.is_action_allowed(
                TradeActionRequest(
                    action=ActionType.OPEN_TRADE,
                    account_id="paper_demo1",
                    instrument="AUDUSD",
                    when=when,
                    direction="long",
                    lots=0.1,
                )
            )
            assert decision.reason == "crisis_locked"
        finally:
            await wg.stop()
