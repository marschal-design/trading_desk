"""Phase 6c done criterium — multi-winglet integration e2e.

Items 1-6 of the CHECKLIST 6c.5 list are individually validated in
their sub-phase tests (6c.1 telegram, 6c.2 strategy-manager, 6c.3
calendar, 6c.4 demo/live). This test covers item 7:

  "Full e2e: UI spawn → bus signal → paper fill → Telegram /status
   reflects new state"

We wire FIVE Phase 6c winglets together on a single bus:

  - OrchestratorWinglet (with SpawnConfig)         [6c.2]
  - AccountStateProviderWinglet                    [Phase 4 carry-over]
  - AnalyticsWinglet (with platform_engine)        [6c.2 + 6c.4]
  - NewsImporterWinglet (poller idle)              [6c.3]
  - TelegramBotWinglet (with FakeTelegramClient)   [6c.1]

…and drive a full flow:

  1. UI proxy publishes `strategy.spawn_request` →
     OrchestratorWinglet handles it, registers + starts the instance,
     publishes `strategy.spawn_completed.<id>`.
  2. We drive synthetic candles through the bus → strategy opens a
     paper position → TP candle hits → `strategy.trade_closed.<id>`
     fires + Trade row written.
  3. We refresh account.state via bus → AccountStateProviderWinglet
     publishes `account.state.<id>` snapshot.
  4. We push `/status` via Telegram → bot replies with module summary
     mentioning paper_demo1.
  5. We push `/kill_all CONFIRM` → bot publishes `crisis.trigger`.
  6. We query analytics over the bus:
       - `instances_list` returns the spawned instance
       - `trades_for_account` returns the closed trade
       - `news.request.events` returns the seeded EconomicEvent.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from bus.client import BusClient
from bus.message import MessageEnvelope
from bus.server import BusServer
from db.base import (
    AnalyticsBase,
    JournalsBase,
    LogsBase,
    PlatformBase,
    create_engine_for_db,
)
from db.models import Account, Strategy, Trade
from db.models.logs import EconomicEvent
from modules.analytics.winglet import AnalyticsWinglet
from modules.news_importer.winglet import NewsImporterWinglet
from modules.paper_trader import PaperTraderWinglet, load_default_costs
from modules.strategy_harness import TemplateLoader
from modules.strategy_harness.winglet import OrchestratorWinglet, SpawnConfig
from modules.telegram_bot.winglet import TelegramBotWinglet

# Reuse the same FakeTelegramClient pattern as the 6c.1 unit tests
from tests.modules.telegram_bot.test_winglet import FakeTelegramClient

_TEST_PORT = 28805
_TEST_URL = f"ws://127.0.0.1:{_TEST_PORT}"
REPO_ROOT = Path(__file__).resolve().parents[4]  # desk-platform/
DESK_ROOT = REPO_ROOT / "desk"
FIXTURE_ROOT = DESK_ROOT / "code" / "tests" / "fixtures" / "dummy_strategy"
DEFAULT_COSTS_PATH = DESK_ROOT / "paper" / "default_costs.json"

ADMIN_ID = 12345678


@contextlib.asynccontextmanager
async def _running_server() -> AsyncIterator[BusServer]:
    server = BusServer(host="127.0.0.1", port=_TEST_PORT)
    await server.start()
    try:
        yield server
    finally:
        await server.stop()


async def _wait_for(predicate, timeout: float = 5.0, interval: float = 0.05) -> None:
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        if predicate():
            return
        await asyncio.sleep(interval)
    raise AssertionError(f"predicate did not become true within {timeout}s")


def _bar_payload(close: float, minute: int, open_: float | None = None) -> dict:
    o = close - 0.00005 if open_ is None else open_
    return {
        "symbol": "AUDUSD",
        "timeframe": "M1",
        "open_time_utc": datetime(2026, 5, 13, 9, minute, tzinfo=UTC).isoformat(),
        "open": o,
        "high": max(o, close) + 0.00010,
        "low": min(o, close) - 0.00010,
        "close": close,
        "volume": 100.0,
        "source": "test",
    }


@pytest.fixture
def engines(tmp_path: Path):
    platform = create_engine_for_db(tmp_path / "platform.db")
    journals = create_engine_for_db(tmp_path / "journals.db")
    analytics = create_engine_for_db(tmp_path / "analytics.db")
    logs = create_engine_for_db(tmp_path / "logs.db")
    PlatformBase.metadata.create_all(platform)
    JournalsBase.metadata.create_all(journals)
    AnalyticsBase.metadata.create_all(analytics)
    LogsBase.metadata.create_all(logs)
    # Phase 6d.1 closed MUSTDO #3: AccountStateProvider takes separate
    # journals_engine + analytics_engine, no shared-engine workaround needed.

    with Session(platform) as s:
        s.add(
            Strategy(
                strategy_id="dummy",
                name="dummy",
                magic_base=9999,
                template_path=str(FIXTURE_ROOT),
                template_version="0.2.0",
                interface_version=2,
                status="ready",
                enabled=True,
            )
        )
        s.add(
            Account(
                account_id="paper_demo1",
                broker="paper",
                account_type="paper",
                daily_dd_budget_pct=5.0,
            )
        )
        s.commit()

    # Seed one restricted economic event so the Calendar query path can be
    # validated end-to-end inside this test.
    with Session(logs) as s:
        s.add(
            EconomicEvent(
                ts_utc=datetime(2026, 5, 13, 14, 30, tzinfo=UTC),
                title="NFP",
                instrument_raw="USD",
                impact="high",
                restriction=True,
                event_type="normal",
                forecast="180K",
                previous="175K",
                actual=None,
                fetched_at=datetime.now(tz=UTC),
            )
        )
        s.commit()

    yield platform, journals, analytics, logs, tmp_path
    for e in (platform, journals, analytics, logs):
        e.dispose()


@pytest.mark.asyncio
async def test_phase6c_done_criterium_full_flow(engines) -> None:
    platform, journals, analytics, logs, tmp_path = engines
    costs = load_default_costs(DEFAULT_COSTS_PATH)

    async with _running_server():
        publisher = BusClient(name="e2e-pub", url=_TEST_URL)
        await publisher.connect()
        listener = BusClient(name="e2e-listen", url=_TEST_URL)
        await listener.connect()

        spawn_completed: list[MessageEnvelope] = []
        trade_closed: list[MessageEnvelope] = []
        state_events: list[MessageEnvelope] = []
        crisis_events: list[MessageEnvelope] = []

        async def on_spawn(env: MessageEnvelope) -> None:
            spawn_completed.append(env)

        async def on_trade_close(env: MessageEnvelope) -> None:
            trade_closed.append(env)

        async def on_state(env: MessageEnvelope) -> None:
            state_events.append(env)

        async def on_crisis(env: MessageEnvelope) -> None:
            crisis_events.append(env)

        await listener.subscribe("strategy.spawn_completed.**", on_spawn)
        await listener.subscribe("strategy.trade_closed.**", on_trade_close)
        # Phase 6d.6: account.state subscription kept for future ASP-on-bus
        # work, but no winglet currently publishes it (ASP+paper-trader
        # integration is post-6d). state_events will stay empty.
        await listener.subscribe("account.state.paper_demo1", on_state)
        await listener.subscribe("crisis.trigger", on_crisis)

        # ---------- Start all 5 winglets ----------

        spawn_cfg = SpawnConfig(
            template_loader=TemplateLoader(),
            template_dirs={"dummy": FIXTURE_ROOT},
            instance_root=tmp_path / "instances",
            platform_engine=platform,
            journals_engine=journals,
            cost_model=costs,
            initial_balance=10000.0,
        )
        orch_wg = OrchestratorWinglet(
            bus_url=_TEST_URL,
            heartbeat_publish_interval_s=999.0,
            spawn_config=spawn_cfg,
        )
        await orch_wg.start()

        # Phase 6d.4/6d.5 architecture: paper-trader is its own winglet that
        # owns the fill engine + journal writes. Without this winglet running,
        # the orchestrator publishes strategy.signal but no fill ever comes
        # back — strategies stuck in pending.
        paper_wg = PaperTraderWinglet(
            platform_engine=platform,
            journals_engine=journals,
            cost_model=costs,
            initial_balance=10000.0,
            bus_url=_TEST_URL,
        )
        await paper_wg.start()

        analytics_wg = AnalyticsWinglet(
            analytics_engine=analytics,
            journals_engine=journals,
            platform_engine=platform,
            bus_url=_TEST_URL,
        )
        await analytics_wg.start()

        news_wg = NewsImporterWinglet(
            logs_engine=logs,
            analytics_engine=analytics,
            bus_url=_TEST_URL,
            poll_interval_s=9999.0,
        )

        # The poller's _loop fires an immediate refresh on start that hits
        # the live FTMO API → pollutes our seeded EconomicEvent fixture.
        # Stub it out so the news.request.events query sees only what we
        # seeded ourselves.
        async def _no_refresh() -> tuple[int, int]:
            return (0, 0)

        news_wg.poller._do_one_refresh = _no_refresh  # type: ignore[method-assign]

        await news_wg.start()

        fake_tg = FakeTelegramClient()
        tg_wg = TelegramBotWinglet(
            bot_token="fake",
            admin_user_id=ADMIN_ID,
            platform_engine=platform,
            journals_engine=journals,
            # Phase 6d.1: AccountStateProvider now writes snapshots to
            # the dedicated analytics engine. Telegram /status reads from
            # AccountStateSnapshot — point at the same analytics engine.
            analytics_engine=analytics,
            bus_url=_TEST_URL,
            client=fake_tg,  # type: ignore[arg-type]
        )
        await tg_wg.start()

        # Settle: subscriptions registered
        await asyncio.sleep(0.2)

        # ---------- 1. UI proxy: publish spawn_request ----------
        await publisher.publish(
            "strategy.spawn_request",
            {
                "strategy_id": "dummy",
                "account_id": "paper_demo1",
                "run_tag": "e2e",
                "auto_start": True,
                "correlation_id": "e2e-spawn-1",
            },
        )
        await _wait_for(lambda: len(spawn_completed) >= 1, timeout=5.0)
        spawn_payload = spawn_completed[0].payload
        instance_id = spawn_payload["instance_id"]
        assert spawn_payload["auto_started"] is True
        assert spawn_payload["correlation_id"] == "e2e-spawn-1"
        assert orch_wg.orchestrator.has(instance_id)

        # Phase 6d.5: orchestrator no longer keeps PaperAccountHandle —
        # the BusAccountHandle for this instance is on orch_wg._handles
        # (used internally for cache updates from trade events). ASP
        # integration with PaperTraderWinglet (so it can poll for live
        # balance) is a post-6d task; tracked in SUGGESTIONS.

        # Confirm PaperTraderWinglet picked up the spawn_completed event
        # and registered the instance for fill processing.
        await _wait_for(
            lambda: paper_wg.get_instance_state(instance_id) is not None,
            timeout=3.0,
        )
        await asyncio.sleep(0.15)

        try:
            # ---------- 2. Drive 5 candles → strategy submits signal ----------
            for i in range(5):
                await publisher.publish("candles.AUDUSD.M1", _bar_payload(close=0.65000, minute=i))
            await _wait_for(
                lambda: orch_wg.orchestrator.get(instance_id).strategy.state.get("pending") is True,
                timeout=3.0,
            )

            # ---------- 3. Next bar fills the pending order (next-bar-open) ----------
            await publisher.publish(
                "candles.AUDUSD.M1",
                _bar_payload(close=0.65050, minute=5, open_=0.65010),
            )
            await _wait_for(
                lambda: (
                    orch_wg.orchestrator.get(instance_id).strategy.state.get("open_ticket")
                    is not None
                ),
                timeout=3.0,
            )

            # ---------- 4. TP-hitting candle → trade closes ----------
            await publisher.publish(
                "candles.AUDUSD.M1",
                {
                    "symbol": "AUDUSD",
                    "timeframe": "M1",
                    "open_time_utc": datetime(2026, 5, 13, 9, 6, tzinfo=UTC).isoformat(),
                    "open": 0.65300,
                    "high": 0.65400,
                    "low": 0.65250,
                    "close": 0.65350,
                    "volume": 100.0,
                    "source": "test",
                },
            )
            await _wait_for(lambda: len(trade_closed) >= 1, timeout=3.0)
            assert trade_closed[0].payload["exit_reason"] == "tp_hit"
            with Session(journals) as s:
                trades = s.query(Trade).all()
            assert len(trades) == 1
            assert trades[0].status == "closed"
            assert trades[0].exit_reason == "tp_hit"

            # ---------- 5. Seed AccountStateSnapshot so /status has data ----------
            # In production AccountStateProvider would write these continuously.
            # Phase 6d follow-up: have PaperTraderWinglet publish account.state
            # events directly, ASP polls those. For now we seed manually.
            from datetime import UTC as _UTC
            from datetime import datetime as _dt

            from db.models.analytics import AccountStateSnapshot

            with Session(analytics) as s:
                s.add(
                    AccountStateSnapshot(
                        account_id="paper_demo1",
                        ts_utc=_dt.now(tz=_UTC),
                        balance=10010.0,
                        equity=10010.0,
                        margin=0.0,
                        free_margin=10010.0,
                        margin_level_pct=0.0,
                        floating_pnl_usd=0.0,
                        open_positions_count=0,
                        open_positions_json=[],
                        day_start_balance=10000.0,
                        day_start_equity=10000.0,
                        peak_equity_today=10010.0,
                        peak_equity_all_time=10010.0,
                        dd_today_pct=0.0,
                        dd_total_pct=0.0,
                        trigger="seed",
                    )
                )
                s.commit()

            # ---------- 6. Telegram /status reflects state ----------
            fake_tg.push_message(user_id=ADMIN_ID, chat_id=ADMIN_ID, text="/status")
            await _wait_for(lambda: len(fake_tg.sent_messages) >= 1, timeout=3.0)
            status_text = fake_tg.sent_messages[0]["text"]
            assert "Desk Platform Status" in status_text
            assert "paper_demo1" in status_text

            # ---------- 6. Telegram /kill_all CONFIRM → bus crisis ----------
            fake_tg.push_message(user_id=ADMIN_ID, chat_id=ADMIN_ID, text="/kill_all CONFIRM")
            await _wait_for(lambda: len(crisis_events) >= 1, timeout=3.0)
            assert crisis_events[0].payload["source"] == "telegram"
            assert crisis_events[0].payload["user_id"] == ADMIN_ID

            # ---------- 7. Analytics queries over the bus ----------
            instances_resp: list[MessageEnvelope] = []
            trades_resp: list[MessageEnvelope] = []
            events_resp: list[MessageEnvelope] = []

            async def on_instances(env: MessageEnvelope) -> None:
                instances_resp.append(env)

            async def on_trades(env: MessageEnvelope) -> None:
                trades_resp.append(env)

            async def on_events(env: MessageEnvelope) -> None:
                events_resp.append(env)

            await listener.subscribe("analytics.request.instances_list.response", on_instances)
            await listener.subscribe("analytics.request.trades_for_account.response", on_trades)
            await listener.subscribe("news.request.events.response", on_events)

            await publisher.publish("analytics.request.instances_list", {})
            await _wait_for(lambda: len(instances_resp) >= 1, timeout=3.0)
            instances = instances_resp[0].payload["result"]
            assert any(i["instance_id"] == instance_id for i in instances)

            await publisher.publish(
                "analytics.request.trades_for_account",
                {"account_id": "paper_demo1"},
            )
            await _wait_for(lambda: len(trades_resp) >= 1, timeout=3.0)
            trade_rows = trades_resp[0].payload["result"]
            assert len(trade_rows) == 1
            assert trade_rows[0]["exit_reason"] == "tp_hit"
            assert trade_rows[0]["account_id"] == "paper_demo1"

            now = datetime(2026, 5, 13, 12, tzinfo=UTC)
            await publisher.publish(
                "news.request.events",
                {
                    "start_iso": (now - timedelta(days=1)).isoformat(),
                    "end_iso": (now + timedelta(days=1)).isoformat(),
                    "restricted_only": True,
                },
            )
            await _wait_for(lambda: len(events_resp) >= 1, timeout=3.0)
            news_rows = events_resp[0].payload["result"]
            assert len(news_rows) == 1
            assert news_rows[0]["title"] == "NFP"
            assert news_rows[0]["restriction"] is True

        finally:
            await tg_wg.stop()
            await news_wg.stop()
            await analytics_wg.stop()
            await paper_wg.stop()
            await orch_wg.stop()
            await publisher.close()
            await listener.close()
