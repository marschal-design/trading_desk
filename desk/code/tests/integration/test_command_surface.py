"""Command-surface integration test: UI → bus → handler → ack, on the real bootstrap.

`test_e2e_phase6c_done.py` proves a *strategy* can be spawned and fill a trade with a
fixture template. This test proves something narrower, aimed at the layer the
2026-11 hardening round touched:

  * the cockpit's own command set answers honestly (spawn / pause / resume / close /
    modify / despawn, each with a machine-readable reason),
  * the `account.state.<id>` payload the paper trader publishes can be rehydrated by
    `snapshot_from_payload` — the exact call the compliance gate makes. A missing key
    there dropped the snapshot and rejected every order with `account_state_missing`,
  * every strategy folder in the strategies directory is either loaded or explained,
  * a retried command with the same idempotency key does not execute twice.

The bootstrap is the production one (`make_prod_engines` + `ensure_paper_account` +
`ensure_registered` + bundled templates), so a test/production divergence shows up
here rather than in the cockpit.
"""

from __future__ import annotations

import asyncio
import contextlib
import socket
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from bus.client import BusClient
from bus.message import MessageEnvelope
from bus.server import BusServer
from db.models import Instance
from modules.account_state.models import snapshot_from_payload
from modules.analytics.winglet import AnalyticsWinglet
from modules.paper_trader import PaperTraderWinglet, load_default_costs
from modules.strategy_harness.bundled import (
    ensure_paper_account,
    ensure_registered,
    scan_templates,
    template_dirs,
)
from modules.strategy_harness.loader import TemplateLoader
from modules.strategy_harness.winglet import OrchestratorWinglet, SpawnConfig
from tests.helpers.db import make_prod_engines

REPO_ROOT = Path(__file__).resolve().parents[4]
DESK_ROOT = REPO_ROOT / "desk"
DEFAULT_COSTS_PATH = DESK_ROOT / "paper" / "default_costs.json"
INSTRUMENT = "AUDUSD"


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@contextlib.asynccontextmanager
async def _bus() -> AsyncIterator[str]:
    server = BusServer(host="127.0.0.1", port=_free_port())
    await server.start()
    try:
        yield f"ws://127.0.0.1:{server.port}"
    finally:
        await server.stop()


async def _wait_for(predicate: Callable[[], bool], timeout: float = 5.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.02)
    raise AssertionError(f"condition was not met within {timeout}s")


def _bar(close: float, minute: int, open_: float | None = None) -> dict:
    o = close - 0.00005 if open_ is None else open_
    return {
        "symbol": INSTRUMENT,
        "timeframe": "M1",
        "open_time_utc": datetime(2026, 11, 23, 9, minute, tzinfo=UTC).isoformat(),
        "open": o,
        "high": max(o, close) + 0.00010,
        "low": min(o, close) - 0.00010,
        "close": close,
        "volume": 100.0,
        "source": "test",
    }


