"""AnalyticsWinglet tests with real bus server."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from bus.client import BusClient
from bus.message import MessageEnvelope
from bus.server import BusServer
from db.base import AnalyticsBase, JournalsBase, create_engine_for_db
from db.models import AccountStateSnapshot, DailyAccountSummary, Trade
from modules.analytics.winglet import AnalyticsWinglet

_TEST_PORT = 28796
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
    analytics = create_engine_for_db(tmp_path / "analytics.db")
    journals = create_engine_for_db(tmp_path / "journals.db")
    AnalyticsBase.metadata.create_all(analytics)
    JournalsBase.metadata.create_all(journals)
    yield analytics, journals
    analytics.dispose()
    journals.dispose()


@pytest.mark.asyncio
async def test_winglet_equity_curve_request(engines) -> None:
    analytics, journals = engines
    base = datetime(2026, 5, 11, 9, tzinfo=UTC)
    with Session(analytics) as s:
        for i in range(3):
            s.add(
                AccountStateSnapshot(
                    account_id="demo1",
                    ts_utc=base + timedelta(minutes=i),
                    balance=10000.0,
                    equity=10000.0 + i * 10,
                    floating_pnl_usd=i * 10,
                    day_start_balance=10000.0,
                    day_start_equity=10000.0,
                    peak_equity_today=10000.0 + i * 10,
                    peak_equity_all_time=10000.0 + i * 10,
                )
            )
        s.commit()

    async with _running_server():
        client = BusClient(name="t", url=_TEST_URL)
        await client.connect()
        responses: list[MessageEnvelope] = []

        async def on_resp(env: MessageEnvelope) -> None:
            responses.append(env)

        await client.subscribe("analytics.request.equity_curve.response", on_resp)

        wg = AnalyticsWinglet(
            analytics_engine=analytics, journals_engine=journals, bus_url=_TEST_URL
        )
        await wg.start()

        await client.publish(
            "analytics.request.equity_curve",
            {"account_id": "demo1"},
        )
        await _wait_for(lambda: len(responses) >= 1, timeout=3.0)
        body = responses[0].payload
        assert body["ok"] is True
        assert len(body["result"]) == 3
        assert body["result"][0]["equity"] == 10000.0

        await wg.stop()
        await client.close()


@pytest.mark.asyncio
async def test_winglet_daily_pnl_request(engines) -> None:
    analytics, journals = engines
    with Session(analytics) as s:
        s.add(
            DailyAccountSummary(
                account_id="demo1",
                date=date(2026, 5, 11),
                opening_balance=10000.0,
                closing_balance=10100.0,
                high_water_mark=10150.0,
                low_water_mark=9990.0,
                max_drawdown_today_pct=1.0,
                trades_count=3,
                realized_pnl_usd=100.0,
                total_volume_lots=0.3,
            )
        )
        s.commit()

    async with _running_server():
        client = BusClient(name="t2", url=_TEST_URL)
        await client.connect()
        responses: list[MessageEnvelope] = []

        async def on_resp(env: MessageEnvelope) -> None:
            responses.append(env)

        await client.subscribe("analytics.request.daily_pnl.response", on_resp)

        wg = AnalyticsWinglet(
            analytics_engine=analytics, journals_engine=journals, bus_url=_TEST_URL
        )
        await wg.start()

        await client.publish(
            "analytics.request.daily_pnl",
            {"account_id": "demo1"},
        )
        await _wait_for(lambda: len(responses) >= 1, timeout=3.0)
        body = responses[0].payload
        assert body["ok"] is True
        assert body["result"][0]["realized_pnl_usd"] == 100.0

        await wg.stop()
        await client.close()


@pytest.mark.asyncio
async def test_winglet_instance_performance_request(engines) -> None:
    analytics, journals = engines
    with Session(journals) as s:
        for i, r in enumerate([1.0, -1.0, 2.0]):
            s.add(
                Trade(
                    trade_id=f"t{i}",
                    instance_id="dummy.9999.demo1.run1",
                    account_id="demo1",
                    account_type="paper",
                    magic=9999,
                    instrument="AUDUSD",
                    direction="long",
                    entry_time=datetime(2026, 5, 11, 9, i, tzinfo=UTC),
                    entry_price=0.65,
                    entry_size_lots=0.1,
                    stop_price=0.649,
                    target_price=0.652,
                    risk_at_entry_usd=10.0,
                    target_at_entry_usd=20.0,
                    rr_at_entry=2.0,
                    exit_time=datetime(2026, 5, 11, 10, i, tzinfo=UTC),
                    exit_price=0.651,
                    exit_reason="tp_hit" if r > 0 else "sl_hit",
                    r_multiple=r,
                    pnl_usd=r * 10.0,
                    costs_usd=1.4,
                    status="closed",
                )
            )
        s.commit()

    async with _running_server():
        client = BusClient(name="t3", url=_TEST_URL)
        await client.connect()
        responses: list[MessageEnvelope] = []

        async def on_resp(env: MessageEnvelope) -> None:
            responses.append(env)

        await client.subscribe("analytics.request.instance_performance.response", on_resp)

        wg = AnalyticsWinglet(
            analytics_engine=analytics, journals_engine=journals, bus_url=_TEST_URL
        )
        await wg.start()

        await client.publish(
            "analytics.request.instance_performance",
            {"instance_id": "dummy.9999.demo1.run1"},
        )
        await _wait_for(lambda: len(responses) >= 1, timeout=3.0)
        body = responses[0].payload
        assert body["ok"] is True
        assert body["result"]["trades_count"] == 3
        assert body["result"]["wins"] == 2

        await wg.stop()
        await client.close()


@pytest.mark.asyncio
async def test_winglet_trades_for_account_paginates_newest_first(engines) -> None:
    analytics, journals = engines
    # Seed 5 trades for demo1, 2 trades for demo2
    with Session(journals) as s:
        for i in range(5):
            s.add(
                Trade(
                    trade_id=f"d1-t{i}",
                    instance_id="dummy.9999.demo1.run1",
                    account_id="demo1",
                    account_type="demo",
                    magic=9999,
                    instrument="AUDUSD",
                    direction="long",
                    entry_time=datetime(2026, 5, 11, 9, i, tzinfo=UTC),
                    entry_price=0.65,
                    entry_size_lots=0.1,
                    stop_price=0.649,
                    target_price=0.652,
                    risk_at_entry_usd=10.0,
                    target_at_entry_usd=20.0,
                    rr_at_entry=2.0,
                    exit_time=datetime(2026, 5, 11, 10, i, tzinfo=UTC),
                    exit_price=0.651,
                    exit_reason="tp_hit",
                    r_multiple=1.0,
                    pnl_usd=10.0,
                    costs_usd=1.0,
                    status="closed",
                )
            )
        for i in range(2):
            s.add(
                Trade(
                    trade_id=f"d2-t{i}",
                    instance_id="dummy.9999.demo2.run1",
                    account_id="demo2",
                    account_type="demo",
                    magic=9999,
                    instrument="EURUSD",
                    direction="short",
                    entry_time=datetime(2026, 5, 12, 9, i, tzinfo=UTC),
                    entry_price=1.07,
                    entry_size_lots=0.1,
                    stop_price=1.071,
                    target_price=1.068,
                    risk_at_entry_usd=10.0,
                    target_at_entry_usd=20.0,
                    rr_at_entry=2.0,
                    pnl_usd=None,
                    status="open",
                )
            )
        s.commit()

    async with _running_server():
        client = BusClient(name="t-tfa", url=_TEST_URL)
        await client.connect()
        responses: list[MessageEnvelope] = []

        async def on_resp(env: MessageEnvelope) -> None:
            responses.append(env)

        await client.subscribe("analytics.request.trades_for_account.response", on_resp)

        wg = AnalyticsWinglet(
            analytics_engine=analytics, journals_engine=journals, bus_url=_TEST_URL
        )
        await wg.start()

        # Page 1: limit=3
        await client.publish(
            "analytics.request.trades_for_account",
            {"account_id": "demo1", "limit": 3},
        )
        await _wait_for(lambda: len(responses) >= 1, timeout=3.0)
        body = responses[0].payload
        assert body["ok"] is True
        assert len(body["result"]) == 3
        # Newest first: trade indices 4, 3, 2
        assert body["result"][0]["trade_id"] == "d1-t4"
        assert body["result"][2]["trade_id"] == "d1-t2"

        # Page 2: offset=3
        await client.publish(
            "analytics.request.trades_for_account",
            {"account_id": "demo1", "limit": 3, "offset": 3},
        )
        await _wait_for(lambda: len(responses) >= 2, timeout=3.0)
        body2 = responses[1].payload
        assert body2["ok"] is True
        assert len(body2["result"]) == 2  # remaining
        assert body2["result"][0]["trade_id"] == "d1-t1"

        # Wrong account → empty
        await client.publish(
            "analytics.request.trades_for_account",
            {"account_id": "nonexistent"},
        )
        await _wait_for(lambda: len(responses) >= 3, timeout=3.0)
        body3 = responses[2].payload
        assert body3["ok"] is True
        assert body3["result"] == []

        # Missing account_id → error
        await client.publish(
            "analytics.request.trades_for_account",
            {},
        )
        await _wait_for(lambda: len(responses) >= 4, timeout=3.0)
        body4 = responses[3].payload
        assert body4["ok"] is False
        assert "account_id" in body4["error"]["message"]

        await wg.stop()
        await client.close()


@pytest.mark.asyncio
async def test_winglet_strategy_stats_aggregates_paper_trades(engines) -> None:
    """strategy_stats returns per-strategy R-multiple aggregates for paper
    account_type by default. Tests trade-count, win-rate, cum-R, normalized
    P&L (= cum-R × $1000).
    """
    analytics, journals = engines

    # Seed: strategy "dummy" with 3 closed paper trades (2W +1.5R +2.0R, 1L -0.5R)
    # strategy "aud" with 2 closed paper trades (1W +2.0R, 1L -1.0R)
    # plus 1 demo trade for "dummy" — should be excluded by default filter
    with Session(journals) as s:
        base = datetime(2026, 5, 11, 9, tzinfo=UTC)
        seeds = [
            ("dummy", 9999, "paper", "closed", 1.5),
            ("dummy", 9999, "paper", "closed", 2.0),
            ("dummy", 9999, "paper", "closed", -0.5),
            ("aud", 1006, "paper", "closed", 2.0),
            ("aud", 1006, "paper", "closed", -1.0),
            ("dummy", 9999, "demo", "closed", 0.8),  # demo — filtered out
        ]
        for i, (sid, magic, acct_type, status, r) in enumerate(seeds):
            s.add(
                Trade(
                    trade_id=f"t{i}",
                    instance_id=f"{sid}.{magic}.test_acc.run1",
                    account_id="test_acc",
                    account_type=acct_type,
                    magic=magic,
                    instrument="AUDUSD",
                    direction="long",
                    entry_time=base + timedelta(minutes=i),
                    entry_price=0.65,
                    entry_size_lots=0.1,
                    stop_price=0.649,
                    target_price=0.652,
                    risk_at_entry_usd=10.0,
                    target_at_entry_usd=20.0,
                    rr_at_entry=2.0,
                    exit_time=base + timedelta(minutes=i + 30),
                    exit_price=0.651,
                    exit_reason="tp_hit" if r > 0 else "sl_hit",
                    r_multiple=r,
                    pnl_usd=r * 10.0,
                    costs_usd=0.5,
                    status=status,
                )
            )
        s.commit()

    async with _running_server():
        client = BusClient(name="t-stats", url=_TEST_URL)
        await client.connect()
        responses: list[MessageEnvelope] = []

        async def on_resp(env: MessageEnvelope) -> None:
            responses.append(env)

        await client.subscribe("analytics.request.strategy_stats.response", on_resp)

        wg = AnalyticsWinglet(
            analytics_engine=analytics, journals_engine=journals, bus_url=_TEST_URL
        )
        await wg.start()

        # Default: paper, all strategies
        await client.publish("analytics.request.strategy_stats", {})
        await _wait_for(lambda: len(responses) >= 1, timeout=3.0)
        body = responses[0].payload
        assert body["ok"] is True
        rows = body["result"]
        # 2 paper strategies — demo trade filtered out
        assert len(rows) == 2
        by_sid = {r["strategy_id"]: r for r in rows}
        assert set(by_sid) == {"dummy", "aud"}

        dummy = by_sid["dummy"]
        assert dummy["trade_count"] == 3
        assert dummy["win_count"] == 2
        assert dummy["loss_count"] == 1
        assert dummy["win_rate"] == pytest.approx(2 / 3)
        # cum_r = 1.5 + 2.0 - 0.5 = 3.0
        assert dummy["cum_r"] == pytest.approx(3.0)
        # avg_r = 1.0
        assert dummy["avg_r"] == pytest.approx(1.0)
        # normalized P&L = 3.0 R × $1000 = $3000
        assert dummy["normalized_pnl_usd"] == pytest.approx(3000.0)
        assert dummy["best_r"] == pytest.approx(2.0)
        assert dummy["worst_r"] == pytest.approx(-0.5)

        aud = by_sid["aud"]
        assert aud["trade_count"] == 2
        assert aud["cum_r"] == pytest.approx(1.0)
        assert aud["normalized_pnl_usd"] == pytest.approx(1000.0)
        # All paper accounts default
        assert all(r["account_type"] == "paper" for r in rows)

        # Filter to one strategy
        await client.publish("analytics.request.strategy_stats", {"strategy_id": "dummy"})
        await _wait_for(lambda: len(responses) >= 2, timeout=3.0)
        body2 = responses[1].payload
        assert body2["ok"] is True
        assert len(body2["result"]) == 1
        assert body2["result"][0]["strategy_id"] == "dummy"

        # Switch to demo account_type
        await client.publish("analytics.request.strategy_stats", {"account_type": "demo"})
        await _wait_for(lambda: len(responses) >= 3, timeout=3.0)
        body3 = responses[2].payload
        assert body3["ok"] is True
        # Only the one demo trade — under dummy strategy
        assert len(body3["result"]) == 1
        assert body3["result"][0]["strategy_id"] == "dummy"
        assert body3["result"][0]["trade_count"] == 1
        assert body3["result"][0]["cum_r"] == pytest.approx(0.8)

        await wg.stop()
        await client.close()


@pytest.mark.asyncio
async def test_winglet_instance_stats_request(engines) -> None:
    """instance_stats returns per-instance scorecard rows for one account_type,
    with ISO first/last trade times and a dollarized cum-R."""
    analytics, journals = engines
    base = datetime(2026, 5, 11, 9, tzinfo=UTC)
    with Session(journals) as s:
        seeds = [
            ("v2-btc.18011.demo5.V11", "paper", 1.5, 0),
            ("v2-btc.18011.demo5.V11", "paper", -0.5, 1),
            ("v2-eth.18021.demo5.B5", "paper", 2.0, 2),
            ("v2-btc.18011.demo6.V11", "demo", 1.0, 3),  # demo — filtered from paper
        ]
        for i, (iid, acct_type, r, off) in enumerate(seeds):
            s.add(
                Trade(
                    trade_id=f"t{i}",
                    instance_id=iid,
                    account_id=iid.split(".")[2],
                    account_type=acct_type,
                    magic=int(iid.split(".")[1]),
                    instrument="BTCUSD",
                    direction="long",
                    entry_time=base + timedelta(minutes=off),
                    entry_price=67000.0,
                    entry_size_lots=0.1,
                    stop_price=66800.0,
                    target_price=67400.0,
                    risk_at_entry_usd=10.0,
                    target_at_entry_usd=20.0,
                    rr_at_entry=2.0,
                    exit_time=base + timedelta(hours=1, minutes=off),
                    exit_price=67400.0 if r > 0 else 66800.0,
                    exit_reason="tp_hit" if r > 0 else "sl_hit",
                    r_multiple=r,
                    pnl_usd=r * 10.0,
                    costs_usd=0.5,
                    status="closed",
                )
            )
        s.commit()

    async with _running_server():
        client = BusClient(name="t-istats", url=_TEST_URL)
        await client.connect()
        responses: list[MessageEnvelope] = []

        async def on_resp(env: MessageEnvelope) -> None:
            responses.append(env)

        await client.subscribe("analytics.request.instance_stats.response", on_resp)
        wg = AnalyticsWinglet(
            analytics_engine=analytics, journals_engine=journals, bus_url=_TEST_URL
        )
        await wg.start()

        await client.publish("analytics.request.instance_stats", {})
        await _wait_for(lambda: len(responses) >= 1, timeout=3.0)
        body = responses[0].payload
        assert body["ok"] is True
        rows = body["result"]
        # 2 paper instances; demo excluded by default
        assert [r["instance_id"] for r in rows] == [
            "v2-btc.18011.demo5.V11",
            "v2-eth.18021.demo5.B5",
        ]
        btc = rows[0]
        assert btc["strategy_id"] == "v2-btc"
        assert btc["account_id"] == "demo5"
        assert btc["trade_count"] == 2
        assert btc["cum_r"] == pytest.approx(1.0)
        assert btc["normalized_pnl_usd"] == pytest.approx(1000.0)
        assert btc["first_trade_time"].startswith("2026-05-11T09:00")
        assert btc["last_trade_time"] is not None

        # demo account_type filter
        await client.publish("analytics.request.instance_stats", {"account_type": "demo"})
        await _wait_for(lambda: len(responses) >= 2, timeout=3.0)
        demo = responses[1].payload["result"]
        assert [r["instance_id"] for r in demo] == ["v2-btc.18011.demo6.V11"]

        await wg.stop()
        await client.close()


@pytest.mark.asyncio
async def test_winglet_account_health_request(engines) -> None:
    analytics, journals = engines
    base = datetime(2026, 6, 4, 9, tzinfo=UTC)
    with Session(analytics) as s:
        for i, eq in enumerate([100_000.0, 98_000.0]):
            s.add(
                AccountStateSnapshot(
                    account_id="ic_demo_5",
                    ts_utc=base + timedelta(minutes=i),
                    balance=100_000.0,
                    equity=eq,
                    floating_pnl_usd=eq - 100_000.0,
                    day_start_balance=100_000.0,
                    day_start_equity=100_000.0,
                    peak_equity_today=100_000.0,
                    peak_equity_all_time=100_000.0,
                    dd_today_pct=2.0 if i == 1 else 0.0,
                    dd_total_pct=2.0 if i == 1 else 0.0,
                )
            )
        s.commit()

    async with _running_server():
        client = BusClient(name="t-ah", url=_TEST_URL)
        await client.connect()
        responses: list[MessageEnvelope] = []

        async def on_resp(env: MessageEnvelope) -> None:
            responses.append(env)

        await client.subscribe("analytics.request.account_health.response", on_resp)
        wg = AnalyticsWinglet(
            analytics_engine=analytics, journals_engine=journals, bus_url=_TEST_URL
        )
        await wg.start()

        # latest snapshot wins
        await client.publish("analytics.request.account_health", {"account_id": "ic_demo_5"})
        await _wait_for(lambda: len(responses) >= 1, timeout=3.0)
        body = responses[0].payload
        assert body["ok"] is True
        assert body["result"]["equity"] == 98_000.0
        assert body["result"]["dd_total_pct"] == 2.0

        # unknown account → None result (ok)
        await client.publish("analytics.request.account_health", {"account_id": "nope"})
        await _wait_for(lambda: len(responses) >= 2, timeout=3.0)
        assert responses[1].payload["ok"] is True
        assert responses[1].payload["result"] is None

        await wg.stop()
        await client.close()


@pytest.mark.asyncio
async def test_winglet_open_risk_request(engines) -> None:
    analytics, journals = engines
    with Session(journals) as s:
        for i, (risk, status) in enumerate([(250.0, "open"), (250.0, "open"), (999.0, "closed")]):
            s.add(
                Trade(
                    trade_id=f"or{i}",
                    instance_id="v2-btc-simpel.18001.ic_demo_5.v10c5",
                    account_id="ic_demo_5",
                    account_type="demo",
                    magic=18001002,
                    instrument="BTCUSD",
                    direction="long",
                    entry_time=datetime(2026, 6, 4, 9, i, tzinfo=UTC),
                    entry_price=67000.0,
                    entry_size_lots=0.1,
                    stop_price=66800.0,
                    target_price=67400.0,
                    risk_at_entry_usd=risk,
                    target_at_entry_usd=risk * 2,
                    rr_at_entry=2.0,
                    status=status,
                )
            )
        s.commit()

    async with _running_server():
        client = BusClient(name="t-or", url=_TEST_URL)
        await client.connect()
        responses: list[MessageEnvelope] = []

        async def on_resp(env: MessageEnvelope) -> None:
            responses.append(env)

        await client.subscribe("analytics.request.open_risk.response", on_resp)
        wg = AnalyticsWinglet(
            analytics_engine=analytics, journals_engine=journals, bus_url=_TEST_URL
        )
        await wg.start()

        await client.publish("analytics.request.open_risk", {"account_id": "ic_demo_5"})
        await _wait_for(lambda: len(responses) >= 1, timeout=3.0)
        body = responses[0].payload
        assert body["ok"] is True
        assert body["result"]["account_id"] == "ic_demo_5"
        assert body["result"]["open_risk_usd"] == 500.0  # 2 open × 250; closed excluded

        await wg.stop()
        await client.close()


@pytest.mark.asyncio
async def test_winglet_compliance_caps_request(engines) -> None:
    from modules.prop_demo_manager.rules import ComplianceRules

    analytics, journals = engines
    rules = ComplianceRules(
        name="crypto-24-7",
        max_daily_dd_pct=5.0,
        safety_margin_daily_dd_pct=4.5,
        max_total_dd_pct=10.0,
        safety_margin_total_dd_pct=9.5,
        total_dd_anchor="initial_balance",
        max_open_risk_pct=4.0,
    )
    async with _running_server():
        client = BusClient(name="t-caps", url=_TEST_URL)
        await client.connect()
        responses: list[MessageEnvelope] = []

        async def on_resp(env: MessageEnvelope) -> None:
            responses.append(env)

        await client.subscribe("analytics.request.compliance_caps.response", on_resp)
        wg = AnalyticsWinglet(
            analytics_engine=analytics,
            journals_engine=journals,
            compliance_rules=rules,
            bus_url=_TEST_URL,
        )
        await wg.start()

        await client.publish("analytics.request.compliance_caps", {})
        await _wait_for(lambda: len(responses) >= 1, timeout=3.0)
        body = responses[0].payload
        assert body["ok"] is True
        r = body["result"]
        assert r["daily_dd_threshold_pct"] == 4.5  # safety margin wins over max
        assert r["total_dd_threshold_pct"] == 9.5
        assert r["max_open_risk_pct"] == 4.0
        assert r["total_dd_anchor"] == "initial_balance"
        assert r["risk_base_usd"] == 100000.0

        await wg.stop()
        await client.close()


@pytest.mark.asyncio
async def test_winglet_compliance_caps_none_without_rules(engines) -> None:
    analytics, journals = engines
    async with _running_server():
        client = BusClient(name="t-caps2", url=_TEST_URL)
        await client.connect()
        responses: list[MessageEnvelope] = []

        async def on_resp(env: MessageEnvelope) -> None:
            responses.append(env)

        await client.subscribe("analytics.request.compliance_caps.response", on_resp)
        wg = AnalyticsWinglet(
            analytics_engine=analytics, journals_engine=journals, bus_url=_TEST_URL
        )
        await wg.start()
        await client.publish("analytics.request.compliance_caps", {})
        await _wait_for(lambda: len(responses) >= 1, timeout=3.0)
        assert responses[0].payload["ok"] is True
        assert responses[0].payload["result"] is None
        await wg.stop()
        await client.close()


@pytest.mark.asyncio
async def test_winglet_unsupported_query_returns_error(engines) -> None:
    analytics, journals = engines
    async with _running_server():
        client = BusClient(name="t4", url=_TEST_URL)
        await client.connect()
        responses: list[MessageEnvelope] = []

        async def on_resp(env: MessageEnvelope) -> None:
            responses.append(env)

        await client.subscribe("analytics.request.bogus.response", on_resp)

        wg = AnalyticsWinglet(
            analytics_engine=analytics, journals_engine=journals, bus_url=_TEST_URL
        )
        await wg.start()

        await client.publish("analytics.request.bogus", {})
        await _wait_for(lambda: len(responses) >= 1, timeout=2.0)
        assert responses[0].payload["ok"] is False
        assert "unsupported" in responses[0].payload["error"]["message"]

        await wg.stop()
        await client.close()


@pytest.mark.asyncio
async def test_winglet_strategies_problems_reports_rejected_templates(engines, monkeypatch) -> None:
    """The cockpit asks "why is my strategy missing" — the answer must be a payload."""
    analytics, journals = engines
    from types import SimpleNamespace

    from modules.strategy_harness.bundled import TemplateProblem, TemplateScan

    fake = TemplateScan(root="C:/strategies")
    fake.loaded["good-strategy"] = SimpleNamespace(  # type: ignore[assignment]
        module_json=SimpleNamespace(name="good-strategy"), template_path=Path("C:/strategies/good")
    )
    fake.problems.append(
        TemplateProblem(
            folder="broken",
            path="C:/strategies/broken",
            strategy_id=None,
            reason="default_config.json schema invalid: regime_filter — Extra inputs",
            detail="raw",
        )
    )
    monkeypatch.setattr("modules.strategy_harness.bundled.scan_templates", lambda *a, **k: fake)

    async with _running_server():
        client = BusClient(name="t-problems", url=_TEST_URL)
        await client.connect()
        responses: list[MessageEnvelope] = []

        async def on_resp(env: MessageEnvelope) -> None:
            responses.append(env)

        await client.subscribe("analytics.request.strategies_problems.response", on_resp)
        wg = AnalyticsWinglet(
            analytics_engine=analytics, journals_engine=journals, bus_url=_TEST_URL
        )
        await wg.start()
        await client.publish("analytics.request.strategies_problems", {})
        await _wait_for(lambda: len(responses) >= 1, timeout=3.0)

        payload = responses[0].payload
        assert payload["ok"] is True
        assert payload["result"]["loaded"] == ["good-strategy"]
        assert payload["result"]["problems"][0]["folder"] == "broken"
        assert "regime_filter" in payload["result"]["problems"][0]["reason"]

        await wg.stop()
        await client.close()
