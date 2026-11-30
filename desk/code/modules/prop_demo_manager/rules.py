"""Compliance rules schema. Loaded from `desk/compliance/<profile>.json`."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class ComplianceRules(BaseModel):
    """One compliance profile. FTMO-strict is the default applied to all
    accounts per Phase 4 design decision.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(min_length=1)
    description: str = ""

    # DD thresholds (% of peak / day-start equity)
    max_daily_dd_pct: float | None = Field(default=None, ge=0)
    max_total_dd_pct: float | None = Field(default=None, ge=0)
    # Safety margin: gate trips at this softer level, leaving a buffer to
    # the hard FTMO limit. None = use max_*_dd_pct directly.
    safety_margin_daily_dd_pct: float | None = Field(default=None, ge=0)
    safety_margin_total_dd_pct: float | None = Field(default=None, ge=0)
    # Phase 10 (#10): what total-DD is measured against.
    #   "initial_balance" → static floor at (1 - max_total) × nominal start balance
    #     (FTMO-classic overall-loss; a profit-cushioned account is NOT locked early).
    #   "peak_equity"     → trailing all-time-peak drawdown (stricter once in profit).
    # Default keeps the legacy trailing behavior; deployed profiles set initial_balance.
    total_dd_anchor: Literal["initial_balance", "peak_equity"] = "peak_equity"

    # Phase 10 (#12): hard pre-trade cap on SUM of open risk across instances on one
    # account, as % of the fixed risk base. A new entry is refused if existing open
    # risk + the candidate's risk would exceed this. None = disabled (back-compat).
    max_open_risk_pct: float | None = Field(default=None, ge=0)

    # Weekend close
    weekend_close_required: bool = False
    # ISO weekday numbers: 0=Mon, 5=Sat, 6=Sun. List of days that are "weekend".
    weekend_close_weekdays: list[int] = Field(default_factory=lambda: [5, 6])

    # News restrictions
    news_restriction_minutes_before: int = Field(default=0, ge=0)
    news_restriction_minutes_after: int = Field(default=0, ge=0)

    # Account-level constraints
    min_trading_days_per_phase: int = Field(default=0, ge=0)
    min_account_balance_usd: float = Field(default=0.0, ge=0)

    @classmethod
    def load(cls, path: Path | str) -> ComplianceRules:
        """Load a profile JSON from disk."""
        p = Path(path)
        data = json.loads(p.read_text(encoding="utf-8"))
        return cls.model_validate(data)

    def effective_daily_dd_pct(self) -> float | None:
        """Threshold the gate trips at. Prefer safety_margin if set.
        FIX#9: `is None` (not `or`) so a deliberate 0.0 safety margin ('trip on
        any loss') is honored instead of silently falling through to the looser cap.
        """
        return (
            self.safety_margin_daily_dd_pct
            if self.safety_margin_daily_dd_pct is not None
            else self.max_daily_dd_pct
        )

    def effective_total_dd_pct(self) -> float | None:
        return (
            self.safety_margin_total_dd_pct
            if self.safety_margin_total_dd_pct is not None
            else self.max_total_dd_pct
        )