@pytest.mark.integration
@pytest.mark.asyncio
async def test_the_cockpit_command_surface_end_to_end(tmp_path: Path) -> None:
    engines = make_prod_engines(tmp_path / "dbs")
    costs = load_default_costs(DEFAULT_COSTS_PATH)
    account_id = ensure_paper_account(engines.platform)
    registered = ensure_registered(engines.platform)
    scan = scan_templates()
    assert registered == sorted(scan.loaded)

    async with _bus() as url:
        ui = BusClient(name="ui", url=url)
        await ui.connect()
        account_states: list[MessageEnvelope] = []
        closed_trades: list[MessageEnvelope] = []

        async def on_account_state(envelope: MessageEnvelope) -> None:
            account_states.append(envelope)

        async def on_trade_closed(envelope: MessageEnvelope) -> None:
            closed_trades.append(envelope)

        await ui.subscribe("account.state.**", on_account_state)
        await ui.subscribe("strategy.trade_closed.**", on_trade_closed)
        paper = PaperTraderWinglet(
            platform_engine=engines.platform,
            journals_engine=engines.journals,
            cost_model=costs,
            bus_url=url,
        )
        analytics = AnalyticsWinglet(
            analytics_engine=engines.analytics,
            journals_engine=engines.journals,
            platform_engine=engines.platform,
            bus_url=url,
        )
        orch = OrchestratorWinglet(
            bus_url=url,
            heartbeat_publish_interval_s=999.0,
            spawn_config=SpawnConfig(
                template_loader=TemplateLoader(),
                template_dirs=template_dirs(),
                instance_root=tmp_path / "instances",
                platform_engine=engines.platform,
                journals_engine=engines.journals,
                cost_model=costs,
                initial_balance=10_000.0,
            ),
        )
        await analytics.start()
        await paper.start()
        await orch.start()
        try:
            # ---- catalogs --------------------------------------------------
            strategies = await ui.call("analytics.request.strategies_list", timeout_s=5.0)
            assert strategies.ok is True, strategies.raw
            assert len(strategies.result) == len(registered)

            problems = await ui.call("analytics.request.strategies_problems", timeout_s=5.0)
            assert problems.ok is True, problems.raw
            # A missing strategy is either loaded or explained — never silently gone.
            assert problems.result == scan.to_dict()

            # ---- spawn, and its idempotent retry --------------------------
            strategy_id = sorted(scan.loaded)[0]
            payload = {
                "strategy_id": strategy_id,
                "account_id": account_id,
                "run_tag": "itest",
                "auto_start": False,  # we drive the position ourselves, deterministically
            }
            spawned = await ui.call(
                "strategy.spawn_request", payload, timeout_s=60.0, idempotency_key="spawn-itest"
            )
            assert spawned.ok is True, spawned.raw
            instance_id = spawned.result["instance_id"]

            # A UI double-click must not spawn twice.
            replay = await ui.call(
                "strategy.spawn_request", payload, timeout_s=60.0, idempotency_key="spawn-itest"
            )
            assert replay.ok is True, replay.raw
            assert replay.result == spawned.result
            with Session(engines.platform) as session:
                rows = session.execute(select(Instance)).scalars().all()
            assert [row.instance_id for row in rows] == [instance_id]

            instances = await ui.call("analytics.request.instances_list", timeout_s=5.0)
            assert [row["instance_id"] for row in instances.result] == [instance_id]

            # ---- lifecycle: start a stopped instance, pause, resume -------
            # `auto_start=False` above means it is spawned but not running, so
            # `start` has actual work to do (it used to answer not_found forever).
            started = await ui.call(f"strategy.start_request.{instance_id}", timeout_s=60.0)
            assert started.ok is True, started.raw
            assert started.result["applied"] is True
            assert orch.orchestrator.has(instance_id) is True

            paused = await ui.call(f"strategy.pause_request.{instance_id}", timeout_s=5.0)
            assert paused.ok is True and paused.result["applied"] is True, paused.raw
            assert orch.orchestrator.has(instance_id) is False

            resumed = await ui.call(f"strategy.resume_request.{instance_id}", timeout_s=60.0)
            assert resumed.ok is True, resumed.raw
            assert resumed.result["applied"] is True
            assert orch.orchestrator.has(instance_id) is True

            # ---- a position, and the payload the gate rehydrates ----------
            await ui.publish(f"candles.{INSTRUMENT}.M1", _bar(close=0.65000, minute=0))
            await ui.publish(
                f"strategy.signal.{strategy_id}.{instance_id}",
                {
                    "instance_id": instance_id,
                    "instrument": INSTRUMENT,
                    "direction": "long",
                    "lots": 0.10,
                    "stop_price": 0.64900,
                    "target_price": 0.65200,
                },
            )
            # Next-bar-open fill: this bar opens the position.
            await ui.publish(
                f"candles.{INSTRUMENT}.M1", _bar(close=0.65050, minute=1, open_=0.65010)
            )
            await _wait_for(
                lambda: any(event.payload.get("open_positions") for event in account_states)
            )
            with_position = next(
                event for event in account_states if event.payload.get("open_positions")
            )
            # This is the gate's own parser: a missing key here means the gate drops
            # the snapshot and rejects every order with account_state_missing.
            snapshot = snapshot_from_payload(with_position.payload)
            assert snapshot.open_positions_count == 1
            position = snapshot.open_positions[0]
            assert position.instrument == INSTRUMENT
            # The cockpit addresses close/modify per instance, so it must be carried.
            assert with_position.payload["open_positions"][0]["instance_id"] == instance_id

            # ---- modify (break-even) then close, both acked ---------------
            breakeven = await ui.call(
                f"strategy.modify_request.{instance_id}",
                {"ticket": position.ticket, "breakeven": True},
                timeout_s=5.0,
            )
            assert breakeven.ok is True, breakeven.raw
            assert breakeven.result["stop_price"] == pytest.approx(position.entry_price)

            closed = await ui.call(
                f"strategy.close_request.{instance_id}",
                {"ticket": position.ticket},
                timeout_s=5.0,
            )
            assert closed.ok is True and closed.result["queued"] is True, closed.raw

            unknown_ticket = await ui.call(
                f"strategy.close_request.{instance_id}",
                {"ticket": position.ticket + 999},
                timeout_s=5.0,
            )
            assert unknown_ticket.ok is False and unknown_ticket.code == "not_found"

            # Close fills at the next bar's open and reports the trade.
            await ui.publish(
                f"candles.{INSTRUMENT}.M1", _bar(close=0.65020, minute=2, open_=0.65050)
            )
            await _wait_for(lambda: bool(closed_trades))
            await _wait_for(
                lambda: account_states[-1].payload.get("open_positions") == [],
                timeout=5.0,
            )

            # ---- despawn is repeatable -----------------------------------
            removed = await ui.call(f"strategy.despawn_request.{instance_id}", timeout_s=60.0)
            assert removed.ok is True, removed.raw
            assert removed.result["removed"] is True
            assert not (tmp_path / "instances" / instance_id).exists()
            with Session(engines.platform) as session:
                assert session.get(Instance, instance_id) is None
            again = await ui.call(f"strategy.despawn_request.{instance_id}", timeout_s=30.0)
            assert again.ok is True and again.result["removed"] is False
        finally:
            await orch.stop()
            await paper.stop()
            await analytics.stop()
            await ui.close()

    engines.dispose_all()
