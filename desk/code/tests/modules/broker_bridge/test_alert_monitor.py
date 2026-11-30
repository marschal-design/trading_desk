"""AlertMonitor tests (Phase 9.E step 8) — DD near/hit + monthly-R, dedup + re-arm."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator

import pytest

from bus.client import BusClient
from bus.message import MessageEnvelope
from bus.server import BusServer
from modules.broker_bridge import AlertMonitorWinglet, DrawdownEvaluator, MonthlyREvaluator
from modules.broker_bridge.alert_monitor import _DDThresholds
from modules.prop_demo_manager.rules import ComplianceRules

from .conftest import collector

_TEST_PORT = 28821
_TEST_URL = f"ws://127.0.0.1:{_TEST_PORT}"


def _dd() -> DrawdownEvaluator:
    return DrawdownEvaluator(
        thresholds=_DDThresholds(daily_near=4.5, daily_hit=5.0, total_near=9.5, total_hit=10.0)
    )


class TestDrawdownEvaluator:
    def test_no_alert_below_near(self) -> None:
        assert _dd().evaluate("a", 3.0, 2.0) == []

    def test_near_warns(self) -> None:
        alerts = _dd().evaluate("a", 4.6, 0.0)
        assert len(alerts) == 1
        assert alerts[0].severity == "warn"
        assert "NEAR" in alerts[0].title

    def test_hit_is_critical(self) -> None:
        alerts = _dd().evaluate("a", 5.1, 0.0)
        assert alerts[0].severity == "critical"
        assert "HIT" in alerts[0].title

    def test_dedup_same_level(self) -> None:
        ev = _dd()
        assert len(ev.evaluate("a", 4.6, 0.0)) == 1
        assert ev.evaluate("a", 4.7, 0.0) == []  # still NEAR → no repeat

    def test_near_then_hit_escalates_once(self) -> None:
        ev = _dd()
        assert ev.evaluate("a", 4.6, 0.0)[0].severity == "warn"
        crit = ev.evaluate("a", 5.2, 0.0)
        assert len(crit) == 1 and crit[0].severity == "critical"
        assert ev.evaluate("a", 5.3, 0.0) == []  # already hit → no repeat

    def test_rearm_after_recovery(self) -> None:
        ev = _dd()
        ev.evaluate("a", 4.6, 0.0)  # NEAR fires
        ev.evaluate("a", 2.0, 0.0)  # recovered below NEAR → re-arm
        assert len(ev.evaluate("a", 4.6, 0.0)) == 1  # fires again

    def test_total_scope_independent(self) -> None:
        alerts = _dd().evaluate("a", 0.0, 9.6)
        assert len(alerts) == 1
        assert "TOTAL" in alerts[0].title


class TestMonthlyREvaluator:
    def test_positive_no_alert(self) -> None:
        assert MonthlyREvaluator().evaluate("a", 1.5) == []

    def test_negative_alerts_once_then_rearms(self) -> None:
        ev = MonthlyREvaluator()
        assert len(ev.evaluate("a", -0.5)) == 1
        assert ev.evaluate("a", -0.8) == []  # dedup
        ev.evaluate("a", 0.3)  # positive → re-arm
        assert len(ev.evaluate("a", -0.1)) == 1


@contextlib.asynccontextmanager
async def _server() -> AsyncIterator[BusServer]:
    s = BusServer(host="127.0.0.1", port=_TEST_PORT)
    await s.start()
    try:
        yield s
    finally:
        await s.stop()


async def _wait(pred, timeout=2.0) -> None:
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        if pred():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("not in time")


@pytest.mark.asyncio
async def test_winglet_emits_notify_on_dd_hit() -> None:
    rules = ComplianceRules(
        name="t",
        max_daily_dd_pct=5.0,
        safety_margin_daily_dd_pct=4.5,
        max_total_dd_pct=10.0,
        safety_margin_total_dd_pct=9.5,
    )
    async with _server():
        pub = BusClient(name="p", url=_TEST_URL)
        await pub.connect()
        listener = BusClient(name="l", url=_TEST_URL)
        await listener.connect()
        notes: list[MessageEnvelope] = []
        await listener.subscribe("notify.send", collector(notes))
        wg = AlertMonitorWinglet(rules=rules, bus_url=_TEST_URL)
        await wg.start()
        await asyncio.sleep(0.1)

        await pub.publish(
            "account.state.ic_demo_5",
            {"account_id": "ic_demo_5", "dd_today_pct": 5.3, "dd_total_pct": 0.0},
        )
        await _wait(lambda: len(notes) >= 1)
        assert notes[0].payload["severity"] == "critical"
        assert notes[0].payload["source"] == "alert-monitor"

        await wg.stop()
        await pub.close()
        await listener.close()


@pytest.mark.asyncio
async def test_winglet_monthly_r_check_emits() -> None:
    rules = ComplianceRules(name="t", max_daily_dd_pct=5.0, max_total_dd_pct=10.0)
    async with _server():
        pub = BusClient(name="p2", url=_TEST_URL)
        await pub.connect()
        listener = BusClient(name="l2", url=_TEST_URL)
        await listener.connect()
        notes: list[MessageEnvelope] = []
        await listener.subscribe("notify.send", collector(notes))
        wg = AlertMonitorWinglet(rules=rules, monthly_r_lookup=lambda _a: -1.2, bus_url=_TEST_URL)
        await wg.start()
        await asyncio.sleep(0.1)
        # account becomes "known" via a state event
        await pub.publish(
            "account.state.ic_demo_5",
            {"account_id": "ic_demo_5", "dd_today_pct": 0.0, "dd_total_pct": 0.0},
        )
        await asyncio.sleep(0.1)
        await wg.check_monthly_r()
        await _wait(lambda: any(n.payload["title"] == "MONTHLY R NEGATIVE" for n in notes))

        await wg.stop()
        await pub.close()
        await listener.close()


@pytest.mark.asyncio
async def test_winglet_emits_info_on_trade_opened_and_closed() -> None:
    """V1 B: trade opened/closed become INFO notify.send alerts for the operator."""
    rules = ComplianceRules(name="t", max_daily_dd_pct=5.0, max_total_dd_pct=10.0)
    async with _server():
        pub = BusClient(name="p3", url=_TEST_URL)
        await pub.connect()
        listener = BusClient(name="l3", url=_TEST_URL)
        await listener.connect()
        notes: list[MessageEnvelope] = []
        await listener.subscribe("notify.send", collector(notes))
        wg = AlertMonitorWinglet(rules=rules, bus_url=_TEST_URL)
        await wg.start()
        await asyncio.sleep(0.1)

        await pub.publish(
            "strategy.trade_opened.v2-btc.18001.ic_demo_5.run1",
            {
                "instance_id": "v2-btc.18001.ic_demo_5.run1",
                "instrument": "BTCUSD",
                "direction": "long",
                "lots": 0.1,
                "fill_price": 67000.0,
                "stop_price": 66800.0,
                "target_price": 67400.0,
                "rr_at_entry": 2.0,
            },
        )
        await pub.publish(
            "strategy.trade_closed.v2-btc.18001.ic_demo_5.run1",
            {
                "instance_id": "v2-btc.18001.ic_demo_5.run1",
                "instrument": "BTCUSD",
                "exit_reason": "tp_hit",
                "r_multiple": 2.0,
                "pnl_usd": 200.0,
                "exit_price": 67400.0,
            },
        )
        await _wait(lambda: len(notes) >= 2)
        titles = [n.payload["title"] for n in notes]
        assert any(t.startswith("Trade opened — BTCUSD LONG") for t in titles)
        assert any(t.startswith("Trade closed — BTCUSD tp_hit") for t in titles)
        assert all(n.payload["severity"] == "info" for n in notes)
        closed = next(n for n in notes if n.payload["title"].startswith("Trade closed"))
        assert "+2.00R" in closed.payload["body"] and "$+200" in closed.payload["body"]

        await wg.stop()
        await pub.close()
        await listener.close()


@pytest.mark.asyncio
async def test_winglet_skips_recovered_trade_opened() -> None:
    """A state-recovery republish (recovered=True) must NOT alert — else every restart
    spuriously re-announces each open trade."""
    rules = ComplianceRules(name="t", max_daily_dd_pct=5.0, max_total_dd_pct=10.0)
    async with _server():
        pub = BusClient(name="p4", url=_TEST_URL)
        await pub.connect()
        listener = BusClient(name="l4", url=_TEST_URL)
        await listener.connect()
        notes: list[MessageEnvelope] = []
        await listener.subscribe("notify.send", collector(notes))
        wg = AlertMonitorWinglet(rules=rules, bus_url=_TEST_URL)
        await wg.start()
        await asyncio.sleep(0.1)

        await pub.publish(
            "strategy.trade_opened.v2-btc.18001.ic_demo_5.run1",
            {
                "instance_id": "v2-btc.18001.ic_demo_5.run1",
                "instrument": "BTCUSD",
                "direction": "long",
                "fill_price": 67000.0,
                "recovered": True,
            },
        )
        await asyncio.sleep(0.4)  # give it time to (not) fire
        assert notes == []

        await wg.stop()
        await pub.close()
        await listener.close()
