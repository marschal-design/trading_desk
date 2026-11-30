"""Phase 10.G: PropDemoManagerWinglet live-applies an edited total-DD anchor
(account.config.updated.<id>) without a brain restart."""

from __future__ import annotations

from modules.prop_demo_manager.rules import ComplianceRules
from modules.prop_demo_manager.winglet import PropDemoManagerWinglet


def _wg(initial: dict | None = None) -> PropDemoManagerWinglet:
    return PropDemoManagerWinglet(
        rules=ComplianceRules(name="test"),
        restriction_checker=None,
        initial_balance_by_account=initial,
    )


def test_account_config_updated_sets_anchor() -> None:
    wg = _wg({})
    assert wg._initial_balance_lookup("ic_demo_5") is None
    wg._handle_account_config_updated({"account_id": "ic_demo_5", "initial_balance_usd": 100000})
    assert wg._initial_balance_lookup("ic_demo_5") == 100000.0


def test_account_config_updated_overrides_existing() -> None:
    wg = _wg({"ic_demo_5": 100000.0})
    wg._handle_account_config_updated({"account_id": "ic_demo_5", "initial_balance_usd": 50000})
    assert wg._initial_balance_lookup("ic_demo_5") == 50000.0


def test_account_config_updated_ignores_missing_fields() -> None:
    wg = _wg({"ic_demo_5": 100000.0})
    wg._handle_account_config_updated({"account_id": "ic_demo_5"})  # no initial_balance_usd
    assert wg._initial_balance_lookup("ic_demo_5") == 100000.0  # unchanged
    wg._handle_account_config_updated({"initial_balance_usd": 1})  # no account_id
    assert wg._initial_balance_lookup("ic_demo_5") == 100000.0
