"""analytics-module — read-only metrics + approved-strategy registry +
shared findings store.

Submodules:
  queries  — equity curves, daily P&L, win rate / avg R per instance
  registry — ApprovedStrategy CRUD (add/mark_assigned/mark_unassigned)
  findings — shared FindingsStore used by claude-cli-admin + strategy-grouping

Doctrine: read-only analyse + visualisatie. NIET strategy logic, NIET
trade actions. MVP scope per Phase 5 kickoff 2026-05-11:
  ✅ Equity curve per account (from account_state_snapshots)
  ✅ Daily P&L per account (from daily_account_summary)
  ✅ Win rate + avg R per instance (from journals.trades)
  ✅ ApprovedStrategyRegistry CRUD
  ✅ AuditFinding generic store
  ❌ Correlation matrix (post-Phase-7)
  ❌ R-distribution histogram (Phase 6 UI side)
"""

from .findings import (
    FindingSeverity,
    FindingsStore,
    FindingStatus,
    FindingSummary,
)
from .queries import (
    AccountHealth,
    DailyPnLRow,
    EquityPoint,
    InstanceCorrelation,
    InstancePerformance,
    InstanceStat,
    account_health,
    daily_pnl,
    equity_curve,
    instance_correlations,
    instance_performance,
    instance_stats,
    open_risk_usd,
)
from .registry import (
    ApprovedStrategyRegistry,
    ApprovedStrategyRow,
    AssignmentInfo,
)

__all__ = [
    "AccountHealth",
    "ApprovedStrategyRegistry",
    "ApprovedStrategyRow",
    "AssignmentInfo",
    "DailyPnLRow",
    "EquityPoint",
    "FindingSeverity",
    "FindingStatus",
    "FindingSummary",
    "FindingsStore",
    "InstanceCorrelation",
    "InstancePerformance",
    "InstanceStat",
    "account_health",
    "daily_pnl",
    "equity_curve",
    "instance_correlations",
    "instance_performance",
    "instance_stats",
    "open_risk_usd",
]
