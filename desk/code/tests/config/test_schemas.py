"""Tests for config.schemas — 4-layer Pydantic models. Doctrine §15.1-2."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from config.schemas import (
    LOCKED_FIELDS,
    AccountConfigV1,
    LogRetentionConfig,
    PlatformConfigV1,
    StrategyDefaultConfigV1,
    StrategyInstanceOverrideV1,
)


class TestPlatformConfigV1:
    def test_default_values(self) -> None:
        c = PlatformConfigV1()
        assert c.schema_version == 1
        assert c.must_respect_restricted_events is True
        assert c.weekend_close is True
        assert c.hash_chain_enabled is True
        assert c.audit_retention_live == "forever"
        assert c.cost_budget_monthly_usd is None  # CLI mode default

    def test_immutable(self) -> None:
        c = PlatformConfigV1()
        with pytest.raises(Exception):  # noqa: B017 — frozen-model violation; type varies by Pydantic version
            c.must_respect_restricted_events = False  # type: ignore[misc]

    def test_extra_field_rejected(self) -> None:
        with pytest.raises(ValidationError):
            PlatformConfigV1(unknown_field="value")  # type: ignore[call-arg]

    def test_log_retention_nested(self) -> None:
        c = PlatformConfigV1(log_retention=LogRetentionConfig(hot_days=120))
        assert c.log_retention.hot_days == 120


class TestAccountConfigV1:
    def test_basic_construction(self) -> None:
        c = AccountConfigV1(
            account_id="ic-demo-001",
            prop_firm="ic_markets",
            account_type="demo",
        )
        assert c.account_id == "ic-demo-001"
        assert c.max_dd_pct == 4.5  # default safety margin

    def test_invalid_prop_firm_rejected(self) -> None:
        with pytest.raises(ValidationError):
            AccountConfigV1(
                account_id="x",
                prop_firm="random_broker",  # type: ignore[arg-type]
            )

    def test_max_dd_bounds(self) -> None:
        # > 10 rejected
        with pytest.raises(ValidationError):
            AccountConfigV1(account_id="x", prop_firm="demo", max_dd_pct=15.0)
        # 0 rejected
        with pytest.raises(ValidationError):
            AccountConfigV1(account_id="x", prop_firm="demo", max_dd_pct=0)

    def test_dpapi_reference_field(self) -> None:
        c = AccountConfigV1(
            account_id="ic-demo-001",
            prop_firm="ic_markets",
            login_ref="@dpapi:mt5_login_demo1",
            password_ref="@dpapi:mt5_pass_demo1",
        )
        # Schema accepts the placeholder; resolver runs separately
        assert c.login_ref == "@dpapi:mt5_login_demo1"


class TestStrategyDefaultConfigV1:
    def test_basic_construction(self) -> None:
        c = StrategyDefaultConfigV1(
            strategy_id="audusd-asia",
            strategy_version="1.0.0",
            instrument="AUDUSD",
            timeframe="1H",
        )
        assert c.claude_enabled is False  # default off
        assert c.claude_pattern_a_enabled is False
        assert c.claude_pattern_e_enabled is False

    def test_entry_window_tuple(self) -> None:
        c = StrategyDefaultConfigV1(
            strategy_id="x",
            strategy_version="1.0.0",
            instrument="AUDUSD",
            timeframe="1H",
            entry_window_utc=("00:00", "06:00"),
        )
        assert c.entry_window_utc == ("00:00", "06:00")


class TestStrategyInstanceOverrideV1:
    def test_extra_fields_allowed(self) -> None:
        """L4 allows extra fields so users can override tunables."""
        c = StrategyInstanceOverrideV1(
            instance_name="audusd-asia.1003.demo2.run1",
            risk_pct=0.75,  # type: ignore[call-arg]
            min_setup_quality=0.7,  # type: ignore[call-arg]
        )
        assert c.instance_name == "audusd-asia.1003.demo2.run1"
        # extra fields accessible via model_dump
        d = c.model_dump()
        assert d["risk_pct"] == 0.75


class TestLockedFieldsConstant:
    def test_locked_fields_includes_compliance(self) -> None:
        assert "must_respect_restricted_events" in LOCKED_FIELDS
        assert "weekend_close" in LOCKED_FIELDS
        assert "max_dd_pct" in LOCKED_FIELDS
        assert "hash_chain_enabled" in LOCKED_FIELDS

    def test_locked_fields_does_not_include_tunables(self) -> None:
        assert "risk_pct" not in LOCKED_FIELDS
        assert "claude_enabled" not in LOCKED_FIELDS
        assert "min_setup_quality" not in LOCKED_FIELDS
