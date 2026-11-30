"""AuditCycle tests — 6 MVP cross-checks against seeded DBs."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from db.base import (
    AnalyticsBase,
    LogsBase,
    PlatformBase,
    create_engine_for_db,
)
from db.models import (
    Account,
    AccountStateSnapshot,
    ApprovedStrategy,
    AuditLogEntry,
    Instance,
    InstanceOverride,
    Strategy,
)
from modules.analytics import FindingsStore
from modules.claude_cli_admin import AuditCycle, CrossCheckName

# ---------- Fixtures ----------


@pytest.fixture
def engines(tmp_path: Path):
    platform_engine = create_engine_for_db(tmp_path / "platform.db")
    logs_engine = create_engine_for_db(tmp_path / "logs.db")
    analytics_engine = create_engine_for_db(tmp_path / "analytics.db")
    PlatformBase.metadata.create_all(platform_engine)
    LogsBase.metadata.create_all(logs_engine)
    AnalyticsBase.metadata.create_all(analytics_engine)
    yield platform_engine, logs_engine, analytics_engine
    platform_engine.dispose()
    logs_engine.dispose()
    analytics_engine.dispose()


NOW = datetime(2026, 5, 11, 12, 0, tzinfo=UTC)


@pytest.fixture
def cycle(engines, tmp_path: Path):
    platform_engine, logs_engine, analytics_engine = engines
    store = FindingsStore(analytics_engine)
    return AuditCycle(
        platform_engine=platform_engine,
        logs_engine=logs_engine,
        analytics_engine=analytics_engine,
        findings_store=store,
        crisis_lock_path=tmp_path / "crisis.lock",
        stale_snapshot_hours=2.0,
        now_fn=lambda: NOW,
    )


# ---------- 1. hash_chain_integrity ----------


class TestHashChainIntegrity:
    def test_no_entries_no_finding(self, cycle) -> None:
        results = cycle._check_hash_chain_integrity()
        assert results == []

    def test_valid_genesis_only_no_finding(self, engines, cycle) -> None:
        """One genesis entry with prev_hash = 0×64 is a valid chain."""
        _, logs_engine, _ = engines
        with Session(logs_engine) as s:
            s.add(
                AuditLogEntry(
                    audit_id=1,
                    ts_utc=NOW,
                    action_category="system",
                    action_type="STRAT_STARTED",
                    severity="info",
                    actor="orch",
                    target="x",
                    context_json={},
                    prev_hash="0" * 64,
                )
            )
            s.commit()
        # Genesis entry passes (prev_hash matches GENESIS_PREV_HASH); chain
        # of length 1 is trivially valid.
        results = cycle._check_hash_chain_integrity()
        assert results == []

    def test_valid_two_entry_chain_no_finding(self, engines, cycle) -> None:
        """Compute the second entry's prev_hash AFTER reading entry 1 back
        from DB, so the canonical hash matches what verify_chain will compute.
        """
        from audit.hash_chain import compute_chain_hash

        _, logs_engine, _ = engines
        with Session(logs_engine) as s:
            s.add(
                AuditLogEntry(
                    audit_id=1,
                    ts_utc=NOW,
                    action_category="system",
                    action_type="STRAT_STARTED",
                    severity="info",
                    actor="orch",
                    target="x",
                    context_json={},
                    prev_hash="0" * 64,
                )
            )
            s.commit()
            # Round-trip to ensure datetime is exactly the same shape verify_chain sees
            row1 = s.get(AuditLogEntry, 1)
            entry1_payload = {
                "audit_id": row1.audit_id,
                "ts_utc": row1.ts_utc,
                "action_category": row1.action_category,
                "action_type": row1.action_type,
                "severity": row1.severity,
                "actor": row1.actor,
                "target": row1.target,
                "correlation_id": row1.correlation_id,
                "account_type": row1.account_type,
                "context_json": dict(row1.context_json or {}),
            }
            hash_after_1 = compute_chain_hash(entry1_payload)
            s.add(
                AuditLogEntry(
                    audit_id=2,
                    ts_utc=NOW,
                    action_category="system",
                    action_type="STRAT_STOPPED",
                    severity="info",
                    actor="orch",
                    target="x",
                    context_json={},
                    prev_hash=hash_after_1,
                )
            )
            s.commit()
        results = cycle._check_hash_chain_integrity()
        assert results == []

    def test_broken_chain_emits_critical(self, engines, cycle) -> None:
        _, logs_engine, _ = engines
        with Session(logs_engine) as s:
            s.add(
                AuditLogEntry(
                    audit_id=1,
                    ts_utc=NOW,
                    action_category="system",
                    action_type="A",
                    severity="info",
                    actor="orch",
                    target="x",
                    context_json={},
                    prev_hash="0" * 64,
                )
            )
            s.add(
                AuditLogEntry(
                    audit_id=2,
                    ts_utc=NOW,
                    action_category="system",
                    action_type="B",
                    severity="info",
                    actor="orch",
                    target="x",
                    context_json={},
                    prev_hash="DEADBEEF" * 8,  # ← chain break
                )
            )
            s.commit()
        results = cycle._check_hash_chain_integrity()
        assert len(results) == 1
        assert results[0].check == CrossCheckName.HASH_CHAIN_INTEGRITY
        assert results[0].severity.value == "critical"


# ---------- 2. magic_number_conflict ----------


class TestMagicNumberConflict:
    def test_unique_magics_no_finding(self, engines, cycle) -> None:
        platform_engine, _, _ = engines
        with Session(platform_engine) as s:
            for i, name in enumerate(["a", "b", "c"]):
                s.add(
                    Strategy(
                        strategy_id=name,
                        name=name,
                        magic_base=1000 + i,
                        template_path="/x",
                        template_version="0.1.0",
                        status="ready",
                    )
                )
            s.commit()
        assert cycle._check_magic_number_conflict() == []


# ---------- 3. override_drift ----------


class TestOverrideDrift:
    def test_bucket_b_keys_no_finding(self, engines, cycle) -> None:
        platform_engine, _, _ = engines
        with Session(platform_engine) as s:
            s.add(
                InstanceOverride(
                    instance_id="x",
                    param_key="risk_per_trade_pct",
                    param_value={"v": 0.5},
                )
            )
            s.commit()
        assert cycle._check_override_drift() == []

    def test_bucket_a_key_emits_warn(self, engines, cycle) -> None:
        platform_engine, _, _ = engines
        with Session(platform_engine) as s:
            s.add(
                InstanceOverride(
                    instance_id="dummy.9999.demo1.run1",
                    param_key="signal_every_n_candles",  # bucket-A!
                    param_value={"v": 1},
                )
            )
            s.commit()
        results = cycle._check_override_drift()
        assert len(results) == 1
        assert results[0].severity.value == "warn"
        assert results[0].check == CrossCheckName.OVERRIDE_DRIFT


# ---------- 4. stale_account_state ----------


class TestStaleAccountState:
    def test_fresh_snapshot_no_finding(self, engines, cycle) -> None:
        _, _, analytics_engine = engines
        with Session(analytics_engine) as s:
            s.add(
                AccountStateSnapshot(
                    account_id="demo1",
                    ts_utc=NOW - timedelta(minutes=30),
                    balance=10000,
                    equity=10000,
                    day_start_balance=10000,
                    day_start_equity=10000,
                    peak_equity_today=10000,
                    peak_equity_all_time=10000,
                )
            )
            s.commit()
        assert cycle._check_stale_account_state() == []

    def test_stale_snapshot_emits_warn(self, engines, cycle) -> None:
        _, _, analytics_engine = engines
        with Session(analytics_engine) as s:
            s.add(
                AccountStateSnapshot(
                    account_id="demo1",
                    ts_utc=NOW - timedelta(hours=5),  # > 2h limit
                    balance=10000,
                    equity=10000,
                    day_start_balance=10000,
                    day_start_equity=10000,
                    peak_equity_today=10000,
                    peak_equity_all_time=10000,
                )
            )
            s.commit()
        results = cycle._check_stale_account_state()
        assert len(results) == 1
        assert results[0].subject_id == "demo1"
        assert results[0].check == CrossCheckName.STALE_ACCOUNT_STATE


# ---------- 5. assignment_inconsistency ----------


class TestAssignmentInconsistency:
    def test_valid_assignment_no_finding(self, engines, cycle) -> None:
        platform_engine, _, analytics_engine = engines
        with Session(platform_engine) as s:
            s.add(
                Strategy(
                    strategy_id="t",
                    name="t",
                    magic_base=1000,
                    template_path="/x",
                    template_version="0.1.0",
                )
            )
            s.add(Account(account_id="demo1", broker="x", account_type="demo"))
            s.flush()
            s.add(
                Instance(
                    instance_id="t.1000.demo1.run1",
                    strategy_id="t",
                    account_id="demo1",
                    run_tag="run1",
                    magic=1000_001,
                    instance_path="/x",
                )
            )
            s.commit()
        with Session(analytics_engine) as s:
            s.add(
                ApprovedStrategy(
                    strategy_id="t",
                    version_hash="v1",
                    approval_date=NOW,
                    approver="operator",
                    gates_passed_json={},
                    current_assignment_json={
                        "account_id": "demo1",
                        "instance_id": "t.1000.demo1.run1",
                        "mode": "paper",
                    },
                )
            )
            s.commit()
        assert cycle._check_assignment_inconsistency() == []

    def test_orphan_assignment_emits_critical(self, engines, cycle) -> None:
        _, _, analytics_engine = engines
        with Session(analytics_engine) as s:
            s.add(
                ApprovedStrategy(
                    strategy_id="t",
                    version_hash="v1",
                    approval_date=NOW,
                    approver="operator",
                    gates_passed_json={},
                    current_assignment_json={
                        "account_id": "demo1",
                        "instance_id": "ghost.1234.demo1.run1",  # ← doesn't exist
                        "mode": "paper",
                    },
                )
            )
            s.commit()
        results = cycle._check_assignment_inconsistency()
        assert len(results) == 1
        assert results[0].severity.value == "critical"


# ---------- 6. crisis_flag_stale ----------


class TestCrisisFlagStale:
    def test_no_lock_no_finding(self, cycle) -> None:
        # crisis_lock_path doesn't exist by default in fixture
        assert cycle._check_crisis_flag_stale() == []

    def test_lock_with_recent_crisis_no_finding(self, engines, cycle, tmp_path: Path) -> None:
        _, logs_engine, _ = engines
        lock_path = tmp_path / "crisis.lock"
        lock_path.write_text("locked")
        cycle.crisis_lock_path = lock_path
        with Session(logs_engine) as s:
            s.add(
                AuditLogEntry(
                    audit_id=1,
                    ts_utc=NOW - timedelta(hours=2),
                    action_category="system",
                    action_type="CRISIS_ACTIVATED",
                    severity="critical",
                    actor="user",
                    target="all",
                    context_json={},
                    prev_hash="0" * 64,
                )
            )
            s.commit()
        assert cycle._check_crisis_flag_stale() == []

    def test_lock_without_recent_crisis_emits_critical(self, cycle, tmp_path: Path) -> None:
        lock_path = tmp_path / "crisis.lock"
        lock_path.write_text("locked")
        cycle.crisis_lock_path = lock_path
        results = cycle._check_crisis_flag_stale()
        assert len(results) == 1
        assert results[0].severity.value == "critical"
        assert results[0].check == CrossCheckName.CRISIS_FLAG_STALE


# ---------- run_once integration ----------


class TestRunOnce:
    def test_run_once_persists_findings(self, engines, cycle) -> None:
        platform_engine, _, analytics_engine = engines
        # Seed one bucket-A override violation (rule 3 fires)
        with Session(platform_engine) as s:
            s.add(
                InstanceOverride(
                    instance_id="x",
                    param_key="signal_every_n_candles",
                    param_value={"v": 1},
                )
            )
            s.commit()

        results = cycle.run_once()
        assert len(results) == 1

        # Persisted via FindingsStore (analytics.db.audit_findings)
        store = FindingsStore(analytics_engine)
        open_findings = store.list_open(source_module="claude-cli-admin")
        assert len(open_findings) == 1
        assert open_findings[0].category == CrossCheckName.OVERRIDE_DRIFT.value

    def test_clean_state_no_findings(self, cycle) -> None:
        """Fresh DBs with no data → all 6 checks pass, no findings."""
        results = cycle.run_once()
        assert results == []
