"""PaperTraderWinglet quote cache (Phase 7d) — used by spread re-check in 7e."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from bus.client import BusClient
from bus.server import BusServer
from db.models import Account, Strategy
from modules.paper_trader import PaperTraderWinglet, load_default_costs
from tests.helpers.db import make_prod_engines

_TEST_PORT = 28830
_TEST_URL = f"ws://127.0.0.1:{_TEST_PORT}"
REPO_ROOT = Path(__file__).resolve().parents[5]
DEFAULT_COSTS_PATH = REPO_ROOT / "desk" / "paper" / "default_costs.json"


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
    raise AssertionError(f"predicate not true within {timeout}s")


@pytest.fixture
def env(tmp_path: Path):
    engines = make_prod_engines(tmp_path)
    with Session(engines.platform) as s:
        s.add(
            Strategy(
                strategy_id="dummy",
                name="dummy",
                magic_base=9999,
                template_path="/tmp/dummy",
                template_version="0.2.0",
                interface_version=2,
                status="ready",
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
    costs = load_default_costs(DEFAULT_COSTS_PATH)
    yield engines, costs
    engines.dispose_all()


@pytest.mark.asyncio
async def test_paper_trader_caches_latest_quote(env) -> None:
    """Quote published on bus → cached in PaperTraderWinglet._latest_quotes."""
    engines, costs = env
    async with _running_server():
        publisher = BusClient(name="t-cache-pub", url=_TEST_URL)
        await publisher.connect()

        wg = PaperTraderWinglet(
            platform_engine=engines.platform,
            journals_engine=engines.journals,
            cost_model=costs,
            bus_url=_TEST_URL,
        )
        await wg.start()
        await asyncio.sleep(0.1)

        # Publish a quote
        await publisher.publish(
            "quote.AUDUSD",
            {
                "instrument": "AUDUSD",
                "bid": 0.65000,
                "ask": 0.65010,
                "spread": 0.00010,
                "spread_pips": 1.0,
                "timestamp": datetime(2026, 5, 18, 10, 0, tzinfo=UTC).isoformat(),
                "source": "synth",
            },
        )
        await _wait_for(lambda: "AUDUSD" in wg._latest_quotes, timeout=2.0)
        q = wg._latest_quotes["AUDUSD"]
        assert q["bid"] == 0.65000
        assert q["ask"] == 0.65010
        assert q["spread_pips"] == 1.0
        assert q["source"] == "synth"

        # Newer quote replaces (last-write-wins)
        await publisher.publish(
            "quote.AUDUSD",
            {
                "instrument": "AUDUSD",
                "bid": 0.65100,
                "ask": 0.65120,
                "spread": 0.00020,
                "spread_pips": 2.0,
                "timestamp": datetime(2026, 5, 18, 10, 1, tzinfo=UTC).isoformat(),
                "source": "synth",
            },
        )
        await _wait_for(
            lambda: wg._latest_quotes.get("AUDUSD", {}).get("bid") == 0.65100,
            timeout=2.0,
        )

        await wg.stop()
        await publisher.close()
