"""Dev runner — boots the platform behind the UI for 6d.2 runtime validation.

Spins up:
  - BusServer on 127.0.0.1:7777
  - PaperTraderWinglet (started BEFORE orchestrator so its state-recovery
    republish reaches the orchestrator subscription — addresses A10 from
    Phase 6e.1 audit)
  - OrchestratorWinglet (with SpawnConfig — accepts strategy.spawn_request)
  - AnalyticsWinglet (strategies/accounts/instances/trades + strategy_stats)
  - NewsImporterWinglet (poller stubbed — does NOT hit live FTMO API)
  - Optionally: auto-spawn one paper instance — paper-trader handles fills
    via bus, no per-instance ASP winglet needed (paper-as-statistics per
    6e.1 decision: no balance/equity tracked, only R-multiple aggregates
    surfaced via analytics `strategy_stats` query).

Run:
  cd desk/code
  .venv/Scripts/python.exe -m scripts.dev_runner --auto-spawn

DB files are created in a temp dir per session (printed at startup).
Seeded data: one Strategy ("dummy") + one Account ("sample_paper").
One EconomicEvent so the Calendar tab has a row to render.

NOT for production. NOT secure. Local dev only.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import signal
import sys
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy.orm import Session

# Add repo root so we can import the package modules
_HERE = Path(__file__).resolve().parent
_CODE_ROOT = _HERE.parent
sys.path.insert(0, str(_CODE_ROOT))
# Phase 7+: `desk/` on path so `strategies._shared.<helper>` resolves for templates
# that declare `shared_library_deps`. `_CODE_ROOT.parent` = `desk/`.
sys.path.insert(0, str(_CODE_ROOT.parent))

# ruff: noqa: E402 — sys.path tweak must come before package imports
from bus.client import BusClient
from bus.server import BusServer
from db.models import Account, Strategy
from db.models.analytics import AccountStateSnapshot
from db.models.journals import Trade
from db.models.logs import EconomicEvent
from modules.analytics.winglet import AnalyticsWinglet
from modules.news_importer.winglet import NewsImporterWinglet
from modules.paper_trader import PaperTraderWinglet, load_default_costs
from modules.quote_importer import QuoteImporterWinglet
from modules.strategy_harness import TemplateLoader
from modules.strategy_harness.winglet import OrchestratorWinglet, SpawnConfig
from tests.helpers.db import make_prod_engines

_log = logging.getLogger("dev_runner")

REPO_ROOT = _CODE_ROOT.parent.parent
DESK_ROOT = REPO_ROOT / "desk"
FIXTURE_ROOT = DESK_ROOT / "code" / "tests" / "fixtures" / "dummy_strategy"
DEFAULT_COSTS_PATH = DESK_ROOT / "paper" / "default_costs.json"

BUS_HOST = "127.0.0.1"
BUS_PORT = 7777
BUS_URL = f"ws://{BUS_HOST}:{BUS_PORT}"


def _seed_db(engines) -> None:  # noqa: ANN001
    """Seed minimum data for the UI tabs to have something to render."""
    now = datetime.now(tz=UTC)
    with Session(engines.platform) as s:
        s.add(
            Strategy(
                strategy_id="dummy",
                name="dummy",
                magic_base=9999,
                template_path=str(FIXTURE_ROOT),
                template_version="0.1.0",
                interface_version=1,
                status="ready",
                enabled=True,
            )
        )
        # paper account for the auto-spawn test
        s.add(
            Account(
                account_id="sample_paper",
                broker="paper",
                account_type="paper",
                daily_dd_budget_pct=5.0,
            )
        )
        # demo account so the Demo tab has something to render
        s.add(
            Account(
                account_id="sample_demo",
                broker="sample",
                account_type="demo",
                daily_dd_budget_pct=4.5,
            )
        )
        # live account so the Live tab also shows a populated dashboard
        s.add(
            Account(
                account_id="sample_live",
                broker="sample",
                account_type="live",
                daily_dd_budget_pct=2.0,
            )
        )
        s.commit()

    # Seed account-state snapshots for the demo + live accounts so their
    # equity cards have data (the auto-spawned paper instance gets its
    # snapshots from the live ASP winglet — these two are static).
    with Session(engines.analytics) as s:
        for acc, balance, equity, dd in (
            ("sample_demo", 100_000.0, 100_125.50, 0.30),
            ("sample_live", 50_000.0, 49_750.25, 1.20),
        ):
            s.add(
                AccountStateSnapshot(
                    account_id=acc,
                    ts_utc=now,
                    balance=balance,
                    equity=equity,
                    margin=0.0,
                    free_margin=equity,
                    margin_level_pct=0.0,
                    floating_pnl_usd=equity - balance,
                    open_positions_count=0,
                    open_positions_json=[],
                    day_start_balance=balance,
                    day_start_equity=balance,
                    peak_equity_today=max(balance, equity),
                    peak_equity_all_time=max(balance, equity),
                    dd_today_pct=dd,
                    dd_total_pct=dd,
                    trigger="seed",
                )
            )
        s.commit()

    # Seed a couple of closed trades for sample_demo so the Demo tab's
    # recent trades table renders rows (and the signed-pnl formatting
    # can be visually validated with both wins and losses).
    with Session(engines.journals) as s:
        for i, (instr, direction, pnl, r, reason) in enumerate(
            [
                ("AUDUSD", "long", 87.50, 1.75, "tp_hit"),
                ("EURUSD", "short", -42.30, -0.85, "sl_hit"),
                ("GBPUSD", "long", 124.10, 2.48, "tp_hit"),
            ]
        ):
            s.add(
                Trade(
                    trade_id=f"seed-{i}",
                    instance_id="audusd-asia.1006.sample_demo.run1",
                    account_id="sample_demo",
                    account_type="demo",
                    magic=1006,
                    instrument=instr,
                    direction=direction,
                    entry_time=now - timedelta(hours=24 - i * 6),
                    entry_price=1.0 if direction == "long" else 1.1,
                    entry_size_lots=0.10,
                    stop_price=0.99,
                    target_price=1.02,
                    risk_at_entry_usd=50.0,
                    target_at_entry_usd=100.0,
                    rr_at_entry=2.0,
                    exit_time=now - timedelta(hours=24 - i * 6 - 1),
                    exit_price=1.005,
                    exit_reason=reason,
                    r_multiple=r,
                    pnl_usd=pnl,
                    pnl_pct_account=pnl / 100_000 * 100,
                    costs_usd=1.40,
                    status="closed",
                )
            )
        s.commit()

    # One restricted event in the visible 14d window so the Calendar tab has
    # a row (helps validate restricted-row styling).
    with Session(engines.logs) as s:
        s.add(
            EconomicEvent(
                ts_utc=now + timedelta(hours=4),
                title="NFP (dev_runner seeded)",
                instrument_raw="USD",
                impact="high",
                restriction=True,
                event_type="normal",
                forecast="180K",
                previous="175K",
                actual=None,
                fetched_at=now,
            )
        )
        s.add(
            EconomicEvent(
                ts_utc=now - timedelta(hours=2),
                title="EU Trade Balance (dev_runner seeded)",
                instrument_raw="EUR",
                impact="medium",
                restriction=False,
                event_type="normal",
                forecast=None,
                previous="20B",
                actual="18B",
                fetched_at=now,
            )
        )
        s.commit()


async def _synthetic_state_publisher(stop_event: asyncio.Event) -> None:
    """Publish synthetic account.state events for the static demo+live accounts.

    Paper accounts have no account.state.* by design (paper-as-statistics
    decision, Phase 6e.1 — see AUDIT.md A2/A3). The static seeded demo +
    live accounts (sample_demo, sample_live) also have no live feeder in
    dev — they exist only as platform.db rows and analytics.db snapshot
    rows. The UI's equity card reads from busStore (live event-fed), not
    from DB. So without this publisher the equity card would forever show
    "Waiting for account.state.<id>...".

    Publishes every 5s with a tiny pseudo-random walk on equity so the
    user sees the card visually update.
    """
    import random

    client = BusClient(name="dev-runner-synth-state", url=BUS_URL)
    await client.connect()

    accounts = [
        {"account_id": "sample_demo", "balance": 100_000.0, "equity": 100_125.50, "dd": 0.30},
        {"account_id": "sample_live", "balance": 50_000.0, "equity": 49_750.25, "dd": 1.20},
    ]
    try:
        while not stop_event.is_set():
            now = datetime.now(tz=UTC)
            for acc in accounts:
                # Small random walk on equity (±$20)
                acc["equity"] += random.uniform(-20.0, 20.0)
                floating = acc["equity"] - acc["balance"]
                await client.publish(
                    f"account.state.{acc['account_id']}",
                    {
                        "account_id": acc["account_id"],
                        "ts_utc": now.isoformat(),
                        "balance": acc["balance"],
                        "equity": round(acc["equity"], 2),
                        "margin": 0.0,
                        "free_margin": acc["equity"],
                        "margin_level_pct": 0.0,
                        "floating_pnl_usd": round(floating, 2),
                        "open_positions_count": 0,
                        "open_positions": [],
                        "day_start_balance": acc["balance"],
                        "day_start_equity": acc["balance"],
                        "peak_equity_today": max(acc["balance"], acc["equity"]),
                        "peak_equity_all_time": max(acc["balance"], acc["equity"]),
                        "dd_today_pct": acc["dd"],
                        "dd_total_pct": acc["dd"],
                        "trigger": "synthetic",
                    },
                )
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop_event.wait(), timeout=5.0)
    finally:
        await client.close()


async def _auto_spawn_paper(orch_wg: OrchestratorWinglet) -> str:
    """Publish strategy.spawn_request via a separate bus client + return the
    resulting instance_id once orchestrator confirms spawn_completed.
    """
    publisher = BusClient(name="dev-runner-spawn", url=BUS_URL)
    await publisher.connect()
    completed: list[dict] = []

    async def on_done(env) -> None:  # noqa: ANN001
        completed.append(env.payload)

    listener = BusClient(name="dev-runner-listen", url=BUS_URL)
    await listener.connect()
    await listener.subscribe("strategy.spawn_completed.**", on_done)

    await asyncio.sleep(0.2)

    await publisher.publish(
        "strategy.spawn_request",
        {
            "strategy_id": "dummy",
            "account_id": "sample_paper",
            "run_tag": "dev",
            "auto_start": True,
            "correlation_id": "dev-runner-1",
        },
    )

    deadline = asyncio.get_event_loop().time() + 5.0
    while asyncio.get_event_loop().time() < deadline:
        if completed:
            break
        await asyncio.sleep(0.1)
    if not completed:
        _log.warning("spawn_request did not complete within 5s — paper instance NOT spawned")
        await publisher.close()
        await listener.close()
        return ""

    instance_id = completed[0]["instance_id"]
    _log.info("paper instance spawned: %s", instance_id)
    await publisher.close()
    await listener.close()
    return instance_id


async def main(*, auto_spawn: bool) -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(name)-30s %(levelname)-7s %(message)s",
    )

    # Use a fresh temp dir per session — no state leaks across reboots.
    tmp = Path(tempfile.mkdtemp(prefix="desk_dev_runner_"))
    _log.info("using DB dir: %s", tmp)

    engines = make_prod_engines(tmp)
    _seed_db(engines)
    _log.info(
        "seeded: Strategy(dummy), Accounts(sample_paper paper, sample_demo demo, "
        "sample_live live), 2 EconomicEvents, 3 closed Trades for sample_demo, "
        "static snapshots for demo+live accounts"
    )

    costs = load_default_costs(DEFAULT_COSTS_PATH)

    server = BusServer(host=BUS_HOST, port=BUS_PORT)
    await server.start()
    _log.info("BusServer listening on %s", BUS_URL)

    # PaperTraderWinglet — start BEFORE orchestrator. Rationale (A10 from
    # 6e.1 audit): paper-trader runs state-recovery republish (open trades →
    # `strategy.trade_opened.*`) in on_start. If the orchestrator subscription
    # isn't live yet, those events get dropped and strategies lose their
    # open-position cache on restart. Starting paper-trader first means the
    # orchestrator boots clean: nothing-to-replay in this dev session, but
    # the prod startup ordering (scripts/desk_run.py, A7) is encoded here too.
    paper_wg = PaperTraderWinglet(
        platform_engine=engines.platform,
        journals_engine=engines.journals,
        cost_model=costs,
        initial_balance=10000.0,
        bus_url=BUS_URL,
    )
    await paper_wg.start()
    _log.info("PaperTraderWinglet started")

    # Quote-importer — synth quote stream from candles. MUST start before
    # the orchestrator so BusAccountHandle caches are warm at spawn time
    # (Phase 7+ sub-7d).
    quote_wg = QuoteImporterWinglet(
        analytics_engine=engines.analytics,
        cost_model=costs,
        bus_url=BUS_URL,
    )
    await quote_wg.start()
    _log.info("QuoteImporterWinglet started")

    # Orchestrator — accepts spawn_request, hosts strategy instances
    spawn_cfg = SpawnConfig(
        template_loader=TemplateLoader(),
        template_dirs={"dummy": FIXTURE_ROOT},
        instance_root=tmp / "instances",
        platform_engine=engines.platform,
        journals_engine=engines.journals,
        cost_model=costs,
        initial_balance=10000.0,
    )
    orch_wg = OrchestratorWinglet(
        bus_url=BUS_URL,
        heartbeat_publish_interval_s=10.0,
        spawn_config=spawn_cfg,
    )
    await orch_wg.start()
    _log.info("OrchestratorWinglet started")

    # Analytics — query handler for strategies/accounts/instances/trades
    analytics_wg = AnalyticsWinglet(
        analytics_engine=engines.analytics,
        journals_engine=engines.journals,
        platform_engine=engines.platform,
        bus_url=BUS_URL,
    )
    await analytics_wg.start()
    _log.info("AnalyticsWinglet started")

    # News importer — poller stubbed so we don't hit the live FTMO API
    news_wg = NewsImporterWinglet(
        logs_engine=engines.logs,
        analytics_engine=engines.analytics,
        bus_url=BUS_URL,
        poll_interval_s=9999.0,
    )

    async def _no_refresh() -> tuple[int, int]:
        return (0, 0)

    news_wg.poller._do_one_refresh = _no_refresh  # type: ignore[method-assign]
    await news_wg.start()
    _log.info("NewsImporterWinglet started (poller stubbed)")

    if auto_spawn:
        instance_id = await _auto_spawn_paper(orch_wg)
        if instance_id:
            _log.info(
                "paper instance live: %s — paper-trader will fill its signals "
                "next-bar-open; analytics `strategy_stats` will surface R aggregates",
                instance_id,
            )

    # Synthetic state publisher for the static demo + live accounts. Paper
    # has no account.state.* stream by design (paper-as-statistics, 6e.1) —
    # use the analytics `strategy_stats` query in the Strategy Manager tab
    # to see paper performance.
    synth_stop = asyncio.Event()
    synth_task = asyncio.create_task(
        _synthetic_state_publisher(synth_stop),
        name="dev-runner-synth-state",
    )
    _log.info("synthetic account.state publisher started (sample_demo, sample_live)")

    _log.info(
        "READY - UI should now see live data. Ctrl-C to stop.\n"
        "  Home: 4 winglet LEDs green (paper-trader, orchestrator, analytics, news)\n"
        "  Strategy Manager: dummy strategy + sample_paper selectable; "
        "auto-spawned instance visible + start/stop buttons + Paper stats column\n"
        "  Calendar: 2 seeded events (restricted NFP red row + non-restricted EU)\n"
        "  Demo: sample_demo account dashboard + 3 historical trades (mix wins/losses)\n"
        "  Live: sample_live account dashboard with red border + LIVE MODE banner"
    )

    stop_event = asyncio.Event()

    def _on_signal() -> None:
        _log.info("shutdown signal received")
        stop_event.set()

    loop = asyncio.get_running_loop()
    # On Windows, signal handlers attached via add_signal_handler raise
    # NotImplementedError. Use try/except so the script still runs.
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, _on_signal)

    try:
        await stop_event.wait()
    except KeyboardInterrupt:
        pass
    finally:
        _log.info("stopping winglets...")
        synth_stop.set()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await synth_task
        await news_wg.stop()
        await analytics_wg.stop()
        await orch_wg.stop()
        await paper_wg.stop()
        await server.stop()
        engines.dispose_all()
        _log.info("bye")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--auto-spawn",
        action="store_true",
        help="Auto-spawn one paper instance via strategy.spawn_request at startup",
    )
    args = parser.parse_args()

    try:
        asyncio.run(main(auto_spawn=args.auto_spawn))
    except KeyboardInterrupt:
        sys.exit(0)
