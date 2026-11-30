"""RiskGovernor — authoritative sizing + risk% precedence (10.B)."""

from __future__ import annotations

import pytest

from modules.risk import InstrumentSpecProvider, RiskGovernor, resolve_risk_pct

_SPECS = {
    "ic_markets": {
        "BTCUSD": {
            "tick_size": 0.01,
            "tick_value": 0.01,
            "contract_size": 1.0,
            "volume_min": 0.01,
            "volume_max": 10.0,
            "volume_step": 0.01,
        },
        "XRPUSD": {
            "tick_size": 0.0001,
            "tick_value": 0.0001,
            "contract_size": 1.0,
            "volume_min": 100.0,
            "volume_max": 1000.0,
            "volume_step": 0.01,
        },
    }
}


@pytest.fixture
def gov() -> RiskGovernor:
    return RiskGovernor(InstrumentSpecProvider.from_dict(_SPECS))


# ---------- risk% precedence (account = CAP) ----------


def test_precedence_instance_wins_under_cap() -> None:
    assert resolve_risk_pct(account_pct=2.0, template_pct=1.0, instance_pct=0.5) == 0.5


def test_precedence_template_when_no_instance() -> None:
    assert resolve_risk_pct(account_pct=2.0, template_pct=1.5, instance_pct=None) == 1.5


def test_account_is_a_hard_cap() -> None:
    # instance asks 5% but the account caps at 2% → 2%
    assert resolve_risk_pct(account_pct=2.0, template_pct=None, instance_pct=5.0) == 2.0
    # template asks 2% but account caps at 1% → 1%
    assert resolve_risk_pct(account_pct=1.0, template_pct=2.0, instance_pct=None) == 1.0


def test_no_account_cap_falls_back_to_platform_default_cap() -> None:
    # no explicit account ceiling → platform default (1%) is the cap, even if template asks 2%
    assert resolve_risk_pct(account_pct=None, template_pct=2.0, instance_pct=None) == 1.0


def test_account_can_raise_the_cap_explicitly() -> None:
    assert resolve_risk_pct(account_pct=3.0, template_pct=None, instance_pct=None) == 3.0


def test_all_none_is_platform_default() -> None:
    assert resolve_risk_pct(account_pct=None, template_pct=None, instance_pct=None) == 1.0


# ---------- sizing ----------


def test_size_ok_exact_risk(gov: RiskGovernor) -> None:
    r = gov.size_order(
        broker="ic_markets",
        instrument="BTCUSD",
        risk_base=100_000.0,
        risk_pct=1.0,
        entry=65_000.0,
        stop=64_500.0,
    )
    assert r.ok
    assert r.lots == pytest.approx(2.0)
    assert r.risk_usd == pytest.approx(1000.0)
    assert r.risk_usd_at_lots == pytest.approx(1000.0)  # exact, no over-risk
    assert r.reason is None


def test_size_unknown_instrument_fails_closed(gov: RiskGovernor) -> None:
    r = gov.size_order(
        broker="ic_markets",
        instrument="DOGEUSD",
        risk_base=100_000.0,
        risk_pct=1.0,
        entry=1.0,
        stop=0.9,
    )
    assert not r.ok
    assert r.reason == "unknown_instrument"
    assert r.lots == 0.0


def test_size_invalid_inputs(gov: RiskGovernor) -> None:
    assert (
        gov.size_order(
            broker="ic_markets",
            instrument="BTCUSD",
            risk_base=0.0,
            risk_pct=1.0,
            entry=65_000.0,
            stop=64_500.0,
        ).reason
        == "invalid_inputs"
    )
    assert (
        gov.size_order(
            broker="ic_markets",
            instrument="BTCUSD",
            risk_base=100_000.0,
            risk_pct=0.0,
            entry=65_000.0,
            stop=64_500.0,
        ).reason
        == "invalid_inputs"
    )
    assert (
        gov.size_order(
            broker="ic_markets",
            instrument="BTCUSD",
            risk_base=100_000.0,
            risk_pct=1.0,
            entry=65_000.0,
            stop=65_000.0,
        ).reason
        == "invalid_inputs"
    )


def test_size_below_min_lots_rejects_instead_of_over_risking(gov: RiskGovernor) -> None:
    # Tiny risk on a wide stop → risk-implied << volume_min (0.01). Clamping up would over-risk.
    r = gov.size_order(
        broker="ic_markets",
        instrument="BTCUSD",
        risk_base=10.0,
        risk_pct=0.01,
        entry=65_000.0,
        stop=64_500.0,
    )
    assert not r.ok
    assert r.reason == "below_min_lots"
    assert r.risk_implied_lots < 0.01

    # XRPUSD volume_min=100: small account + 1% on a 0.05 stop implies ~20 lots < 100 → reject.
    r2 = gov.size_order(
        broker="ic_markets",
        instrument="XRPUSD",
        risk_base=100.0,
        risk_pct=1.0,
        entry=0.50,
        stop=0.45,
    )
    assert not r2.ok
    assert r2.reason == "below_min_lots"
    assert r2.risk_implied_lots < 100.0


def test_size_above_max_clamps_down_under_risk(gov: RiskGovernor) -> None:
    # Enormous risk would imply > volume_max (10) lots → clamp DOWN to max (under-risk, safe).
    r = gov.size_order(
        broker="ic_markets",
        instrument="BTCUSD",
        risk_base=100_000_000.0,
        risk_pct=1.0,
        entry=65_000.0,
        stop=64_500.0,
    )
    assert r.ok
    assert r.lots == pytest.approx(10.0)  # volume_max
    assert r.risk_usd_at_lots < r.risk_usd  # under-risk, never over


def test_size_rounds_down_to_step(gov: RiskGovernor) -> None:
    # Choose inputs whose raw lots aren't a clean step multiple; result must round DOWN.
    r = gov.size_order(
        broker="ic_markets",
        instrument="BTCUSD",
        risk_base=100_000.0,
        risk_pct=1.0,
        entry=65_000.0,
        stop=64_700.0,
    )
    # distance 300 → sl_pips 30000 → raw = 1000/(30000*0.01)=3.333... → rounds to 3.33
    assert r.ok
    assert r.lots == pytest.approx(3.33)
    assert r.risk_usd_at_lots <= r.risk_usd  # rounding down never over-risks
