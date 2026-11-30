"""PropDemoManager gate tests — DD / news / weekend / crisis / staleness."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from modules.account_state.models import AccountSnapshot
from modules.prop_demo_manager import (
    ActionType,
    ComplianceRules,
    PropDemoManager,
    TradeActionRequest,
)

REPO_ROOT = Path(__file__).resolve().parents[5]
FTMO_RULES_PATH = REPO_ROOT / "desk" / "compliance" / "ftmo_rules.json"


# ---------- Helpers ----------


def _snap(
    *,
    account_id: str = "demo1",
    ts: datetime,
    balance: float = 10000.0,
    equity: float = 10000.0,
    dd_today_pct: float = 0.0,
    dd_total_pct: float = 0.0,
    initial_balance: float = 0.0,
    peak_equity_all_time: float | None = None,
) -> AccountSnapshot:
    return AccountSnapshot(
        account_id=account_id,
        ts_utc=ts,
        balance=balance,
        equity=equity,
        margin=0.0,
        free_margin=equity,
        margin_level_pct=0.0,
        floating_pnl_usd=equity - balance,
        day_start_balance=balance,
        day_start_equity=balance,
        peak_equity_today=balance,
        peak_equity_all_time=balance if peak_equity_all_time is None else peak_equity_all_time,
        initial_balance=initial_balance,
        dd_today_pct=dd_today_pct,
        dd_total_pct=dd_total_pct,
    )


class StateCache:
    """Test double for state_lookup callable."""

    def __init__(self) -> None:
        self.snapshots: dict[str, AccountSnapshot] = {}

    def __call__(self, account_id: str) -> AccountSnapshot | None:
        return self.snapshots.get(account_id)

    def set(self, snap: AccountSnapshot) -> None:
        self.snapshots[snap.account_id] = snap


class FakeRestrictionChecker:
    def __init__(self) -> None:
        self.restricted: set[tuple[str, datetime]] = set()
        self.always_restrict: set[str] = set()

    def is_restricted_at(self, instrument: str, when: datetime) -> bool:
        if instrument in self.always_restrict:
            return True
        return (instrument, when) in self.restricted


# A safe weekday (Monday 2026-05-11) at 09:00 UTC
SAFE_TIME = datetime(2026, 5, 11, 9, 0, tzinfo=UTC)
WEEKEND_TIME = datetime(2026, 5, 9, 9, 0, tzinfo=UTC)  # Saturday


@pytest.fixture
def rules() -> ComplianceRules:
    return ComplianceRules.load(FTMO_RULES_PATH)


@pytest.fixture
def state_cache() -> StateCache:
    return StateCache()


@pytest.fixture
def restriction_checker() -> FakeRestrictionChecker:
    return FakeRestrictionChecker()


@pytest.fixture
def manager(rules, restriction_checker, state_cache) -> PropDemoManager:
    return PropDemoManager(
        rules=rules,
        restriction_checker=restriction_checker,
        state_lookup=state_cache,
    )


def _req(
    *,
    action: ActionType = ActionType.OPEN_TRADE,
    account_id: str = "demo1",
    instrument: str = "AUDUSD",
    when: datetime = SAFE_TIME,
    direction: str = "long",
    lots: float = 0.1,
) -> TradeActionRequest:
    return TradeActionRequest(
        action=action,
        account_id=account_id,
        instrument=instrument,
        when=when,
        direction=direction,
        lots=lots,
    )


# ---------- Happy path ----------


class TestAllowed:
    def test_open_trade_clean_state(self, manager, state_cache) -> None:
        state_cache.set(_snap(ts=SAFE_TIME))
        decision = manager.is_action_allowed(_req())
        assert decision.allowed is True
        assert decision.reason == "ok"

    def test_close_trade_always_allowed(self, manager) -> None:
        decision = manager.is_action_allowed(_req(action=ActionType.CLOSE_TRADE))
        assert decision.allowed is True

    def test_modify_position_allowed(self, manager) -> None:
        decision = manager.is_action_allowed(_req(action=ActionType.MODIFY_POSITION))
        assert decision.allowed is True


# ---------- Crisis lock ----------


class TestCrisisLock:
    def test_crisis_blocks_open(self, rules, restriction_checker, state_cache) -> None:
        manager = PropDemoManager(
            rules=rules,
            restriction_checker=restriction_checker,
            state_lookup=state_cache,
            crisis_check=lambda: True,
        )
        state_cache.set(_snap(ts=SAFE_TIME))
        decision = manager.is_action_allowed(_req())
        assert decision.allowed is False
        assert decision.reason == "crisis_locked"

    def test_crisis_blocks_close_too(self, rules, restriction_checker, state_cache) -> None:
        manager = PropDemoManager(
            rules=rules,
            restriction_checker=restriction_checker,
            state_lookup=state_cache,
            crisis_check=lambda: True,
        )
        decision = manager.is_action_allowed(_req(action=ActionType.CLOSE_TRADE))
        assert decision.allowed is False
        assert decision.reason == "crisis_locked"


# ---------- News restriction ----------


class TestNewsRestriction:
    def test_blocks_during_restricted_window(
        self, manager, state_cache, restriction_checker
    ) -> None:
        state_cache.set(_snap(ts=SAFE_TIME))
        restriction_checker.always_restrict.add("AUDUSD")
        decision = manager.is_action_allowed(_req(instrument="AUDUSD"))
        assert decision.allowed is False
        assert decision.reason == "news_restricted"

    def test_other_instrument_not_blocked(self, manager, state_cache, restriction_checker) -> None:
        state_cache.set(_snap(ts=SAFE_TIME))
        restriction_checker.always_restrict.add("USDJPY")
        decision = manager.is_action_allowed(_req(instrument="AUDUSD"))
        assert decision.allowed is True


# ---------- Weekend close ----------


class TestWeekendClose:
    def test_saturday_blocks(self, manager, state_cache) -> None:
        state_cache.set(_snap(ts=WEEKEND_TIME))
        decision = manager.is_action_allowed(_req(when=WEEKEND_TIME))
        assert decision.allowed is False
        assert decision.reason == "weekend_closed"

    def test_sunday_blocks(self, manager, state_cache) -> None:
        sun = datetime(2026, 5, 10, 9, tzinfo=UTC)  # Sunday
        state_cache.set(_snap(ts=sun))
        decision = manager.is_action_allowed(_req(when=sun))
        assert decision.allowed is False
        assert decision.reason == "weekend_closed"

    def test_friday_allowed(self, manager, state_cache) -> None:
        fri = datetime(2026, 5, 8, 9, tzinfo=UTC)  # Friday
        state_cache.set(_snap(ts=fri))
        decision = manager.is_action_allowed(_req(when=fri))
        assert decision.allowed is True


# ---------- DD breach ----------


class TestDDBreach:
    def test_daily_dd_below_safety_margin_allowed(self, manager, state_cache) -> None:
        state_cache.set(_snap(ts=SAFE_TIME, dd_today_pct=4.4))
        decision = manager.is_action_allowed(_req())
        assert decision.allowed is True

    def test_daily_dd_at_safety_margin_blocks(self, manager, state_cache) -> None:
        # Default rules: safety_margin_daily_dd_pct = 4.5
        state_cache.set(_snap(ts=SAFE_TIME, dd_today_pct=4.5))
        decision = manager.is_action_allowed(_req())
        assert decision.allowed is False
        assert decision.reason == "dd_daily_breach"

    def test_daily_dd_well_past_threshold_blocks(self, manager, state_cache) -> None:
        state_cache.set(_snap(ts=SAFE_TIME, dd_today_pct=4.8))
        decision = manager.is_action_allowed(_req())
        assert decision.allowed is False
        assert decision.reason == "dd_daily_breach"

    def test_total_dd_breach(self, manager, state_cache) -> None:
        # safety_margin_total_dd_pct = 9.5 in FTMO profile
        state_cache.set(_snap(ts=SAFE_TIME, dd_total_pct=9.5))
        decision = manager.is_action_allowed(_req())
        assert decision.allowed is False
        assert decision.reason == "dd_total_breach"

    def test_initial_balance_anchor_allows_profit_cushioned(self, manager, state_cache) -> None:
        # FTMO profile anchors total-DD to initial_balance. Account grew to a 110k
        # peak then sits at 92k: trailing DD = 16.4% (would breach), but it's only 8%
        # below the 100k start floor → ALLOWED (the #10 fix: not locked out early).
        state_cache.set(
            _snap(
                ts=SAFE_TIME,
                balance=100_000.0,
                equity=92_000.0,
                initial_balance=100_000.0,
                peak_equity_all_time=110_000.0,
                dd_total_pct=16.4,
            )
        )
        decision = manager.is_action_allowed(_req())
        assert decision.allowed is True

    def test_initial_balance_anchor_blocks_below_floor(self, manager, state_cache) -> None:
        # 90k equity vs 100k start = 10% ≥ 9.5 safety floor → BLOCKED.
        state_cache.set(
            _snap(
                ts=SAFE_TIME,
                balance=100_000.0,
                equity=90_000.0,
                initial_balance=100_000.0,
                peak_equity_all_time=110_000.0,
                dd_total_pct=18.2,
            )
        )
        decision = manager.is_action_allowed(_req())
        assert decision.allowed is False
        assert decision.reason == "dd_total_breach"

    def test_peak_anchor_uses_trailing_drawdown(
        self, rules, restriction_checker, state_cache
    ) -> None:
        # Same profit-cushioned snapshot, but a peak-anchor profile → trailing 16.4%
        # breaches even though it's above the initial-balance floor.
        peak_rules = rules.model_copy(update={"total_dd_anchor": "peak_equity"})
        manager = PropDemoManager(
            rules=peak_rules,
            restriction_checker=restriction_checker,
            state_lookup=state_cache,
        )
        state_cache.set(
            _snap(
                ts=SAFE_TIME,
                balance=100_000.0,
                equity=92_000.0,
                initial_balance=100_000.0,
                peak_equity_all_time=110_000.0,
                dd_total_pct=16.4,
            )
        )
        decision = manager.is_action_allowed(_req())
        assert decision.allowed is False
        assert decision.reason == "dd_total_breach"


class TestConfigFirstAnchor:
    """10.E-2: the initial_balance anchor is config-FIRST (manifest/platform.db),
    with the observed first-poll balance as fallback — so the total-DD floor cannot
    drift low on a restart after a loss."""

    def _mgr(self, rules, restriction_checker, state_cache, lookup):
        return PropDemoManager(
            rules=rules,
            restriction_checker=restriction_checker,
            state_lookup=state_cache,
            initial_balance_lookup=lookup,
        )

    def test_config_anchor_overrides_drifted_observed(
        self, rules, restriction_checker, state_cache
    ) -> None:
        # Funded 100k. After a restart following a loss the publish-only source re-seeded
        # the OBSERVED initial_balance to 94k (the drift). Equity now 90k.
        #   observed anchor (94k): (94-90)/94 = 4.3% → would be ALLOWED (floor sank!)
        #   config anchor  (100k): (100-90)/100 = 10% → BLOCKED (correct, gatekeeper-safe)
        mgr = self._mgr(
            rules,
            restriction_checker,
            state_cache,
            lambda aid: 100_000.0 if aid == "demo1" else None,
        )
        state_cache.set(
            _snap(
                ts=SAFE_TIME,
                balance=94_000.0,
                equity=90_000.0,
                initial_balance=94_000.0,
                peak_equity_all_time=94_000.0,
            )
        )
        decision = mgr.is_action_allowed(_req())
        assert decision.allowed is False
        assert decision.reason == "dd_total_breach"

    def test_falls_back_to_observed_when_unconfigured(
        self, rules, restriction_checker, state_cache
    ) -> None:
        # No config value for this account → fall back to the observed initial_balance
        # (100k). 92k vs 100k = 8% < 9.5 floor → ALLOWED (same as the observed-anchor case).
        mgr = self._mgr(rules, restriction_checker, state_cache, lambda aid: None)
        state_cache.set(
            _snap(
                ts=SAFE_TIME,
                balance=100_000.0,
                equity=92_000.0,
                initial_balance=100_000.0,
                peak_equity_all_time=110_000.0,
                dd_total_pct=16.4,
            )
        )
        decision = mgr.is_action_allowed(_req())
        assert decision.allowed is True


# ---------- Snapshot staleness / missing ----------


class TestSnapshotIntegrity:
    def test_missing_snapshot_blocks(self, manager) -> None:
        decision = manager.is_action_allowed(_req())
        assert decision.allowed is False
        assert decision.reason == "account_state_missing"

    def test_stale_snapshot_blocks(self, manager, state_cache) -> None:
        # Default stale threshold = 20s; snapshot is 30s old
        old = SAFE_TIME - timedelta(seconds=30)
        state_cache.set(_snap(ts=old))
        decision = manager.is_action_allowed(_req(when=SAFE_TIME))
        assert decision.allowed is False
        assert decision.reason == "account_state_stale"

    def test_fresh_snapshot_passes(self, manager, state_cache) -> None:
        # 5s old → well within tolerance
        recent = SAFE_TIME - timedelta(seconds=5)
        state_cache.set(_snap(ts=recent))
        decision = manager.is_action_allowed(_req(when=SAFE_TIME))
        assert decision.allowed is True


# ---------- Multi-account isolation ----------


class TestMultiAccountIsolation:
    def test_dd_breach_on_one_account_doesnt_block_other(self, manager, state_cache) -> None:
        # demo1 breached
        state_cache.set(_snap(account_id="demo1", ts=SAFE_TIME, dd_today_pct=4.6))
        # demo2 clean
        state_cache.set(_snap(account_id="demo2", ts=SAFE_TIME, dd_today_pct=0.0))

        d1 = manager.is_action_allowed(_req(account_id="demo1"))
        d2 = manager.is_action_allowed(_req(account_id="demo2"))
        assert d1.allowed is False
        assert d1.reason == "dd_daily_breach"
        assert d2.allowed is True


# ---------- Min balance ----------


class TestMinBalance:
    def test_below_min_balance_blocks(self, manager, state_cache) -> None:
        state_cache.set(_snap(ts=SAFE_TIME, balance=50.0, equity=50.0))
        decision = manager.is_action_allowed(_req())
        assert decision.allowed is False
        assert decision.reason == "balance_below_min"


# ---------- Check order (first failure wins) ----------


class TestOrderOfChecks:
    def test_crisis_beats_dd(self, rules, restriction_checker, state_cache) -> None:
        manager = PropDemoManager(
            rules=rules,
            restriction_checker=restriction_checker,
            state_lookup=state_cache,
            crisis_check=lambda: True,
        )
        state_cache.set(_snap(ts=SAFE_TIME, dd_today_pct=99.0))
        decision = manager.is_action_allowed(_req())
        # Crisis short-circuits before DD check is even reached
        assert decision.reason == "crisis_locked"

    def test_news_beats_weekend(self, manager, state_cache, restriction_checker) -> None:
        # Saturday + restricted news on AUDUSD
        state_cache.set(_snap(ts=WEEKEND_TIME))
        restriction_checker.always_restrict.add("AUDUSD")
        decision = manager.is_action_allowed(_req(when=WEEKEND_TIME))
        # News check is BEFORE weekend per documented order
        assert decision.reason == "news_restricted"


# ---------- Real RestrictionChecker contract (audit C1) ----------


class _ResultChecker:
    """Returns the REAL RestrictionResult dataclass shape (not a bool)."""

    def __init__(self, *, restricted: bool) -> None:
        self._restricted = restricted

    def is_restricted_at(self, instrument, when):  # noqa: ANN001
        from datetime import UTC

        from modules.news_importer.restriction_check import RestrictionResult

        return RestrictionResult(
            is_restricted=self._restricted,
            matching_events=[],
            instrument_canonical=instrument,
            when=when if when.tzinfo else when.replace(tzinfo=UTC),
        )


class TestRestrictionResultContract:
    """A RestrictionResult instance is always truthy — the gate must read the flag.

    Regression: the manager truth-tested the dataclass, so every entry was rejected
    with `news_restricted` as soon as the real checker was wired.
    """

    def test_clear_result_allows_the_entry(self, rules, state_cache) -> None:
        state_cache.set(_snap(ts=SAFE_TIME))
        manager = PropDemoManager(
            rules=rules,
            restriction_checker=_ResultChecker(restricted=False),
            state_lookup=state_cache,
        )
        assert manager.is_action_allowed(_req()).allowed is True

    def test_restricted_result_blocks_the_entry(self, rules, state_cache) -> None:
        state_cache.set(_snap(ts=SAFE_TIME))
        manager = PropDemoManager(
            rules=rules,
            restriction_checker=_ResultChecker(restricted=True),
            state_lookup=state_cache,
        )
        decision = manager.is_action_allowed(_req())
        assert decision.allowed is False
        assert decision.reason == "news_restricted"
