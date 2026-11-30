"""strategy-grouping — correlation/duplicate hotspot detection per account.

Per Phase 5 kickoff (2026-05-11) the MVP detection ruleset is TWO rules:

  A. Same-instrument concentration:
     ≥3 running instances on the same instrument on the same account
     → WARN finding (category: same_instrument_concentration)

  B. DD-budget exceed:
     sum of per-instance risk_per_trade_pct on one account exceeds
     account.daily_dd_budget_pct
     → CRITICAL finding (category: dd_budget_exceeded)

Both write to the shared FindingsStore (Phase 5 step 1). Correlation-based
hotspot detection is deferred to post-Phase-7 (needs correlation history
from analytics, which is itself post-MVP per doctrine).

Output channels:
  - `analytics.audit_findings` rows via FindingsStore
  - bus topic `strategy_grouping.conflict_detected` (Phase 6 wire-up)
  - notification CRITICAL on category=dd_budget_exceeded (MUSTDO bus
    wire-up will hook this)
"""

from .detector import (
    DDBudgetExceededFinding,
    SameInstrumentFinding,
    StrategyGroupingChecker,
)

__all__ = [
    "DDBudgetExceededFinding",
    "SameInstrumentFinding",
    "StrategyGroupingChecker",
]
