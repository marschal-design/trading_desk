"""InstrumentSpecProvider — the deterministic spec table behind risk-based sizing (10.B)."""

from __future__ import annotations

import pytest

from modules.risk import InstrumentSpec, InstrumentSpecProvider, UnknownInstrumentError

# Real IC Markets values (discover_instrument_specs probe 2026-06-04): BTCUSD 1 lot = 1 BTC,
# tick 0.01 worth $0.01 → a $1 move on 1 lot = $1.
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
        "ETHUSD": {
            "tick_size": 0.01,
            "tick_value": 0.01,
            "contract_size": 1.0,
            "volume_min": 0.01,
            "volume_max": 10.0,
            "volume_step": 0.01,
        },
    }
}


@pytest.fixture
def provider() -> InstrumentSpecProvider:
    return InstrumentSpecProvider.from_dict(_SPECS)


def test_get_and_require(provider: InstrumentSpecProvider) -> None:
    spec = provider.require("ic_markets", "BTCUSD")
    assert isinstance(spec, InstrumentSpec)
    assert spec.tick_size == 0.01
    assert spec.tick_value == 0.01
    assert spec.volume_min == 0.01
    assert provider.get("ic_markets", "ETHUSD") is not None


def test_broker_key_normalized(provider: InstrumentSpecProvider) -> None:
    # 'icmarkets' / 'IC Markets' resolve to the same bucket as 'ic_markets'.
    assert provider.get("icmarkets", "BTCUSD") is not None
    assert provider.get("IC Markets", "BTCUSD") is not None


def test_unknown_instrument_fails_closed(provider: InstrumentSpecProvider) -> None:
    assert provider.get("ic_markets", "DOGEUSD") is None
    with pytest.raises(UnknownInstrumentError):
        provider.require("ic_markets", "DOGEUSD")
    with pytest.raises(UnknownInstrumentError):
        provider.require("unknown_broker", "BTCUSD")


def test_pip_value_fn_returns_tick_value(provider: InstrumentSpecProvider) -> None:
    fn = provider.pip_value_fn()
    assert fn("ic_markets", "BTCUSD") == 0.01


def test_sl_pips_conversion(provider: InstrumentSpecProvider) -> None:
    # entry 65000, stop 64500 → 500 price units / 0.01 tick = 50000 pips
    pips = provider.sl_pips(broker="ic_markets", instrument="BTCUSD", entry=65000.0, stop=64500.0)
    assert pips == pytest.approx(50_000.0)


def test_loss_usd_is_broker_exact(provider: InstrumentSpecProvider) -> None:
    spec = provider.require("ic_markets", "BTCUSD")
    # 2 lots BTC, $500 adverse move → 500/0.01 * 0.01 * 2 = $1000
    assert spec.loss_usd(price_move=500.0, lots=2.0) == pytest.approx(1000.0)


def test_integration_with_compute_lots_for_risk(provider: InstrumentSpecProvider) -> None:
    """End-to-end: 1% of a 100k account on a $500 BTC stop → 2.0 lots (risk == $1000)."""
    from strategies._shared.risk_calculator import compute_lots_for_risk

    spec = provider.require("ic_markets", "BTCUSD")
    risk_usd = 100_000.0 * 0.01  # 1% = 1000
    sl_pips = provider.sl_pips(
        broker="ic_markets", instrument="BTCUSD", entry=65_000.0, stop=64_500.0
    )
    lots = compute_lots_for_risk(
        risk_usd=risk_usd,
        sl_pips=sl_pips,
        instrument="BTCUSD",
        broker="ic_markets",
        pip_value_fn=provider.pip_value_fn(),
        min_lots=spec.volume_min,
        max_lots=spec.volume_max,
        lot_step=spec.volume_step,
    )
    assert lots == pytest.approx(2.0)
    # And the realized risk at that size matches the intended risk exactly.
    assert spec.loss_usd(price_move=500.0, lots=lots) == pytest.approx(1000.0)


def test_loads_real_specs_file() -> None:
    """Smoke: the committed desk/config/instrument_specs.json loads + has BTC/ETH."""
    p = InstrumentSpecProvider()  # default path
    btc = p.get("ic_markets", "BTCUSD")
    eth = p.get("ic_markets", "ETHUSD")
    assert btc is not None and btc.tick_value > 0
    assert eth is not None and eth.tick_value > 0
