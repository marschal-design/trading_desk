"""Cost model tests — InstrumentCosts math + JSON loader + swap rollovers."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from modules.paper_trader import CostModel, InstrumentCosts, load_default_costs

REPO_ROOT = Path(__file__).resolve().parents[5]
DEFAULT_COSTS_PATH = REPO_ROOT / "desk" / "paper" / "default_costs.json"


@pytest.fixture
def audusd_costs() -> InstrumentCosts:
    return InstrumentCosts(
        instrument="AUDUSD",
        spread_pips=0.3,
        slippage_pips=0.5,
        commission_per_lot_usd=7.0,
        pip_size=0.0001,
        pip_value_per_lot_usd=10.0,
        swap_long_per_lot_per_day_usd=-2.5,
        swap_short_per_lot_per_day_usd=0.5,
        wednesday_triple_swap=True,
    )


class TestPriceConversions:
    def test_spread_price(self, audusd_costs) -> None:
        # 0.3 pips * 0.0001 = 0.00003
        assert audusd_costs.spread_price() == pytest.approx(0.00003)

    def test_slippage_price(self, audusd_costs) -> None:
        assert audusd_costs.slippage_price() == pytest.approx(0.00005)


class TestPnLConversion:
    def test_long_winner(self, audusd_costs) -> None:
        # entry 0.65000, exit 0.65100 → 10 pips * $10 * 0.1 lots = $10
        pnl = audusd_costs.pnl_in_usd(direction="long", entry=0.65000, exit_price=0.65100, lots=0.1)
        assert pnl == pytest.approx(10.0)

    def test_long_loser(self, audusd_costs) -> None:
        pnl = audusd_costs.pnl_in_usd(direction="long", entry=0.65000, exit_price=0.64900, lots=0.1)
        assert pnl == pytest.approx(-10.0)

    def test_short_winner(self, audusd_costs) -> None:
        pnl = audusd_costs.pnl_in_usd(
            direction="short", entry=0.65000, exit_price=0.64900, lots=0.1
        )
        assert pnl == pytest.approx(10.0)

    def test_round_trip_commission(self, audusd_costs) -> None:
        # 0.1 lots * $7 * 2 = $1.40
        assert audusd_costs.commission_round_trip_usd(0.1) == pytest.approx(1.40)


class TestLoadDefaultCosts:
    def test_loads_canonical_file(self) -> None:
        cm = load_default_costs(DEFAULT_COSTS_PATH)
        assert cm.has("AUDUSD")
        assert cm.has("BTCUSD")
        au = cm.get("AUDUSD")
        assert au.spread_pips == 0.3
        assert au.commission_per_lot_usd == 7.0

    def test_unknown_falls_to_conservative_fallback(self) -> None:
        cm = load_default_costs(DEFAULT_COSTS_PATH)
        unknown = cm.get("XYZUSD")
        # Fallback profile is more punishing than configured ones
        assert unknown.spread_pips >= 5.0
        assert unknown.commission_per_lot_usd >= 7.0


class TestSwapModel:
    def test_no_overnight_no_swap(self, audusd_costs) -> None:
        cm = CostModel({"AUDUSD": audusd_costs})
        # Open + close same day, no midnight crossing
        open_ts = datetime(2026, 5, 11, 10, tzinfo=UTC)  # Monday
        close_ts = datetime(2026, 5, 11, 16, tzinfo=UTC)
        swap = cm.swap_for_held_overnight(
            instrument="AUDUSD",
            direction="long",
            lots=0.1,
            open_time_utc=open_ts,
            close_time_utc=close_ts,
        )
        assert swap == 0.0

    def test_one_midnight_long_negative_swap(self, audusd_costs) -> None:
        cm = CostModel({"AUDUSD": audusd_costs})
        # Mon 10:00 → Tue 16:00: one midnight (Tue 00:00). Tuesday is not Wed.
        open_ts = datetime(2026, 5, 11, 10, tzinfo=UTC)
        close_ts = datetime(2026, 5, 12, 16, tzinfo=UTC)
        swap = cm.swap_for_held_overnight(
            instrument="AUDUSD",
            direction="long",
            lots=0.1,
            open_time_utc=open_ts,
            close_time_utc=close_ts,
        )
        # -2.5 USD/lot/day * 0.1 lots = -0.25
        assert swap == pytest.approx(-0.25)

    def test_wednesday_triple_swap(self, audusd_costs) -> None:
        cm = CostModel({"AUDUSD": audusd_costs})
        # Hold across Tue 00:00 → Wed 00:00 → Thu 00:00
        # Tue 00:00 = into Tue (weekday 1) = 1x
        # Wed 00:00 = into Wed (weekday 2) = 3x (triple)
        # Thu 00:00 = into Thu (weekday 3) = 1x
        # Hold Mon afternoon → Thu afternoon: 3 midnights, one Wed-triple
        open_ts = datetime(2026, 5, 11, 14, tzinfo=UTC)  # Monday
        close_ts = datetime(2026, 5, 14, 14, tzinfo=UTC)  # Thursday
        swap = cm.swap_for_held_overnight(
            instrument="AUDUSD",
            direction="long",
            lots=1.0,
            open_time_utc=open_ts,
            close_time_utc=close_ts,
        )
        # -2.5 * (1 + 3 + 1) = -12.5
        assert swap == pytest.approx(-12.5)
