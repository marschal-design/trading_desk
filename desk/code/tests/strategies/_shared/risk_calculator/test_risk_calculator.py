"""Tests for strategies._shared.risk_calculator."""

from __future__ import annotations

import pytest
from strategies._shared.risk_calculator import (
    compute_lots_for_risk,
    compute_margin_required,
)

# ---------- compute_lots_for_risk ----------


class TestComputeLotsForRisk:
    def test_basic_audusd_scenario(self) -> None:
        # AUDUSD: pip value $10 per lot. Risk $100, SL 20 pips
        # lots = 100 / (20 × 10) = 0.50
        lots = compute_lots_for_risk(
            risk_usd=100,
            sl_pips=20,
            instrument="AUDUSD",
            broker="icmarkets",
            pip_value_fn=lambda b, i: 10.0,
        )
        assert lots == 0.50

    def test_clamp_to_min(self) -> None:
        # Risk so small that computed lots < min_lots
        lots = compute_lots_for_risk(
            risk_usd=1,
            sl_pips=1000,
            instrument="AUDUSD",
            broker="icmarkets",
            pip_value_fn=lambda b, i: 10.0,
            min_lots=0.01,
        )
        assert lots == 0.01

    def test_clamp_to_max(self) -> None:
        # Huge risk → clamped to max
        lots = compute_lots_for_risk(
            risk_usd=1_000_000,
            sl_pips=10,
            instrument="AUDUSD",
            broker="icmarkets",
            pip_value_fn=lambda b, i: 10.0,
            max_lots=50.0,
        )
        assert lots == 50.0

    def test_rounding_down_to_lot_step(self) -> None:
        # 0.077 lots → should round DOWN to 0.07
        lots = compute_lots_for_risk(
            risk_usd=15.4,
            sl_pips=20,
            instrument="AUDUSD",
            broker="icmarkets",
            pip_value_fn=lambda b, i: 10.0,
            lot_step=0.01,
        )
        # 15.4 / (20 × 10) = 0.077 → floor to 0.07
        assert lots == 0.07

    def test_negative_risk_raises(self) -> None:
        with pytest.raises(ValueError, match="risk_usd must be > 0"):
            compute_lots_for_risk(
                risk_usd=-100,
                sl_pips=20,
                instrument="AUDUSD",
                broker="icmarkets",
                pip_value_fn=lambda b, i: 10.0,
            )

    def test_negative_sl_raises(self) -> None:
        with pytest.raises(ValueError, match="sl_pips must be > 0"):
            compute_lots_for_risk(
                risk_usd=100,
                sl_pips=-10,
                instrument="AUDUSD",
                broker="icmarkets",
                pip_value_fn=lambda b, i: 10.0,
            )

    def test_zero_pip_value_raises(self) -> None:
        with pytest.raises(ValueError, match="non-positive value 0"):
            compute_lots_for_risk(
                risk_usd=100,
                sl_pips=20,
                instrument="UNKNOWN",
                broker="icmarkets",
                pip_value_fn=lambda b, i: 0.0,
            )

    def test_di_resolver_receives_correct_args(self) -> None:
        received = []

        def spy_resolver(broker: str, instrument: str) -> float:
            received.append((broker, instrument))
            return 10.0

        compute_lots_for_risk(
            risk_usd=100,
            sl_pips=20,
            instrument="XAUUSD",
            broker="ftmo",
            pip_value_fn=spy_resolver,
        )
        assert received == [("ftmo", "XAUUSD")]


# ---------- compute_margin_required ----------


class TestComputeMarginRequired:
    def test_basic_audusd(self) -> None:
        # 0.5 lots × 100k contract × price 0.65 / lev 500 = $65
        margin = compute_margin_required(
            lots=0.5,
            instrument="AUDUSD",
            broker="icmarkets",
            price=0.65,
            leverage_fn=lambda b, i: 500.0,
        )
        assert margin == pytest.approx(65.0)

    def test_custom_contract_size_xauusd(self) -> None:
        # XAUUSD: contract size 100 oz. 1.0 lot × 100 × $2000 / lev 100 = $2000
        margin = compute_margin_required(
            lots=1.0,
            instrument="XAUUSD",
            broker="ftmo",
            price=2000.0,
            leverage_fn=lambda b, i: 100.0,
            contract_size=100.0,
        )
        assert margin == pytest.approx(2000.0)

    def test_negative_lots_raises(self) -> None:
        with pytest.raises(ValueError, match="lots must be > 0"):
            compute_margin_required(
                lots=-1.0,
                instrument="AUDUSD",
                broker="icmarkets",
                price=0.65,
                leverage_fn=lambda b, i: 500.0,
            )

    def test_zero_leverage_raises(self) -> None:
        with pytest.raises(ValueError, match="non-positive value 0"):
            compute_margin_required(
                lots=0.5,
                instrument="AUDUSD",
                broker="icmarkets",
                price=0.65,
                leverage_fn=lambda b, i: 0.0,
            )

    def test_negative_price_raises(self) -> None:
        with pytest.raises(ValueError, match="price must be > 0"):
            compute_margin_required(
                lots=0.5,
                instrument="AUDUSD",
                broker="icmarkets",
                price=-0.65,
                leverage_fn=lambda b, i: 500.0,
            )
