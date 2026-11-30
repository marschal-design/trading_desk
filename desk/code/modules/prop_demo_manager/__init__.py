"""prop/demo-manager — compliance gate for trade actions.

Per Phase 4 design (2026-05-11):
  - FTMO-strict rules apply to ALL accounts by default (demo + live).
    Train discipline on demo so live = same gates. No Claude veto bypass.
  - News-restricted events = hard no-trade (not soft warn).
  - DD% check uses cached snapshot from AccountStateProvider — gate-check
    is hot path, sync RPC would add latency.

Usage:
    manager = PropDemoManager(
        rules=ComplianceRules.load(rules_path),
        restriction_checker=news_restriction_checker,
        state_lookup=account_state_provider.latest,  # callable
    )
    decision = manager.is_action_allowed(TradeActionRequest(...))
    if not decision.allowed:
        log_block(decision.reason, decision.detail)
"""

from .manager import (
    ActionType,
    AllowedDecision,
    PropDemoManager,
    TradeActionRequest,
)
from .rules import ComplianceRules

# Phase 6d.7: GatedAccountHandle decorator removed. The compliance gate is
# now injected into BusAccountHandle as a `gate_check` callable. See
# STRATEGY_TEMPLATE_GUIDE.md interface v2 section.

__all__ = [
    "ActionType",
    "AllowedDecision",
    "ComplianceRules",
    "PropDemoManager",
    "TradeActionRequest",
]
