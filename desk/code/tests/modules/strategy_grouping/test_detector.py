"""StrategyGroupingChecker tests — synthetic conflicts trigger findings."""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from db.base import AnalyticsBase, PlatformBase, create_engine_for_db
from db.models import Account, Instance, InstanceOverride, Strategy
from modules.analytics import FindingsStore
from modules.strategy_grouping import StrategyGroupingChecker


@pytest.fixture
def engines(tmp_path: Path):
    platform_engine = create_engine_for_db(tmp_path / "platform.db")
    analytics_engine = create_engine_for_db(tmp_path / "analytics.db")
    PlatformBase.metadata.create_all(platform_engine)
    AnalyticsBase.metadata.create_all(analytics_engine)
    yield platform_engine, analytics_engine
    platform_engine.dispose()
    analytics_engine.dispose()


@pytest.fixture
def checker(engines):
    platform_engine, analytics_engine = engines
    store = FindingsStore(analytics_engine)
    return StrategyGroupingChecker(
        platform_engine=platform_engine,
        findings_store=store,
        same_instrument_threshold=3,
    )


def _seed_strategy(session: Session, strategy_id: str, magic: int) -> None:
    session.add(
        Strategy(
            strategy_id=strategy_id,
            name=strategy_id,
            magic_base=magic,
            template_path=f"/fake/{strategy_id}",
            template_version="0.1.0",
            interface_version=1,
            status="ready",
            enabled=True,
        )
    )
    session.flush()  # ensure parent FK target visible before Instance inserts


def _seed_account(session: Session, account_id: str, budget_pct: float = 5.0) -> None:
    session.add(
        Account(
            account_id=account_id,
            broker="ic_markets",
            account_type="demo",
            daily_dd_budget_pct=budget_pct,
        )
    )
    session.flush()  # same — Instance.account_id FK target


_magic_counter = iter(range(1_000_001, 2_000_000))


def _seed_instance(
    session: Session,
    *,
    instance_id: str,
    strategy_id: str,
    account_id: str,
    run_tag: str,
    status: str = "running",
) -> None:
    session.add(
        Instance(
            instance_id=instance_id,
            strategy_id=strategy_id,
            account_id=account_id,
            run_tag=run_tag,
            magic=next(_magic_counter),  # deterministic + unique per seeded instance
            instance_path=f"/fake/instances/{instance_id}",
            status=status,
        )
    )


def _seed_override(session: Session, instance_id: str, key: str, value: float) -> None:
    session.add(
        InstanceOverride(
            instance_id=instance_id,
            param_key=key,
            param_value={"v": value},
        )
    )


# ---------- Rule A: same-instrument concentration ----------


class TestSameInstrumentConcentration:
    def test_below_threshold_no_finding(self, engines, checker) -> None:
        platform_engine, _ = engines
        with Session(platform_engine) as s:
            _seed_strategy(s, "audusd-asia", 1000)
            _seed_account(s, "demo1")
            _seed_instance(
                s,
                instance_id="audusd-asia.1000.demo1.run1",
                strategy_id="audusd-asia",
                account_id="demo1",
                run_tag="run1",
            )
            _seed_instance(
                s,
                instance_id="audusd-asia.1000.demo1.run2",
                strategy_id="audusd-asia",
                account_id="demo1",
                run_tag="run2",
            )
            s.flush()
            s.commit()

        findings = checker.check_same_instrument_concentration()
        assert findings == []

    def test_three_instances_same_strategy_same_account_triggers(self, engines, checker) -> None:
        platform_engine, analytics_engine = engines
        with Session(platform_engine) as s:
            _seed_strategy(s, "audusd-asia", 1000)
            _seed_account(s, "demo1")
            for tag in ("run1", "run2", "run3"):
                _seed_instance(
                    s,
                    instance_id=f"audusd-asia.1000.demo1.{tag}",
                    strategy_id="audusd-asia",
                    account_id="demo1",
                    run_tag=tag,
                )
            s.flush()
            s.commit()

        findings = checker.check_same_instrument_concentration()
        assert len(findings) == 1
        assert findings[0].account_id == "demo1"
        assert len(findings[0].instance_ids) == 3

        # AuditFinding persisted
        store = FindingsStore(analytics_engine)
        open_findings = store.list_open(source_module="strategy-grouping")
        assert len(open_findings) == 1
        assert open_findings[0].category == "same_instrument_concentration"

    def test_stopped_instances_excluded(self, engines, checker) -> None:
        platform_engine, _ = engines
        with Session(platform_engine) as s:
            _seed_strategy(s, "audusd-asia", 1000)
            _seed_account(s, "demo1")
            _seed_instance(
                s,
                instance_id="audusd-asia.1000.demo1.run1",
                strategy_id="audusd-asia",
                account_id="demo1",
                run_tag="run1",
                status="running",
            )
            _seed_instance(
                s,
                instance_id="audusd-asia.1000.demo1.run2",
                strategy_id="audusd-asia",
                account_id="demo1",
                run_tag="run2",
                status="stopped",
            )
            _seed_instance(
                s,
                instance_id="audusd-asia.1000.demo1.run3",
                strategy_id="audusd-asia",
                account_id="demo1",
                run_tag="run3",
                status="running",
            )
            s.flush()
            s.commit()
        # Only 2 running — below threshold
        assert checker.check_same_instrument_concentration() == []

    def test_different_accounts_not_aggregated(self, engines, checker) -> None:
        platform_engine, _ = engines
        with Session(platform_engine) as s:
            _seed_strategy(s, "audusd-asia", 1000)
            for acct in ("demo1", "demo2", "demo3"):
                _seed_account(s, acct)
                _seed_instance(
                    s,
                    instance_id=f"audusd-asia.1000.{acct}.run1",
                    strategy_id="audusd-asia",
                    account_id=acct,
                    run_tag="run1",
                )
            s.flush()
            s.commit()
        # 1 per account — no hotspot
        assert checker.check_same_instrument_concentration() == []


