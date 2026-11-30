"""Portfolio open-risk hard gate (Phase 10 #12 / 10.D).

The gate refuses a new entry when the SUM of open risk across instances on one account,
plus the candidate's risk, would exceed the account's open-risk budget. Tested at the
orchestrator helpers (where the cross-instance journals + governor data live)."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from db.models import Account, Trade
from modules.paper_trader import load_default_costs
from modules.prop_demo_manager.manager import PropDemoManager
from modules.prop_demo_manager.rules import ComplianceRules
from modules.risk import InstrumentSpecProvider, RiskGovernor
from modules.strategy_harness import Direction, OrderRequest, TemplateLoader
from modules.strategy_harness.winglet import OrchestratorWinglet, SpawnConfig
from tests.helpers.db import make_prod_engines

REPO_ROOT = Path(__file__).resolve().parents[5]
DEFAULT_COSTS_PATH = REPO_ROOT / "desk" / "paper" / "default_costs.json"

_BTC_SPECS = {
    "ic_markets": {
        "BTCUSD": {
            "tick_size": 0.01,
            "tick_value": 0.01,
            "contract_size": 1.0,
            "volume_min": 0.01,
            "volume_max": 10.0,
            "volume_step": 0.01,
        }
    }
}


def _open_trade(account_id: str, tid: str, risk: float) -> Trade:
    return Trade(
        trade_id=tid,
        instance_id=f"v2-btc-simpel.18001.{account_id}.x",
        account_id=account_id,
        account_type="demo",
        magic=18001001,
        instrument="BTCUSD",
        direction="long",
        entry_time=datetime.now(tz=UTC),
        entry_price=65000.0,
        entry_size_lots=0.5,
        stop_price=64500.0,
        target_price=66000.0,
        risk_at_entry_usd=risk,
        target_at_entry_usd=risk * 2,
        rr_at_entry=2.0,
        status="open",
    )


def _order(lots: float) -> OrderRequest:
    return OrderRequest(
        instrument="BTCUSD",
        direction=Direction.LONG,
        lots=lots,
        stop_price=64500.0,
        target_price=66000.0,
        est_entry_price=65000.0,
    )


@pytest.fixture
def wg(tmp_path: Path):
    engines = make_prod_engines(tmp_path)
    with Session(engines.platform) as s:
        s.add(
            Account(
                account_id="ic_demo_5",
                broker="ic_markets",
                account_type="demo",
                daily_dd_budget_pct=5.0,
            )
        )
        s.commit()
    with Session(engines.journals) as s:
        s.add(_open_trade("ic_demo_5", "t1", 2000.0))
        s.add(_open_trade("ic_demo_5", "t2", 1900.0))  # account open risk = 3900
        s.commit()
    rules = ComplianceRules(name="t", max_open_risk_pct=4.0)  # budget = 4% × 100k = $4000
    mgr = PropDemoManager(rules=rules, restriction_checker=None, state_lookup=lambda _a: None)
    cfg = SpawnConfig(
        template_loader=TemplateLoader(),
        template_dirs={},
        instance_root=tmp_path / "inst",
        platform_engine=engines.platform,
        journals_engine=engines.journals,
        cost_model=load_default_costs(DEFAULT_COSTS_PATH),
        prop_demo_manager=mgr,
        risk_governor=RiskGovernor(InstrumentSpecProvider.from_dict(_BTC_SPECS)),
    )
    w = OrchestratorWinglet(spawn_config=cfg)
    yield w, rules
    engines.dispose_all()


def test_account_open_risk_sum(wg) -> None:
    w, _ = wg
    assert w._account_open_risk_usd("ic_demo_5") == pytest.approx(3900.0)
    assert w._account_open_risk_usd("ic_demo_6") == pytest.approx(0.0)  # no trades


def test_open_risk_breach_blocks_over_budget(wg) -> None:
    w, rules = wg
    # 0.5 lot BTC @ 500 stop = $250 candidate. 3900 + 250 = 4150 > 4000 → breach.
    breach = w._open_risk_breach("ic_demo_5", _order(0.5), rules)
    assert breach is not None
    assert "budget" in breach


def test_open_risk_allows_under_budget(wg) -> None:
    w, rules = wg
    # 0.1 lot = $50 candidate. 3900 + 50 = 3950 < 4000 → allowed.
    assert w._open_risk_breach("ic_demo_5", _order(0.1), rules) is None


def test_open_risk_disabled_when_no_budget(wg) -> None:
    w, _ = wg
    no_budget = ComplianceRules(name="t", max_open_risk_pct=None)
    # Even a huge candidate is allowed when the budget is unset (back-compat).
    assert w._open_risk_breach("ic_demo_5", _order(5.0), no_budget) is None


# ---------- Executor-side validation (audit C3 / H12) ----------


def test_open_risk_denies_without_reference_price(wg) -> None:
    w, rules = wg
    order = OrderRequest(
        instrument="BTCUSD",
        direction=Direction.LONG,
        lots=0.5,
        stop_price=64500.0,
        target_price=66000.0,
    )
    breach = w._open_risk_breach("ic_demo_5", order, rules)
    assert breach is not None
    assert "cannot be assessed" in breach


def test_open_risk_denies_when_journal_unreadable(wg, monkeypatch) -> None:
    w, rules = wg
    monkeypatch.setattr(w, "_account_open_risk_usd", lambda _a: None)
    assert w._open_risk_breach("ic_demo_5", _order(0.1), rules) is not None
