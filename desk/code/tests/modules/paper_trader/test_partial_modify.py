"""PaperTraderWinglet partial close + modify_position tests (Phase 7 prep).

Covers the new platform primitives that support V17 SOL Liquidity Sweep
Reversion (and any future strategy that scales out + moves SL to BE):

  - close_position(fraction=0.5) → trade_partial_closed event, position
    remains open with reduced lots, Trade row stays "open"
  - modify_position(stop_price=new) → trade_modified event, SL updated
    in place, Trade.stop_price reflects the new SL
  - The canonical V17 pattern: partial-at-TP1 + BE-move on remainder.
    Both events fire on the same next-bar; partial runs first, modify
    second (ordering test).
  - SL hit after BE move exits at the NEW SL price (not entry — slippage
    applied to the moved SL just like any other SL hit).
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from bus.client import BusClient
from bus.message import MessageEnvelope
from bus.server import BusServer
from db.models import Account, Leg, Strategy, Trade
from modules.paper_trader import PaperTraderWinglet, load_default_costs
from tests.helpers.db import make_prod_engines

_TEST_PORT = 28811
_TEST_URL = f"ws://127.0.0.1:{_TEST_PORT}"
REPO_ROOT = Path(__file__).resolve().parents[5]
DESK_ROOT = REPO_ROOT / "desk"
DEFAULT_COSTS_PATH = DESK_ROOT / "paper" / "default_costs.json"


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


def _bar_payload(
    *,
    symbol: str = "AUDUSD",
    close: float = 0.65000,
    minute: int = 0,
    open_: float | None = None,
    high: float | None = None,
    low: float | None = None,
) -> dict:
    o = close - 0.00005 if open_ is None else open_
    return {
        "symbol": symbol,
        "timeframe": "M1",
        "open_time_utc": datetime(2026, 5, 18, 10, minute, tzinfo=UTC).isoformat(),
        "open": o,
        "high": max(o, close) + 0.00010 if high is None else high,
        "low": min(o, close) - 0.00010 if low is None else low,
        "close": close,
        "volume": 100.0,
        "source": "test",
    }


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


async def _register_and_open(
    *,
    publisher: BusClient,
    wg: PaperTraderWinglet,
    instance_id: str,
    lots: float = 0.10,
    stop: float = 0.64900,
    target: float = 0.65200,
):
    """Helper: register instance, open a position at next-bar-open. Returns
    the ticket_id assigned to the open position.
    """
    await publisher.publish(
        f"strategy.spawn_completed.{instance_id}",
        {
            "instance_id": instance_id,
            "strategy_id": "dummy",
            "account_id": "paper_demo1",
        },
    )
    await _wait_for(lambda: wg.get_instance_state(instance_id) is not None, timeout=2.0)
    # Bar 1 — pre-signal market data
    await publisher.publish("candles.AUDUSD.M1", _bar_payload(close=0.65000, minute=0))
    await asyncio.sleep(0.1)
    # Signal at bar 1 close
    await publisher.publish(
        f"strategy.signal.dummy.{instance_id}",
        {
            "instance_id": instance_id,
            "instrument": "AUDUSD",
            "direction": "long",
            "lots": lots,
            "stop_price": stop,
            "target_price": target,
        },
    )
    await asyncio.sleep(0.1)
    # Bar 2 — fills the pending order at this bar's open
    await publisher.publish(
        "candles.AUDUSD.M1",
        _bar_payload(close=0.65050, minute=1, open_=0.65010),
    )
    await _wait_for(
        lambda: len(wg.get_instance_state(instance_id).open_positions) == 1,
        timeout=2.0,
    )
    st = wg.get_instance_state(instance_id)
    return next(iter(st.open_positions.keys()))


# ---------- Partial close ----------


@pytest.mark.asyncio
async def test_partial_close_reduces_lots_position_stays_open(env) -> None:
    engines, costs = env
    async with _running_server():
        publisher = BusClient(name="t-pub-pc1", url=_TEST_URL)
        await publisher.connect()
        listener = BusClient(name="t-lis-pc1", url=_TEST_URL)
        await listener.connect()
        partial_events: list[MessageEnvelope] = []
        close_events: list[MessageEnvelope] = []

        async def on_partial(env_: MessageEnvelope) -> None:
            partial_events.append(env_)

        async def on_close(env_: MessageEnvelope) -> None:
            close_events.append(env_)

        await listener.subscribe("strategy.trade_partial_closed.**", on_partial)
        await listener.subscribe("strategy.trade_closed.**", on_close)

        wg = PaperTraderWinglet(
            platform_engine=engines.platform,
            journals_engine=engines.journals,
            cost_model=costs,
            bus_url=_TEST_URL,
        )
        await wg.start()
        await asyncio.sleep(0.1)

        instance_id = "dummy.9999.paper_demo1.run1"
        ticket = await _register_and_open(
            publisher=publisher,
            wg=wg,
            instance_id=instance_id,
            lots=0.10,
        )

        # Issue partial close at 50% — fraction=0.5
        await publisher.publish(
            f"strategy.close_request.{instance_id}",
            {
                "instance_id": instance_id,
                "ticket": ticket,
                "reason": "partial_tp1",
                "fraction": 0.5,
            },
        )
        await asyncio.sleep(0.1)
        # Next candle fills the partial
        await publisher.publish(
            "candles.AUDUSD.M1",
            _bar_payload(close=0.65100, minute=2, open_=0.65080),
        )
        await _wait_for(lambda: len(partial_events) >= 1, timeout=2.0)

        # Event payload assertions
        payload = partial_events[0].payload
        assert payload["instance_id"] == instance_id
        assert payload["fraction_closed"] == 0.5
        assert payload["closed_lots"] == pytest.approx(0.05)
        assert payload["remaining_lots"] == pytest.approx(0.05)
        assert payload["reason"] == "partial_tp1"
        # PnL should be positive — we closed at higher price than entry
        assert payload["partial_pnl_usd"] > 0
        assert payload["partial_r_multiple"] > 0

        # No full close event yet
        assert len(close_events) == 0

        # Position still open with remaining lots
        st = wg.get_instance_state(instance_id)
        assert ticket in st.open_positions
        assert st.open_positions[ticket].lots == pytest.approx(0.05)

        # Trade row stays "open" in journals, Leg with leg_type="partial_close" exists
        with Session(engines.journals) as session:
            trade = session.execute(
                select(Trade).where(Trade.instance_id == instance_id)
            ).scalar_one()
            assert trade.status == "open"
            legs = (
                session.execute(
                    select(Leg).where(Leg.trade_id == trade.trade_id).order_by(Leg.leg_number)
                )
                .scalars()
                .all()
            )
            assert len(legs) == 2  # initial + partial
            assert legs[0].leg_type == "initial"
            assert legs[1].leg_type == "partial_close"
            assert legs[1].size_lots == pytest.approx(0.05)

        await wg.stop()
        await publisher.close()
        await listener.close()


# ---------- Modify SL ----------


@pytest.mark.asyncio
async def test_modify_position_updates_sl_and_publishes_ack(env) -> None:
    engines, costs = env
    async with _running_server():
        publisher = BusClient(name="t-pub-mod1", url=_TEST_URL)
        await publisher.connect()
        listener = BusClient(name="t-lis-mod1", url=_TEST_URL)
        await listener.connect()
        mod_events: list[MessageEnvelope] = []

        async def on_mod(env_: MessageEnvelope) -> None:
            mod_events.append(env_)

        await listener.subscribe("strategy.trade_modified.**", on_mod)

        wg = PaperTraderWinglet(
            platform_engine=engines.platform,
            journals_engine=engines.journals,
            cost_model=costs,
            bus_url=_TEST_URL,
        )
        await wg.start()
        await asyncio.sleep(0.1)

        instance_id = "dummy.9999.paper_demo1.run1"
        ticket = await _register_and_open(
            publisher=publisher,
            wg=wg,
            instance_id=instance_id,
            lots=0.10,
            stop=0.64900,
            target=0.65200,
        )
        st = wg.get_instance_state(instance_id)
        original_sl = st.open_positions[ticket].stop_price

        # BE-move: SL → entry price
        entry = st.open_positions[ticket].entry_price
        await publisher.publish(
            f"strategy.modify_request.{instance_id}",
            {
                "instance_id": instance_id,
                "ticket": ticket,
                "stop_price": entry,
                "reason": "be_move",
            },
        )
        await asyncio.sleep(0.1)
        # Next candle triggers the modify
        await publisher.publish(
            "candles.AUDUSD.M1",
            _bar_payload(close=0.65060, minute=3, open_=0.65040),
        )
        await _wait_for(lambda: len(mod_events) >= 1, timeout=2.0)

        # Event assertions
        payload = mod_events[0].payload
        assert payload["instance_id"] == instance_id
        assert payload["ticket_id"] == ticket
        assert payload["new_stop_price"] == pytest.approx(entry)
        assert payload["new_target_price"] is None  # target not modified
        assert payload["reason"] == "be_move"

        # In-memory SL updated
        st = wg.get_instance_state(instance_id)
        assert st.open_positions[ticket].stop_price == pytest.approx(entry)
        assert st.open_positions[ticket].stop_price != original_sl

        # Trade row reflects new SL + has a modify Leg
        with Session(engines.journals) as session:
            trade = session.execute(
                select(Trade).where(Trade.instance_id == instance_id)
            ).scalar_one()
            assert trade.stop_price == pytest.approx(entry)
            legs = (
                session.execute(
                    select(Leg).where(Leg.trade_id == trade.trade_id).order_by(Leg.leg_number)
                )
                .scalars()
                .all()
            )
            assert any(leg.leg_type == "modify" for leg in legs)

        await wg.stop()
        await publisher.close()
        await listener.close()


# ---------- V17 canonical pattern: partial + BE on same bar ----------


@pytest.mark.asyncio
async def test_partial_then_be_move_same_bar_v17_pattern(env) -> None:
    """V17 canonical exit: at TP1, close 50% AND move SL of remainder to BE.
    Both events fire on the NEXT bar — partial first, modify second.
    """
    engines, costs = env
    async with _running_server():
        publisher = BusClient(name="t-pub-v17", url=_TEST_URL)
        await publisher.connect()
        listener = BusClient(name="t-lis-v17", url=_TEST_URL)
        await listener.connect()
        partials: list[MessageEnvelope] = []
        mods: list[MessageEnvelope] = []

        async def on_partial(env_: MessageEnvelope) -> None:
            partials.append(env_)

        async def on_mod(env_: MessageEnvelope) -> None:
            mods.append(env_)

        await listener.subscribe("strategy.trade_partial_closed.**", on_partial)
        await listener.subscribe("strategy.trade_modified.**", on_mod)

        wg = PaperTraderWinglet(
            platform_engine=engines.platform,
            journals_engine=engines.journals,
            cost_model=costs,
            bus_url=_TEST_URL,
        )
        await wg.start()
        await asyncio.sleep(0.1)

        instance_id = "dummy.9999.paper_demo1.run1"
        ticket = await _register_and_open(
            publisher=publisher,
            wg=wg,
            instance_id=instance_id,
            lots=0.10,
            stop=0.64900,
            target=0.65200,
        )
        entry = wg.get_instance_state(instance_id).open_positions[ticket].entry_price

        # Both requests at the same bar (TP1 trigger)
        await publisher.publish(
            f"strategy.close_request.{instance_id}",
            {
                "instance_id": instance_id,
                "ticket": ticket,
                "reason": "partial_tp1",
                "fraction": 0.5,
            },
        )
        await publisher.publish(
            f"strategy.modify_request.{instance_id}",
            {
                "instance_id": instance_id,
                "ticket": ticket,
                "stop_price": entry,
                "reason": "be_move",
            },
        )
        await asyncio.sleep(0.1)
        # Next bar — both fire
        await publisher.publish(
            "candles.AUDUSD.M1",
            _bar_payload(close=0.65150, minute=4, open_=0.65120),
        )
        await _wait_for(lambda: len(partials) >= 1 and len(mods) >= 1, timeout=2.0)

        # Both events fired with correct payloads
        assert partials[0].payload["fraction_closed"] == 0.5
        assert mods[0].payload["new_stop_price"] == pytest.approx(entry)

        # Position state: half lots left, SL at entry
        st = wg.get_instance_state(instance_id)
        assert ticket in st.open_positions
        pos = st.open_positions[ticket]
        assert pos.lots == pytest.approx(0.05)
        assert pos.stop_price == pytest.approx(entry)

        # Trade row open with both partial + modify Legs
        with Session(engines.journals) as session:
            trade = session.execute(
                select(Trade).where(Trade.instance_id == instance_id)
            ).scalar_one()
            assert trade.status == "open"
            legs = (
                session.execute(
                    select(Leg).where(Leg.trade_id == trade.trade_id).order_by(Leg.leg_number)
                )
                .scalars()
                .all()
            )
            leg_types = [leg.leg_type for leg in legs]
            assert "initial" in leg_types
            assert "partial_close" in leg_types
            assert "modify" in leg_types

        await wg.stop()
        await publisher.close()
        await listener.close()


# ---------- BE-move exit: SL hit at new (moved) level ----------


@pytest.mark.asyncio
async def test_sl_hit_after_be_move_exits_at_new_sl(env) -> None:
    """After BE move, if price drops back to entry, SL hits AT entry (not the
    original -100 pips stop). Confirms the modify actually changed the trip wire.
    """
    engines, costs = env
    async with _running_server():
        publisher = BusClient(name="t-pub-besl", url=_TEST_URL)
        await publisher.connect()
        listener = BusClient(name="t-lis-besl", url=_TEST_URL)
        await listener.connect()
        closes: list[MessageEnvelope] = []

        async def on_close(env_: MessageEnvelope) -> None:
            closes.append(env_)

        await listener.subscribe("strategy.trade_closed.**", on_close)

        wg = PaperTraderWinglet(
            platform_engine=engines.platform,
            journals_engine=engines.journals,
            cost_model=costs,
            bus_url=_TEST_URL,
        )
        await wg.start()
        await asyncio.sleep(0.1)

        instance_id = "dummy.9999.paper_demo1.run1"
        ticket = await _register_and_open(
            publisher=publisher,
            wg=wg,
            instance_id=instance_id,
            lots=0.10,
            stop=0.64900,
            target=0.65500,
        )
        entry = wg.get_instance_state(instance_id).open_positions[ticket].entry_price

        # Move SL to entry
        await publisher.publish(
            f"strategy.modify_request.{instance_id}",
            {
                "instance_id": instance_id,
                "ticket": ticket,
                "stop_price": entry,
                "reason": "be_move",
            },
        )
        await asyncio.sleep(0.1)
        # Next bar applies the modify
        await publisher.publish(
            "candles.AUDUSD.M1",
            _bar_payload(close=0.65060, minute=2, open_=0.65040),
        )
        await asyncio.sleep(0.2)

        # Now price drops back through entry — SL should hit at entry, not at original stop
        await publisher.publish(
            "candles.AUDUSD.M1",
            _bar_payload(
                close=entry - 0.00050,
                minute=3,
                open_=entry + 0.00020,
                low=entry - 0.00080,
                high=entry + 0.00020,
            ),
        )
        await _wait_for(lambda: len(closes) >= 1, timeout=2.0)

        payload = closes[0].payload
        assert payload["exit_reason"] == "sl_hit"
        # Exit should be near the NEW SL (entry), not near the original 0.64900
        assert abs(payload["exit_price"] - entry) < 0.0005
        # And NOT near the original SL
        assert abs(payload["exit_price"] - 0.64900) > 0.001

        await wg.stop()
        await publisher.close()
        await listener.close()


# ---------- MUSTDO #13: engine-native registered partial-TP (auto-trigger) ----------


@pytest.mark.asyncio
async def test_registered_partial_tp_auto_fills_at_exact_price_and_moves_be(env) -> None:
    """ETH B5 pattern: register a partial-TP at fill via
    modify_position(partial_tp_price=...). The engine fills the fraction at the
    EXACT price intrabar on the bar that touches it (BEFORE SL/TP), then moves
    SL→BE — no per-candle close_request from the strategy."""
    engines, costs = env
    async with _running_server():
        publisher = BusClient(name="t-pub-ptp", url=_TEST_URL)
        await publisher.connect()
        listener = BusClient(name="t-lis-ptp", url=_TEST_URL)
        await listener.connect()
        partials: list[MessageEnvelope] = []

        async def on_partial(env_: MessageEnvelope) -> None:
            partials.append(env_)

        await listener.subscribe("strategy.trade_partial_closed.**", on_partial)

        wg = PaperTraderWinglet(
            platform_engine=engines.platform,
            journals_engine=engines.journals,
            cost_model=costs,
            bus_url=_TEST_URL,
        )
        await wg.start()
        await asyncio.sleep(0.1)

        instance_id = "dummy.9999.paper_demo1.run1"
        ticket = await _register_and_open(
            publisher=publisher,
            wg=wg,
            instance_id=instance_id,
            lots=0.10,
            stop=0.64900,
            target=0.65500,
        )
        entry = wg.get_instance_state(instance_id).open_positions[ticket].entry_price

        # Register the partial-TP in one call (mimics v2 strategy's fill_anchor modify)
        await publisher.publish(
            f"strategy.modify_request.{instance_id}",
            {
                "instance_id": instance_id,
                "ticket": ticket,
                "stop_price": 0.64900,
                "target_price": 0.65500,
                "partial_tp_price": 0.65200,
                "partial_tp_fraction": 0.5,
                "move_sl_to_be_after_partial": True,
                "reason": "fill_anchor",
            },
        )
        await asyncio.sleep(0.1)
        # Bar applies the registration but does NOT touch 0.65200 (high below it)
        await publisher.publish(
            "candles.AUDUSD.M1",
            _bar_payload(close=0.65100, minute=2, open_=0.65080, high=0.65150, low=0.65050),
        )
        await asyncio.sleep(0.2)
        pos = wg.get_instance_state(instance_id).open_positions[ticket]
        assert pos.partial_taken is False
        assert pos.partial_tp_price == pytest.approx(0.65200)
        assert len(partials) == 0

        # Bar touches the partial level → auto-fill at the EXACT price + SL→BE
        await publisher.publish(
            "candles.AUDUSD.M1",
            _bar_payload(close=0.65180, minute=3, open_=0.65160, high=0.65250, low=0.65150),
        )
        await _wait_for(lambda: len(partials) >= 1, timeout=2.0)

        payload = partials[0].payload
        assert payload["fraction_closed"] == 0.5
        assert payload["exit_price"] == pytest.approx(0.65200)  # exact partial price
        assert payload["reason"] == "partial_tp1"
        assert payload["partial_r_multiple"] > 0

        pos = wg.get_instance_state(instance_id).open_positions[ticket]
        assert pos.partial_taken is True
        assert pos.lots == pytest.approx(0.05)
        assert pos.stop_price == pytest.approx(entry)  # SL moved to BE

        await wg.stop()
        await publisher.close()
        await listener.close()


# ---------- Invalid input → silent drop (BusAccountHandle synthesizes Rejection) ----------


@pytest.mark.asyncio
async def test_invalid_fraction_does_not_partial_close(env) -> None:
    """Paper-trader drops invalid fraction silently (the BusAccountHandle has
    already synthesized a RejectedSignal upstream)."""
    engines, costs = env
    async with _running_server():
        publisher = BusClient(name="t-pub-inv", url=_TEST_URL)
        await publisher.connect()
        listener = BusClient(name="t-lis-inv", url=_TEST_URL)
        await listener.connect()
        partials: list[MessageEnvelope] = []
        closes: list[MessageEnvelope] = []

        async def on_partial(env_: MessageEnvelope) -> None:
            partials.append(env_)

        async def on_close(env_: MessageEnvelope) -> None:
            closes.append(env_)

        await listener.subscribe("strategy.trade_partial_closed.**", on_partial)
        await listener.subscribe("strategy.trade_closed.**", on_close)

        wg = PaperTraderWinglet(
            platform_engine=engines.platform,
            journals_engine=engines.journals,
            cost_model=costs,
            bus_url=_TEST_URL,
        )
        await wg.start()
        await asyncio.sleep(0.1)

        instance_id = "dummy.9999.paper_demo1.run1"
        ticket = await _register_and_open(
            publisher=publisher,
            wg=wg,
            instance_id=instance_id,
            lots=0.10,
        )

        # Invalid fractions
        for bad in (0.0, -0.5, 1.5):
            await publisher.publish(
                f"strategy.close_request.{instance_id}",
                {
                    "instance_id": instance_id,
                    "ticket": ticket,
                    "reason": "bad_fraction_test",
                    "fraction": bad,
                },
            )
        await asyncio.sleep(0.1)
        await publisher.publish(
            "candles.AUDUSD.M1",
            _bar_payload(close=0.65100, minute=2, open_=0.65080),
        )
        await asyncio.sleep(0.3)

        # No partial close fired, no full close fired
        assert len(partials) == 0
        assert len(closes) == 0
        # Position untouched
        st = wg.get_instance_state(instance_id)
        assert ticket in st.open_positions
        assert st.open_positions[ticket].lots == pytest.approx(0.10)

        await wg.stop()
        await publisher.close()
        await listener.close()