# ---------- Rule B: DD-budget exceed ----------


class TestDDBudgetExceeded:
    def test_within_budget_no_finding(self, engines, checker) -> None:
        platform_engine, _ = engines
        with Session(platform_engine) as s:
            _seed_strategy(s, "s1", 1001)
            _seed_strategy(s, "s2", 1002)
            _seed_account(s, "demo1", budget_pct=5.0)
            _seed_instance(
                s,
                instance_id="s1.1001.demo1.run1",
                strategy_id="s1",
                account_id="demo1",
                run_tag="run1",
            )
            _seed_instance(
                s,
                instance_id="s2.1002.demo1.run1",
                strategy_id="s2",
                account_id="demo1",
                run_tag="run1",
            )
            _seed_override(s, "s1.1001.demo1.run1", "risk_per_trade_pct", 1.0)
            _seed_override(s, "s2.1002.demo1.run1", "risk_per_trade_pct", 1.5)
            s.flush()
            s.commit()
        # Total 2.5% < 5% budget
        assert checker.check_dd_budget_exceeded() == []

    def test_exceed_budget_emits_critical_finding(self, engines, checker) -> None:
        platform_engine, analytics_engine = engines
        with Session(platform_engine) as s:
            _seed_strategy(s, "s1", 1001)
            _seed_strategy(s, "s2", 1002)
            _seed_strategy(s, "s3", 1003)
            _seed_account(s, "demo1", budget_pct=5.0)
            for i, sid in enumerate(("s1", "s2", "s3"), start=1):
                inst_id = f"{sid}.{1000 + i}.demo1.run1"
                _seed_instance(
                    s,
                    instance_id=inst_id,
                    strategy_id=sid,
                    account_id="demo1",
                    run_tag="run1",
                )
                _seed_override(s, inst_id, "risk_per_trade_pct", 2.0)
            s.flush()
            s.commit()

        # Total 6% > 5% budget
        findings = checker.check_dd_budget_exceeded()
        assert len(findings) == 1
        assert findings[0].sum_risk_per_trade_pct == pytest.approx(6.0)
        assert findings[0].account_budget_pct == 5.0

        # Persisted as CRITICAL
        store = FindingsStore(analytics_engine)
        open_findings = store.list_open(source_module="strategy-grouping")
        assert len(open_findings) == 1
        assert open_findings[0].severity.value == "critical"
        assert open_findings[0].category == "dd_budget_exceeded"

    def test_default_risk_used_when_no_override(self, engines, checker) -> None:
        platform_engine, _ = engines
        # Default risk = 0.5 per instance. 11 instances × 0.5 = 5.5% > 5% budget
        with Session(platform_engine) as s:
            for i in range(11):
                _seed_strategy(s, f"s{i}", 2000 + i)
            _seed_account(s, "demo1", budget_pct=5.0)
            for i in range(11):
                _seed_instance(
                    s,
                    instance_id=f"s{i}.{2000 + i}.demo1.run1",
                    strategy_id=f"s{i}",
                    account_id="demo1",
                    run_tag="run1",
                )
            s.flush()
            s.commit()
        findings = checker.check_dd_budget_exceeded()
        assert len(findings) == 1
        assert findings[0].sum_risk_per_trade_pct == pytest.approx(5.5)

    def test_per_account_isolation(self, engines, checker) -> None:
        platform_engine, _ = engines
        with Session(platform_engine) as s:
            _seed_strategy(s, "s1", 1001)
            _seed_strategy(s, "s2", 1002)
            _seed_account(s, "demo1", budget_pct=5.0)
            _seed_account(s, "demo2", budget_pct=5.0)
            # demo1 over budget
            for i, sid in enumerate(("s1", "s2"), start=1):
                inst_id = f"{sid}.{1000 + i}.demo1.run1"
                _seed_instance(
                    s,
                    instance_id=inst_id,
                    strategy_id=sid,
                    account_id="demo1",
                    run_tag="run1",
                )
                _seed_override(s, inst_id, "risk_per_trade_pct", 3.0)
            # demo2 fine
            _seed_instance(
                s,
                instance_id="s1.1001.demo2.run1",
                strategy_id="s1",
                account_id="demo2",
                run_tag="run1",
            )
            _seed_override(s, "s1.1001.demo2.run1", "risk_per_trade_pct", 1.0)
            s.flush()
            s.commit()
        findings = checker.check_dd_budget_exceeded()
        assert len(findings) == 1
        assert findings[0].account_id == "demo1"


# ---------- run_all_checks ----------


class TestRunAllChecks:
    def test_returns_both_categories(self, engines, checker) -> None:
        platform_engine, _ = engines
        with Session(platform_engine) as s:
            _seed_strategy(s, "audusd-asia", 1000)
            _seed_account(s, "demo1", budget_pct=5.0)
            for tag in ("run1", "run2", "run3"):
                inst_id = f"audusd-asia.1000.demo1.{tag}"
                _seed_instance(
                    s,
                    instance_id=inst_id,
                    strategy_id="audusd-asia",
                    account_id="demo1",
                    run_tag=tag,
                )
                _seed_override(s, inst_id, "risk_per_trade_pct", 2.0)
            s.flush()
            s.commit()

        out = checker.run_all_checks()
        assert "same_instrument_concentration" in out
        assert "dd_budget_exceeded" in out
        # Both rules fire on this data
        assert len(out["same_instrument_concentration"]) == 1
        assert len(out["dd_budget_exceeded"]) == 1
