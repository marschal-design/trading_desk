"""Tests for config.compose — L1⊕L2⊕L3⊕L4 → EffectiveConfig. Doctrine §15.1."""

from __future__ import annotations

import pytest

from config.compose import (
    ConfigComposeError,
    LockedFieldOverrideError,
    compose_effective,
)
from config.schemas import (
    AccountConfigV1,
    PlatformConfigV1,
    StrategyDefaultConfigV1,
    StrategyInstanceOverrideV1,
)


def _baseline_layers():
    L1 = PlatformConfigV1()
    L2 = AccountConfigV1(
        account_id="ic-demo-001",
        prop_firm="ic_markets",
        account_type="demo",
    )
    L3 = StrategyDefaultConfigV1(
        strategy_id="audusd-asia",
        strategy_version="1.0.0",
        instrument="AUDUSD",
        timeframe="1H",
    )
    L4 = StrategyInstanceOverrideV1(instance_name="audusd-asia.1003.demo2.run1")
    return L1, L2, L3, L4


class TestComposeBasic:
    def test_no_override_uses_defaults(self) -> None:
        L1, L2, L3, L4 = _baseline_layers()
        eff = compose_effective(platform=L1, account=L2, strat_default=L3, instance_override=L4)
        assert eff.instance_name == "audusd-asia.1003.demo2.run1"
        assert eff.account_id == "ic-demo-001"
        assert eff.strategy_id == "audusd-asia"
        assert eff.must_respect_restricted_events is True
        assert eff.weekend_close is True
        assert eff.hash_chain_enabled is True
        assert eff.max_dd_pct == 4.5
        assert eff.risk_pct == 0.5
        assert eff.claude_enabled is False

    def test_l4_overrides_tunable_field(self) -> None:
        L1, L2, L3, _ = _baseline_layers()
        L4 = StrategyInstanceOverrideV1(
            instance_name="x.1.demo.run1",
            risk_pct=0.75,  # type: ignore[call-arg]
        )
        eff = compose_effective(platform=L1, account=L2, strat_default=L3, instance_override=L4)
        assert eff.risk_pct == 0.75

    def test_l4_overrides_claude_flag(self) -> None:
        L1, L2, L3, _ = _baseline_layers()
        L4 = StrategyInstanceOverrideV1(
            instance_name="x.1.demo.run1",
            claude_enabled=True,  # type: ignore[call-arg]
            claude_pattern_a_enabled=True,  # type: ignore[call-arg]
        )
        eff = compose_effective(platform=L1, account=L2, strat_default=L3, instance_override=L4)
        assert eff.claude_enabled is True
        assert eff.claude_pattern_a_enabled is True


class TestLockedFieldRejection:
    def test_l4_cannot_override_must_respect_restricted_events(self) -> None:
        L1, L2, L3, _ = _baseline_layers()
        L4 = StrategyInstanceOverrideV1(
            instance_name="x.1.demo.run1",
            must_respect_restricted_events=False,  # type: ignore[call-arg]
        )
        with pytest.raises(LockedFieldOverrideError) as exc_info:
            compose_effective(platform=L1, account=L2, strat_default=L3, instance_override=L4)
        assert "must_respect_restricted_events" in str(exc_info.value)

    def test_l4_cannot_override_max_dd_pct(self) -> None:
        L1, L2, L3, _ = _baseline_layers()
        L4 = StrategyInstanceOverrideV1(
            instance_name="x.1.demo.run1",
            max_dd_pct=8.0,  # type: ignore[call-arg]
        )
        with pytest.raises(LockedFieldOverrideError):
            compose_effective(platform=L1, account=L2, strat_default=L3, instance_override=L4)

    def test_l4_cannot_override_weekend_close(self) -> None:
        L1, L2, L3, _ = _baseline_layers()
        L4 = StrategyInstanceOverrideV1(
            instance_name="x.1.demo.run1",
            weekend_close=False,  # type: ignore[call-arg]
        )
        with pytest.raises(LockedFieldOverrideError):
            compose_effective(platform=L1, account=L2, strat_default=L3, instance_override=L4)

    def test_l4_cannot_override_hash_chain_enabled(self) -> None:
        L1, L2, L3, _ = _baseline_layers()
        L4 = StrategyInstanceOverrideV1(
            instance_name="x.1.demo.run1",
            hash_chain_enabled=False,  # type: ignore[call-arg]
        )
        with pytest.raises(LockedFieldOverrideError):
            compose_effective(platform=L1, account=L2, strat_default=L3, instance_override=L4)

    def test_locked_field_attempt_lists_in_context(self) -> None:
        """The error context should list which locked fields were attempted."""
        L1, L2, L3, _ = _baseline_layers()
        L4 = StrategyInstanceOverrideV1(
            instance_name="x.1.demo.run1",
            must_respect_restricted_events=False,  # type: ignore[call-arg]
            weekend_close=False,  # type: ignore[call-arg]
        )
        with pytest.raises(LockedFieldOverrideError) as exc_info:
            compose_effective(platform=L1, account=L2, strat_default=L3, instance_override=L4)
        ctx = exc_info.value.context
        attempted = ctx["locked_fields_attempted"]
        assert "must_respect_restricted_events" in attempted
        assert "weekend_close" in attempted


class TestUnknownFields:
    def test_unknown_field_in_l4_rejected(self) -> None:
        L1, L2, L3, _ = _baseline_layers()
        L4 = StrategyInstanceOverrideV1(
            instance_name="x.1.demo.run1",
            random_field="value",  # type: ignore[call-arg]
        )
        with pytest.raises(ConfigComposeError) as exc_info:
            compose_effective(platform=L1, account=L2, strat_default=L3, instance_override=L4)
        assert "random_field" in str(exc_info.value)
