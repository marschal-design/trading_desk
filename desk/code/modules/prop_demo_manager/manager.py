"""PropDemoManager — compliance gate for proposed trade actions.

Order of checks (first failure short-circuits, returns Reject):
  1. Crisis lock — emergency override blocks everything
  2. Action type — close/modify always allowed (unless crisis)
  3. News restriction — RestrictionChecker.is_restricted_at(instrument, ts)
  4. Weekend close — ts.weekday() in rules.weekend_close_weekdays
  5. Account state staleness — no snapshot or too old
  6. Min account balance
  7. Daily DD breach — snapshot.dd_today_pct >= rules.effective_daily_dd_pct
  8. Total DD breach — snapshot.dd_total_pct >= rules.effective_total_dd_pct

Reason strings are STABLE — log analytics + tests assert on them:
  crisis_locked | news_restricted | weekend_closed | dd_daily_breach |
  dd_total_breach | account_state_stale | account_state_missing |
  balance_below_min | unknown_action
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import TYPE_CHECKING

from modules.account_state.computed import compute_dd_pct

if TYPE_CHECKING:
    from modules.account_state.models import AccountSnapshot
    from modules.news_importer.restriction_check import RestrictionChecker

    from .rules import ComplianceRules

_log = logging.getLogger(__name__)

# How stale a cached snapshot can be before we refuse to gate-check on it.
# 2× expected poll interval (10s default) = 20s.
STALE_SNAPSHOT_SECONDS = 20.0


class ActionType(StrEnum):
    OPEN_TRADE = "open_trade"
    CLOSE_TRADE = "close_trade"
    MODIFY_POSITION = "modify_position"


@dataclass(frozen=True)
class TradeActionRequest:
    """What the gate is being asked about."""

    action: ActionType
    account_id: str
    instrument: str
    when: datetime
    direction: str | None = None  # long / short — required for OPEN_TRADE
    lots: float | None = None  # required for OPEN_TRADE


@dataclass(frozen=True)
class AllowedDecision:
    allowed: bool
    reason: str  # stable string ("ok" when allowed)
    detail: str = ""


# Type alias for the state lookup callable.
StateLookup = Callable[[str], "AccountSnapshot | None"]
# Optional callable returning True iff crisis is active (defaults to False).
CrisisCheck = Callable[[], bool]
# Optional per-account configured nominal funded balance (the static total-DD anchor).
# Returns None when the account has no configured value → observed-equity fallback.
InitialBalanceLookup = Callable[[str], float | None]


class PropDemoManager:
    """Compliance gate. One instance per platform (rules are global)."""

    def __init__(
        self,
        *,
        rules: ComplianceRules,
        restriction_checker: RestrictionChecker | None,
        state_lookup: StateLookup,
        crisis_check: CrisisCheck | None = None,
        stale_snapshot_seconds: float = STALE_SNAPSHOT_SECONDS,
        initial_balance_lookup: InitialBalanceLookup | None = None,
    ) -> None:
        self.rules = rules
        self.restriction_checker = restriction_checker
        self.state_lookup = state_lookup
        self.crisis_check = crisis_check or (lambda: False)
        self.stale_snapshot_seconds = stale_snapshot_seconds
        # Config-first total-DD anchor: when set, the account's nominal funded
        # balance comes from here (e.g. manifest/platform.db), not observed equity.
        self.initial_balance_lookup = initial_balance_lookup

    def is_action_allowed(self, req: TradeActionRequest) -> AllowedDecision:
        # 1. Crisis lock — kills everything
        if self.crisis_check():
            return AllowedDecision(allowed=False, reason="crisis_locked", detail="crisis flag set")

        # 2. Close + modify always allowed past the crisis check
        if req.action == ActionType.CLOSE_TRADE:
            return AllowedDecision(allowed=True, reason="ok")
        if req.action == ActionType.MODIFY_POSITION:
            return AllowedDecision(allowed=True, reason="ok")
        if req.action != ActionType.OPEN_TRADE:
            return AllowedDecision(
                allowed=False,
                reason="unknown_action",
                detail=f"action={req.action!r}",
            )

        # 3. News restriction (instrument-scoped)
        if self.restriction_checker is not None and _is_restricted(
            self.restriction_checker, req.instrument, req.when
        ):
            return AllowedDecision(
                allowed=False,
                reason="news_restricted",
                detail=f"{req.instrument} restricted at {req.when.isoformat()}",
            )

        # 4. Weekend close
        if (
            self.rules.weekend_close_required
            and req.when.weekday() in self.rules.weekend_close_weekdays
        ):
            return AllowedDecision(
                allowed=False,
                reason="weekend_closed",
                detail=f"weekday={req.when.weekday()}",
            )

        # 5-8. Account-state-dependent checks (snapshot lookup)
        snap = self.state_lookup(req.account_id)
        if snap is None:
            return AllowedDecision(
                allowed=False,
                reason="account_state_missing",
                detail=f"no snapshot for {req.account_id}",
            )

        snap_age = (req.when - _aware(snap.ts_utc)).total_seconds()
        if snap_age > self.stale_snapshot_seconds:
            return AllowedDecision(
                allowed=False,
                reason="account_state_stale",
                detail=f"snapshot {snap_age:.1f}s old (limit {self.stale_snapshot_seconds:.0f}s)",
            )

        if snap.balance < self.rules.min_account_balance_usd:
            return AllowedDecision(
                allowed=False,
                reason="balance_below_min",
                detail=f"balance={snap.balance:.2f} < min={self.rules.min_account_balance_usd:.2f}",
            )

        daily_threshold = self.rules.effective_daily_dd_pct()
        if daily_threshold is not None and snap.dd_today_pct >= daily_threshold:
            return AllowedDecision(
                allowed=False,
                reason="dd_daily_breach",
                detail=f"dd_today_pct={snap.dd_today_pct:.2f} >= threshold={daily_threshold:.2f}",
            )

        total_threshold = self.rules.effective_total_dd_pct()
        if total_threshold is not None:
            dd_total = self._effective_total_dd_pct(snap)
            if dd_total >= total_threshold:
                return AllowedDecision(
                    allowed=False,
                    reason="dd_total_breach",
                    detail=(
                        f"dd_total_pct={dd_total:.2f} (anchor={self.rules.total_dd_anchor}) "
                        f">= threshold={total_threshold:.2f}"
                    ),
                )

        return AllowedDecision(allowed=True, reason="ok")

    def _effective_total_dd_pct(self, snap: AccountSnapshot) -> float:
        """Total-DD per the profile's anchor. For total_dd_anchor="initial_balance":
        a STATIC floor from the nominal funded balance (a profit-cushioned account isn't
        locked early, and the floor can't drift on a restart). Anchor resolution is
        config-FIRST — the configured value (manifest/platform.db) wins; otherwise the
        observed first-poll balance carried on the snapshot; otherwise the
        publisher-computed trailing all-time-peak drawdown."""
        if self.rules.total_dd_anchor == "initial_balance":
            anchor: float | None = None
            if self.initial_balance_lookup is not None:
                anchor = self.initial_balance_lookup(snap.account_id)
            if not anchor and snap.initial_balance > 0:
                anchor = snap.initial_balance  # observed fallback
            if anchor and anchor > 0:
                return compute_dd_pct(anchor, snap.equity)
        return snap.dd_total_pct


def _is_restricted(checker, instrument: str, when: datetime) -> bool:  # noqa: ANN001
    """Normalise the checker contract.

    The real ``RestrictionChecker`` returns a ``RestrictionResult`` (a dataclass,
    therefore always truthy); test doubles return a plain bool. Truth-testing the
    raw return value blocked every order whenever the real checker was wired, so we
    read the flag explicitly and only fall back to bool() for the stubs.
    """
    result = checker.is_restricted_at(instrument, when)
    return bool(getattr(result, "is_restricted", result))


def _aware(ts: datetime) -> datetime:
    """Ensure a datetime is tz-aware (UTC) for safe subtraction."""
    if ts.tzinfo is None:
        return ts.replace(tzinfo=UTC)
    return ts
