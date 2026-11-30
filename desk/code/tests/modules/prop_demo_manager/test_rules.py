"""ComplianceRules schema + loader tests."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from modules.prop_demo_manager import ComplianceRules

REPO_ROOT = Path(__file__).resolve().parents[5]
FTMO_RULES_PATH = REPO_ROOT / "desk" / "compliance" / "ftmo_rules.json"


class TestLoadFromDisk:
    def test_loads_ftmo_strict_profile(self) -> None:
        rules = ComplianceRules.load(FTMO_RULES_PATH)
        assert rules.name == "ftmo-strict"
        assert rules.max_daily_dd_pct == 5.0
        assert rules.max_total_dd_pct == 10.0
        assert rules.weekend_close_required is True
        assert rules.news_restriction_minutes_before == 70
        assert rules.news_restriction_minutes_after == 30


class TestSchemaValidation:
    def test_extra_field_rejected(self, tmp_path: Path) -> None:
        p = tmp_path / "bad.json"
        p.write_text(json.dumps({"name": "x", "unknown_field": "boom"}))
        with pytest.raises(ValidationError):
            ComplianceRules.load(p)

    def test_negative_dd_rejected(self, tmp_path: Path) -> None:
        p = tmp_path / "bad.json"
        p.write_text(json.dumps({"name": "x", "max_daily_dd_pct": -1.0}))
        with pytest.raises(ValidationError):
            ComplianceRules.load(p)


class TestEffectiveThresholds:
    def test_uses_safety_margin_when_set(self) -> None:
        r = ComplianceRules(
            name="t",
            max_daily_dd_pct=5.0,
            max_total_dd_pct=10.0,
            safety_margin_daily_dd_pct=4.5,
            safety_margin_total_dd_pct=9.5,
        )
        assert r.effective_daily_dd_pct() == 4.5
        assert r.effective_total_dd_pct() == 9.5

    def test_falls_to_max_when_no_margin(self) -> None:
        r = ComplianceRules(name="t", max_daily_dd_pct=5.0, max_total_dd_pct=10.0)
        assert r.effective_daily_dd_pct() == 5.0
        assert r.effective_total_dd_pct() == 10.0

    def test_returns_none_when_unset(self) -> None:
        r = ComplianceRules(name="t")
        assert r.effective_daily_dd_pct() is None
        assert r.effective_total_dd_pct() is None

    def test_zero_safety_margin_honored_not_treated_as_unset(self) -> None:
        # FIX#9: 0.0 ('trip on any loss') must NOT fall through to the looser cap.
        r = ComplianceRules(
            name="t",
            max_daily_dd_pct=5.0,
            safety_margin_daily_dd_pct=0.0,
            max_total_dd_pct=10.0,
            safety_margin_total_dd_pct=0.0,
        )
        assert r.effective_daily_dd_pct() == 0.0
        assert r.effective_total_dd_pct() == 0.0
