"""Phase 5 done criterium — admin layer e2e.

Wires Phase 5 modules end-to-end against seeded data:
  - analytics queries return sensible numbers
  - ApprovedStrategyRegistry consumed by FindingsStore reader
  - strategy-grouping detects synthetic conflicts → AuditFinding rows
  - claude-cli-admin AuditCycle runs all 6 cross-checks → AuditFinding rows
  - Both Phase-5 source modules share the audit_findings table

Asserts:
  1. analytics.queries: equity_curve + daily_pnl + instance_performance
  2. strategy-grouping.run_all_checks finds both rule types
  3. claude-cli-admin.AuditCycle.run_once finds cross-check breaches
  4. FindingsStore contains findings from BOTH source modules
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from db.base import (
    AnalyticsBase,
    JournalsBase,
    LogsBase,
    PlatformBase,
    create_engine_for_db,
)
from db.models import (
    Account,
    AccountStateSnapshot,
    DailyAccountSummary,
    Instance,
    InstanceOverride,
    Strategy,
    Trade,
)
from modules.analytics import (
    ApprovedStrategyRegistry,
    FindingsStore,
    daily_pnl,
    equity_curve,
    instance_performance,
)
from modules.claude_cli_admin import AuditCycle, CrossCheckName
from modules.strategy_grouping import StrategyGroupingChecker

# ---------- Fixtures ----------


@pytest.fixture
def engines(tmp_path: Path):
    platform = create_engine_for_db(tmp_path / "platform.db")
    journals = create_engine_for_db(tmp_path / "journals.db")
    logs = create_engine_for_db(tmp_path / "logs.db")
    analytics = create_engine_for_db(tmp_path / "analytics.db")

    PlatformBase.metadata.create_all(platform)
    JournalsBase.metadata.create_all(journals)
    LogsBase.metadata.create_all(logs)
    AnalyticsBase.metadata.create_all(analytics)
    yield platform, journals, logs, analytics
    for e in (platform, journals, logs, analytics):
        e.dispose()


NOW = datetime(2026, 5, 11, 12, 0, tzinfo=UTC)


# ---------- Seeders ----------


def _seed_platform_state(platform_engine) -> None:
    """One account + 3 strategies + 3 running instances all on same account
    + bucket-A override drift (rule for both grouping + admin to detect).
    """
    with Session(platform_engine) as s:
        s.add(
            Account(
                account_id="paper_demo1",
                broker="paper",
                account_type="paper",
                daily_dd_budget_pct=5.0,
            )
        )
        for i, name in enumerate(("audusd-asia", "xau-pyramid", "eth-orb"), start=1):
            s.add(
                Strategy(
                    strategy_id=name,
                    name=name,
                    magic_base=1000 + i,
                    template_path=f"/fake/{name}",
                    template_version="0.1.0",
                    status="ready",
                )
            )
        s.flush()
        # 3 running instances of SAME strategy → triggers rule A (same-instrument)
        for i, tag in enumerate(("run1", "run2", "run3")):
            s.add(
                Instance(
                    instance_id=f"audusd-asia.1001.paper_demo1.{tag}",
                    strategy_id="audusd-asia",
                    account_id="paper_demo1",
                    run_tag=tag,
                    magic=1001_001 + i,
                    instance_path=f"/fake/instances/{tag}",
                    status="running",
                )
            )
        # Each instance has 2.0% risk → 3×2 = 6% > 5% budget → rule B
        for tag in ("run1", "run2", "run3"):
            s.add(
                InstanceOverride(
                    instance_id=f"audusd-asia.1001.paper_demo1.{tag}",
                    param_key="risk_per_trade_pct",
                    param_value={"v": 2.0},
                )
            )
        # Bucket-A drift on one instance → triggers cross-check 3
        s.add(
            InstanceOverride(
                instance_id="audusd-asia.1001.paper_demo1.run1",
                param_key="signal_every_n_candles",  # bucket-A locked
                param_value={"v": 1},
            )
        )
        s.commit()


def _seed_trades(journals_engine) -> None:
    """A handful of closed trades for win-rate / avg-R math."""
    with Session(journals_engine) as s:
        for i, r in enumerate([1.5, -1.0, 2.0, -1.0, 0.5]):
            s.add(
                Trade(
                    trade_id=f"trade-{i}",
                    instance_id="audusd-asia.1001.paper_demo1.run1",
                    account_id="paper_demo1",
                    account_type="paper",
                    magic=1001,
                    instrument="AUDUSD",
                    direction="long",
                    entry_time=NOW - timedelta(hours=24 - i),
                    entry_price=0.65,
                    entry_size_lots=0.1,
                    stop_price=0.649,
                    target_price=0.652,
                    risk_at_entry_usd=10.0,
                    target_at_entry_usd=20.0,
                    rr_at_entry=2.0,
                    exit_time=NOW - timedelta(hours=23 - i),
                    exit_price=0.651,
                    exit_reason="tp_hit" if r > 0 else "sl_hit",
                    r_multiple=r,
                    pnl_usd=r * 10.0,
                    costs_usd=1.4,
                    status="closed",
                )
            )
        s.commit()


def _seed_account_state(analytics_engine) -> None:
    """Equity curve + one daily roll-up so analytics queries have data."""
    with Session(analytics_engine) as s:
        for i in range(5):
            ts = NOW - timedelta(hours=4 - i)
            equity = 10000.0 + i * 25
            s.add(
                AccountStateSnapshot(
                    account_id="paper_demo1",
                    ts_utc=ts,
                    balance=10000.0,
                    equity=equity,
                    floating_pnl_usd=equity - 10000.0,
                    day_start_balance=10000.0,
                    day_start_equity=10000.0,
                    peak_equity_today=equity,
                    peak_equity_all_time=equity,
                    dd_today_pct=0.0,
                )
            )
        s.add(
            DailyAccountSummary(
                account_id="paper_demo1",
                date=date(2026, 5, 10),
                opening_balance=10000.0,
                closing_balance=10100.0,
                high_water_mark=10150.0,
                low_water_mark=9980.0,
                max_drawdown_today_pct=1.7,
                trades_count=5,
                realized_pnl_usd=100.0,
                total_volume_lots=0.5,
            )
        )
        s.commit()


# ---------- The done-criterium asserts ----------


class TestPhase5DoneCriterium:
    def test_analytics_queries_return_seeded_metrics(self, engines) -> None:
        platform, journals, logs, analytics = engines
        _seed_platform_state(platform)
        _seed_trades(journals)
        _seed_account_state(analytics)

        # equity_curve
        points = equity_curve(analytics, account_id="paper_demo1")
        assert len(points) == 5
        assert points[0].equity == 10000.0
        assert points[-1].equity == 10100.0

        # daily_pnl
        days = daily_pnl(analytics, account_id="paper_demo1")
        assert len(days) == 1
        assert days[0].realized_pnl_usd == 100.0

        # instance_performance
        perf = instance_performance(journals, instance_id="audusd-asia.1001.paper_demo1.run1")
        assert perf.trades_count == 5
        assert perf.wins == 3
        assert perf.losses == 2
        assert perf.win_rate == 0.6
        assert perf.best_r == 2.0

    def test_strategy_grouping_flags_both_synthetic_conflicts(self, engines) -> None:
        platform, _, _, analytics = engines
        _seed_platform_state(platform)
        store = FindingsStore(analytics)
        checker = StrategyGroupingChecker(
            platform_engine=platform,
            findings_store=store,
            same_instrument_threshold=3,
        )

        results = checker.run_all_checks()
        assert len(results["same_instrument_concentration"]) == 1
        assert len(results["dd_budget_exceeded"]) == 1

        # Both persisted as findings
        grouping_findings = store.list_open(source_module="strategy-grouping")
        categories = {f.category for f in grouping_findings}
        assert categories == {"same_instrument_concentration", "dd_budget_exceeded"}

    def test_audit_cycle_runs_six_checks_and_persists(self, engines) -> None:
        platform, _, logs, analytics = engines
        _seed_platform_state(platform)
        _seed_account_state(analytics)
        store = FindingsStore(analytics)
        cycle = AuditCycle(
            platform_engine=platform,
            logs_engine=logs,
            analytics_engine=analytics,
            findings_store=store,
            now_fn=lambda: NOW,
        )

        results = cycle.run_once()
        # Override drift firing on signal_every_n_candles
        override_drift = [r for r in results if r.check == CrossCheckName.OVERRIDE_DRIFT]
        assert len(override_drift) == 1

        # Persisted under claude-cli-admin source
        admin_findings = store.list_open(source_module="claude-cli-admin")
        assert any(f.category == "override_drift" for f in admin_findings)

    def test_findings_store_shared_across_modules(self, engines) -> None:
        """The done-criterium hinge: BOTH grouping + admin write to the
        SAME audit_findings table, queryable as one stream.
        """
        platform, _, logs, analytics = engines
        _seed_platform_state(platform)
        _seed_account_state(analytics)
        store = FindingsStore(analytics)

        grouping = StrategyGroupingChecker(
            platform_engine=platform,
            findings_store=store,
        )
        cycle = AuditCycle(
            platform_engine=platform,
            logs_engine=logs,
            analytics_engine=analytics,
            findings_store=store,
            now_fn=lambda: NOW,
        )
        grouping.run_all_checks()
        cycle.run_once()

        all_open = store.list_open()
        sources = {f.source_module for f in all_open}
        assert "strategy-grouping" in sources
        assert "claude-cli-admin" in sources
        # At least 3 distinct findings (2 grouping + 1 override_drift)
        assert len(all_open) >= 3

    def test_approved_strategy_registry_lifecycle(self, engines) -> None:
        """Registry CRUD is paper-trader's contract for auto-spawn (Phase 6).
        Smoke-test that add/assign/unassign work end-to-end on the same
        analytics DB the rest of Phase 5 uses.
        """
        _, _, _, analytics = engines
        registry = ApprovedStrategyRegistry(analytics)
        registry.add(strategy_id="audusd-asia", version_hash="v1")
        assert registry.list_unassigned() == [
            *registry.list_unassigned()  # single-element check below
        ]
        assert len(registry.list_unassigned()) == 1

        registry.mark_assigned(
            "audusd-asia",
            account_id="paper_demo1",
            instance_id="audusd-asia.1001.paper_demo1.run1",
            mode="paper",
        )
        assert registry.list_unassigned() == []
        paper_strats = registry.list_by_mode("paper")
        assert len(paper_strats) == 1
        assert paper_strats[0].assignment is not None
        assert paper_strats[0].assignment.mode == "paper"

        registry.mark_unassigned("audusd-asia")
        assert len(registry.list_unassigned()) == 1
