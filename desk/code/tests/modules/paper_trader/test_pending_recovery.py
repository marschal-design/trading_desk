"""Pending order persistence + crash recovery tests (Phase 7h.4).

Round-trip flow:
  1. Build winglet, register instance, submit LIMIT/STOP signals
  2. Verify journals.db.pending_orders has rows with correct fields
  3. Dispose winglet, build a fresh one with the SAME journals_engine
  4. Call _recover_pending_orders directly (no full async start)
  5. Verify inst.pending_orders contains the same orders
  6. Drive a bar that fills the recovered order → row deleted from DB
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from db.models import Account, PendingOrder, Strategy, Trade
from modules.paper_trader import PaperTraderWinglet, load_default_costs
from tests.helpers.db import make_prod_engines

REPO_ROOT = Path(__file__).resolve().parents[5]
DESK_ROOT = REPO_ROOT / "desk"
DEFAULT_COSTS_PATH = DESK_ROOT / "paper" / "default_costs.json"
INSTANCE_ID = "dummy.9999.paper_demo1.run1"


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


def _build_wg(engines, costs):
    wg = PaperTraderWinglet(
        platform_engine=engines.platform,
        journals_engine=engines.journals,
        cost_model=costs,
    )
    # Bypass bus
    wg._enqueue_publish = lambda topic, payload: None  # type: ignore[method-assign]
    return wg


def _register(wg: PaperTraderWinglet) -> None:
    wg._handle_spawn_completed(
        {
            "instance_id": INSTANCE_ID,
            "strategy_id": "dummy",
            "account_id": "paper_demo1",
            "run_tag": "run1",
            "auto_started": True,
        }
    )


def _bar(*, minute: int, open_: float, high: float, low: float, close: float) -> dict:
    return {
        "symbol": "AUDUSD",
        "timeframe": "M1",
        "open_time_utc": datetime(2026, 5, 13, 9, minute, tzinfo=UTC).isoformat(),
        "open": open_,
        "high": high,
        "low": low,
        "close": close,
        "volume": 100.0,
        "source": "test",
    }


def _buy_limit_signal(*, limit: float = 0.64500, expires: int = 20) -> dict:
    return {
        "instance_id": INSTANCE_ID,
        "strategy_id": "dummy",
        "instrument": "AUDUSD",
        "direction": "long",
        "lots": 0.01,
        "stop_price": 0.64300,
        "target_price": 0.65100,
        "order_type": "buy_limit",
        "limit_price": limit,
        "expires_after_bars": expires,
    }


def _market_signal() -> dict:
    return {
        "instance_id": INSTANCE_ID,
        "strategy_id": "dummy",
        "instrument": "AUDUSD",
        "direction": "long",
        "lots": 0.01,
        "stop_price": 0.64800,
        "target_price": 0.65300,
    }


# ---------- Persistence (write-side) ----------


class TestPendingOrderPersistence:
    def test_limit_signal_writes_pending_orders_row(self, env) -> None:
        engines, costs = env
        wg = _build_wg(engines, costs)
        _register(wg)
        wg._handle_candle(_bar(minute=0, open_=0.65, high=0.65050, low=0.64950, close=0.65))
        wg._handle_signal(_buy_limit_signal(limit=0.64500, expires=15))

        with Session(engines.journals) as s:
            rows = list(s.execute(select(PendingOrder)).scalars())
        assert len(rows) == 1
        row = rows[0]
        assert row.instance_id == INSTANCE_ID
        assert row.order_type == "buy_limit"
        assert row.limit_price == 0.64500
        assert row.stop_trigger_price is None
        assert row.expires_after_bars == 15
        assert row.status == "pending"

    def test_market_signal_does_not_persist(self, env) -> None:
        engines, costs = env
        wg = _build_wg(engines, costs)
        _register(wg)
        wg._handle_candle(_bar(minute=0, open_=0.65, high=0.65050, low=0.64950, close=0.65))
        wg._handle_signal(_market_signal())

        with Session(engines.journals) as s:
            rows = list(s.execute(select(PendingOrder)).scalars())
        assert rows == []

    def test_fill_deletes_pending_row(self, env) -> None:
        engines, costs = env
        wg = _build_wg(engines, costs)
        _register(wg)
        wg._handle_candle(_bar(minute=0, open_=0.65, high=0.65050, low=0.64950, close=0.65))
        wg._handle_signal(_buy_limit_signal(limit=0.64500))

        # Bar that fills the limit
        wg._handle_candle(_bar(minute=1, open_=0.64800, high=0.64850, low=0.64400, close=0.64600))

        with Session(engines.journals) as s:
            rows = list(s.execute(select(PendingOrder)).scalars())
            trades = list(s.execute(select(Trade)).scalars())
        assert rows == []
        assert len(trades) == 1
        # Trade.order_type stamped
        assert trades[0].order_type == "buy_limit"

    def test_cancel_deletes_pending_row(self, env) -> None:
        engines, costs = env
        wg = _build_wg(engines, costs)
        _register(wg)
        wg._handle_candle(_bar(minute=0, open_=0.65, high=0.65050, low=0.64950, close=0.65))
        wg._handle_signal(_buy_limit_signal())

        inst = wg.get_instance_state(INSTANCE_ID)
        ticket = inst.pending_orders[0].ticket_id

        wg._handle_cancel_order_request(
            {"instance_id": INSTANCE_ID, "ticket": ticket, "reason": "test"}
        )

        with Session(engines.journals) as s:
            rows = list(s.execute(select(PendingOrder)).scalars())
        assert rows == []

    def test_expire_deletes_pending_row(self, env) -> None:
        engines, costs = env
        wg = _build_wg(engines, costs)
        _register(wg)
        wg._handle_candle(_bar(minute=0, open_=0.65, high=0.65050, low=0.64950, close=0.65))
        wg._handle_signal(_buy_limit_signal(limit=0.50, expires=2))

        # 2 bars without touching limit → expire
        wg._handle_candle(_bar(minute=1, open_=0.64900, high=0.64950, low=0.64850, close=0.64880))
        wg._handle_candle(_bar(minute=2, open_=0.64880, high=0.64900, low=0.64850, close=0.64870))

        with Session(engines.journals) as s:
            rows = list(s.execute(select(PendingOrder)).scalars())
        assert rows == []

    def test_modify_updates_pending_row(self, env) -> None:
        engines, costs = env
        wg = _build_wg(engines, costs)
        _register(wg)
        wg._handle_candle(_bar(minute=0, open_=0.65, high=0.65050, low=0.64950, close=0.65))
        wg._handle_signal(_buy_limit_signal(limit=0.64500))

        inst = wg.get_instance_state(INSTANCE_ID)
        ticket = inst.pending_orders[0].ticket_id

        wg._handle_modify_order_request(
            {
                "instance_id": INSTANCE_ID,
                "ticket": ticket,
                "limit_price": 0.64400,
                "reason": "rebracket",
            }
        )

        with Session(engines.journals) as s:
            row = s.execute(
                select(PendingOrder).where(PendingOrder.ticket_id == ticket)
            ).scalar_one()
        assert row.limit_price == 0.64400

    def test_stop_trigger_updates_pending_row_status(self, env) -> None:
        engines, costs = env
        wg = _build_wg(engines, costs)
        _register(wg)
        wg._handle_candle(_bar(minute=0, open_=0.65, high=0.65050, low=0.64950, close=0.65))
        wg._handle_signal(
            {
                "instance_id": INSTANCE_ID,
                "strategy_id": "dummy",
                "instrument": "AUDUSD",
                "direction": "long",
                "lots": 0.01,
                "stop_price": 0.65100,
                "target_price": 0.65900,
                "order_type": "buy_stop",
                "stop_trigger_price": 0.65300,
            }
        )

        # Bar that triggers
        wg._handle_candle(_bar(minute=1, open_=0.65100, high=0.65350, low=0.65080, close=0.65200))

        with Session(engines.journals) as s:
            row = s.execute(select(PendingOrder)).scalar_one()
        assert row.status == "triggered"
        assert row.triggered_at_bar_time is not None


# ---------- Crash recovery (read-side) ----------


class TestCrashRecovery:
    @pytest.mark.asyncio
    async def test_pending_order_survives_restart(self, env) -> None:
        engines, costs = env

        # Lifecycle 1: place a limit, verify it persisted, dispose
        wg1 = _build_wg(engines, costs)
        _register(wg1)
        wg1._handle_candle(_bar(minute=0, open_=0.65, high=0.65050, low=0.64950, close=0.65))
        wg1._handle_signal(_buy_limit_signal(limit=0.64500, expires=20))

        with Session(engines.journals) as s:
            rows_before = list(s.execute(select(PendingOrder)).scalars())
        assert len(rows_before) == 1
        original_ticket = rows_before[0].ticket_id

        # Lifecycle 2: fresh winglet, recovery call
        wg2 = _build_wg(engines, costs)
        await wg2._recover_pending_orders()

        # The recovered winglet now has the instance + the pending order
        inst = wg2.get_instance_state(INSTANCE_ID)
        assert inst is not None
        assert len(inst.pending_orders) == 1
        recovered_po = inst.pending_orders[0]
        assert recovered_po.ticket_id == original_ticket
        assert recovered_po.order_type == "buy_limit"
        assert recovered_po.limit_price == 0.64500
        assert recovered_po.expires_after_bars == 20

    @pytest.mark.asyncio
    async def test_recovered_order_can_still_fill(self, env) -> None:
        engines, costs = env

        wg1 = _build_wg(engines, costs)
        _register(wg1)
        wg1._handle_candle(_bar(minute=0, open_=0.65, high=0.65050, low=0.64950, close=0.65))
        wg1._handle_signal(_buy_limit_signal(limit=0.64500, expires=20))

        # Restart
        wg2 = _build_wg(engines, costs)
        captured: list[tuple[str, dict]] = []
        wg2._enqueue_publish = lambda t, p: captured.append((t, p))  # type: ignore[method-assign]
        await wg2._recover_pending_orders()

        # Drive a bar that should fill the recovered limit
        wg2._handle_candle(_bar(minute=10, open_=0.64800, high=0.64850, low=0.64400, close=0.64600))

        fills = [p for t, p in captured if t.startswith("strategy.trade_opened.")]
        assert len(fills) == 1
        assert fills[0]["fill_price"] == 0.64500  # exact limit
        # pending_orders row deleted now
        with Session(engines.journals) as s:
            rows = list(s.execute(select(PendingOrder)).scalars())
        assert rows == []

    @pytest.mark.asyncio
    async def test_recovery_ratchets_next_ticket(self, env) -> None:
        """Recovered ticket must not collide with future signals."""
        engines, costs = env
        wg1 = _build_wg(engines, costs)
        _register(wg1)
        wg1._handle_candle(_bar(minute=0, open_=0.65, high=0.65050, low=0.64950, close=0.65))
        wg1._handle_signal(_buy_limit_signal())
        first_ticket = wg1.get_instance_state(INSTANCE_ID).pending_orders[0].ticket_id

        wg2 = _build_wg(engines, costs)
        await wg2._recover_pending_orders()

        inst = wg2.get_instance_state(INSTANCE_ID)
        # next_ticket must be > the recovered ticket
        assert inst.next_ticket > first_ticket

    @pytest.mark.asyncio
    async def test_recovery_with_no_pending_rows_is_noop(self, env) -> None:
        engines, costs = env
        wg = _build_wg(engines, costs)
        await wg._recover_pending_orders()
        # No exception, no instances appeared
        assert wg._instances == {}

    @pytest.mark.asyncio
    async def test_open_trade_recovery_preserves_ticket_id(self, env) -> None:
        """Audit fix INT1: open Trade recovery must restore the original
        ticket_id (the strategy stored it in state.json). Pre-fix, recovery
        used fresh inst.next_ticket → strategy↔platform correlation broke."""
        engines, costs = env

        # Lifecycle 1: place MARKET signal → fill → Trade row written
        wg1 = _build_wg(engines, costs)
        _register(wg1)
        wg1._handle_candle(_bar(minute=0, open_=0.65, high=0.65050, low=0.64950, close=0.65))
        wg1._handle_signal(_market_signal())
        # Next bar → fill happens
        wg1._handle_candle(_bar(minute=1, open_=0.65020, high=0.65080, low=0.65000, close=0.65050))

        inst = wg1.get_instance_state(INSTANCE_ID)
        assert len(inst.open_positions) == 1
        original_ticket = next(iter(inst.open_positions.keys()))

        with Session(engines.journals) as s:
            from db.models import Trade

            trade_row = s.execute(select(Trade)).scalar_one()
        assert trade_row.ticket_id == original_ticket
        assert trade_row.status == "open"

        # Lifecycle 2: fresh winglet, recovery
        wg2 = _build_wg(engines, costs)
        captured: list[tuple[str, dict]] = []
        wg2._enqueue_publish = lambda t, p: captured.append((t, p))  # type: ignore[method-assign]
        await wg2._recover_state()

        # Recovered position uses the SAME ticket
        inst2 = wg2.get_instance_state(INSTANCE_ID)
        assert original_ticket in inst2.open_positions
        # next_ticket ratcheted past the recovered ticket
        assert inst2.next_ticket > original_ticket
        # trade_opened republish carries the original ticket
        reopens = [p for t, p in captured if t.startswith("strategy.trade_opened.")]
        assert len(reopens) == 1
        assert reopens[0]["ticket_id"] == original_ticket

    @pytest.mark.asyncio
    async def test_recovery_skips_non_paper_account(self, env) -> None:
        """Audit fix R2: a PendingOrder whose account is not paper-typed
        in platform.db must be skipped — no phantom paper instance created."""
        engines, costs = env

        # Add a demo account to the platform DB + place a fake
        # PendingOrder row that points at that demo account
        with Session(engines.platform) as s:
            s.add(
                Account(
                    account_id="ftmo_demo_X",
                    broker="ftmo",
                    account_type="demo",
                    daily_dd_budget_pct=4.5,
                )
            )
            s.commit()
        with Session(engines.journals) as s:
            s.add(
                PendingOrder(
                    order_id="orphan_test_1",
                    ticket_id=4242,
                    instance_id="demo_orphan_instance",
                    account_id="ftmo_demo_X",
                    magic=42,
                    instrument="AUDUSD",
                    direction="long",
                    lots=0.01,
                    stop_price=0.64,
                    target_price=0.66,
                    order_type="buy_limit",
                    limit_price=0.645,
                    queued_at=datetime(2026, 5, 13, 9, tzinfo=UTC),
                    status="pending",
                )
            )
            s.commit()

        wg = _build_wg(engines, costs)
        await wg._recover_pending_orders()

        # No phantom instance created
        assert "demo_orphan_instance" not in wg._instances
