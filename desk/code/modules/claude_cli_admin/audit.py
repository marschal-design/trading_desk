"""AuditCycle — periodic platform-state cross-checks (Tier-L, propose-only).

Each check is a pure-ish function that takes the relevant DB engines and
returns a list[CrossCheckResult]. The cycle runs all checks, writes each
finding to FindingsStore, returns the aggregate.

Cron cadence is the caller's job (24h default per Phase 5 kickoff). For
unit tests we expose `run_once()`.

The 6 MVP cross-checks (subset of doctrine §13.5; remaining 4 deferred):
  1. hash_chain_integrity — audit_log prev_hash continuity
  2. magic_number_conflict — duplicate magic across active strategies
  3. override_drift — bucket-A keys present in instance_overrides
  4. stale_account_state — no account_state_snapshot in last N hours
  5. assignment_inconsistency — approved_strategy assignment refers to
     missing instance or wrong status
  6. crisis_flag_stale — crisis.lock present but no recent crisis event
"""

from __future__ import annotations

import logging
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Any

from sqlalchemy import desc, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from audit.hash_chain import verify_chain
from db.models import (
    AccountStateSnapshot,
    ApprovedStrategy,
    AuditLogEntry,
    Instance,
    InstanceOverride,
    Strategy,
    SystemState,
)
from modules.analytics import FindingSeverity, FindingsStore

_log = logging.getLogger(__name__)

SOURCE_MODULE = "claude-cli-admin"
DEFAULT_AUDIT_INTERVAL_S = 24 * 60 * 60  # 24h per Phase 5 kickoff
DEFAULT_STALE_SNAPSHOT_HOURS = 2.0


class CrossCheckName(StrEnum):
    HASH_CHAIN_INTEGRITY = "hash_chain_integrity"
    MAGIC_NUMBER_CONFLICT = "magic_number_conflict"
    OVERRIDE_DRIFT = "override_drift"
    STALE_ACCOUNT_STATE = "stale_account_state"
    ASSIGNMENT_INCONSISTENCY = "assignment_inconsistency"
    CRISIS_FLAG_STALE = "crisis_flag_stale"


@dataclass(frozen=True)
class CrossCheckResult:
    """One issue found by one cross-check. Empty list = check passed."""

    check: CrossCheckName
    severity: FindingSeverity
    subject_type: str
    subject_id: str
    message: str
    context: dict[str, Any] = field(default_factory=dict)


class AuditCycle:
    """Runs the 6 MVP cross-checks. Writes findings via FindingsStore.

    Caller wires the cron — e.g. apscheduler / asyncio.sleep loop / etc.
    Default interval is 24h (Phase 5 kickoff). Configurable via constructor.
    """

    def __init__(
        self,
        *,
        platform_engine: Engine,
        logs_engine: Engine,
        analytics_engine: Engine,
        findings_store: FindingsStore,
        crisis_lock_path: Path | None = None,
        stale_snapshot_hours: float = DEFAULT_STALE_SNAPSHOT_HOURS,
        interval_s: float = DEFAULT_AUDIT_INTERVAL_S,
        now_fn=None,
    ) -> None:
        self.platform_engine = platform_engine
        self.logs_engine = logs_engine
        self.analytics_engine = analytics_engine
        self.findings_store = findings_store
        self.crisis_lock_path = crisis_lock_path
        self.stale_snapshot_hours = stale_snapshot_hours
        self.interval_s = interval_s
        # Injectable for testing; defaults to real wall clock UTC.
        self._now_fn = now_fn or (lambda: datetime.now(tz=UTC))

    def run_once(self) -> list[CrossCheckResult]:
        """Run all 6 cross-checks. Returns the aggregate of all findings.

        Side effect: writes one AuditFinding row per result via FindingsStore.
        """
        results: list[CrossCheckResult] = []
        results.extend(self._check_hash_chain_integrity())
        results.extend(self._check_magic_number_conflict())
        results.extend(self._check_override_drift())
        results.extend(self._check_stale_account_state())
        results.extend(self._check_assignment_inconsistency())
        results.extend(self._check_crisis_flag_stale())

        for r in results:
            self._persist(r)
        return results

    # ---------- Cross-check 1: hash chain integrity ----------

    def _check_hash_chain_integrity(self) -> list[CrossCheckResult]:
        """Walk audit_log entries; verify each prev_hash matches canonical
        hash of previous entry's payload (per audit.hash_chain.verify_chain).
        """
        with Session(self.logs_engine) as session:
            rows = (
                session.execute(select(AuditLogEntry).order_by(AuditLogEntry.audit_id))
                .scalars()
                .all()
            )
        if not rows:
            return []
        # Convert ORM rows to canonical-hash-friendly dicts. Field order
        # doesn't matter; verify_chain uses canonical_json (sorted keys).
        entries = [
            {
                "audit_id": r.audit_id,
                "ts_utc": r.ts_utc,
                "action_category": r.action_category,
                "action_type": r.action_type,
                "severity": r.severity,
                "actor": r.actor,
                "target": r.target,
                "correlation_id": r.correlation_id,
                "account_type": r.account_type,
                "context_json": dict(r.context_json or {}),
                "prev_hash": r.prev_hash,
            }
            for r in rows
        ]
        ok, broken_idx, reason = verify_chain(entries)
        if ok:
            # Phase 7+ sub-7L (audit fix SEC3): persist chain head anchor
            # to platform.db.system_state. Tamper detection requires a
            # reference point — without it, an attacker with DB write
            # access could truncate the tail and verify_chain would still
            # pass on the shortened chain. The anchor (chain_length +
            # head_hash + ts) gives downstream tools a known-good baseline.
            self._anchor_chain_head(entries)
            return []
        broken_entry = entries[broken_idx] if broken_idx is not None else {}
        return [
            CrossCheckResult(
                check=CrossCheckName.HASH_CHAIN_INTEGRITY,
                severity=FindingSeverity.CRITICAL,
                subject_type="audit_log",
                subject_id=str(broken_entry.get("audit_id", broken_idx)),
                message=f"audit_log hash chain broken at entry {broken_idx}: {reason}",
                context={
                    "broken_idx": broken_idx,
                    "reason": reason,
                    "audit_id": broken_entry.get("audit_id"),
                },
            )
        ]

    def _anchor_chain_head(self, verified_entries: list[dict]) -> None:
        """Phase 7+ sub-7L (SEC3) — persist (chain_length, head_hash, ts) to
        platform.db.system_state['audit_chain_anchor'] after each successful
        verify. Best-effort: DB failures logged + swallowed (the anchor is a
        soft invariant, not part of the audit-write critical path)."""
        if not verified_entries:
            return
        head = verified_entries[-1]
        anchor_payload = (
            f"chain_length={len(verified_entries)};"
            f"head_audit_id={head.get('audit_id')};"
            f"head_prev_hash={head.get('prev_hash')};"
            f"verified_at={self._now_fn().isoformat()}"
        )
        try:
            with Session(self.platform_engine) as session:
                row = session.get(SystemState, "audit_chain_anchor")
                if row is None:
                    row = SystemState(
                        key="audit_chain_anchor",
                        value=anchor_payload,
                    )
                    session.add(row)
                else:
                    row.value = anchor_payload
                    row.updated_at = self._now_fn()
                session.commit()
        except Exception as e:  # noqa: BLE001
            _log.warning("audit chain anchor write failed: %s", e)

    # ---------- Cross-check 2: magic number conflict ----------

    def _check_magic_number_conflict(self) -> list[CrossCheckResult]:
        """Multiple Strategy rows sharing the same magic_base = bug or migration
        drift. DB-level UNIQUE constraint should catch this on INSERT, but
        we double-check at read time in case the schema was bypassed.

        Phase 9 (D2): magic is now a per-template FAMILY base; per-instance
        magics live on the Instance row (and have their own UNIQUE constraint).
        This check guards the family bases.
        """
        with Session(self.platform_engine) as session:
            rows = session.execute(select(Strategy)).scalars().all()
        by_magic: dict[int, list[str]] = defaultdict(list)
        for r in rows:
            by_magic[r.magic_base].append(r.strategy_id)
        out: list[CrossCheckResult] = []
        for magic, ids in by_magic.items():
            if len(ids) > 1:
                out.append(
                    CrossCheckResult(
                        check=CrossCheckName.MAGIC_NUMBER_CONFLICT,
                        severity=FindingSeverity.CRITICAL,
                        subject_type="platform",
                        subject_id=str(magic),
                        message=f"magic {magic} shared by {len(ids)} strategies: {ids}",
                        context={"magic": magic, "strategy_ids": sorted(ids)},
                    )
                )
        return out

    # ---------- Cross-check 3: override drift ----------

    def _check_override_drift(self) -> list[CrossCheckResult]:
        """`instance_overrides` rows targeting bucket-A locked keys = drift.

        We approximate "bucket-A locked" via a hardcoded list of known
        locked keys for MVP. Phase 6+ should read this from each template's
        default_config.json. False positives are acceptable for now.
        """
        # Conservative list of keys that are bucket-A in current templates.
        KNOWN_LOCKED = {
            "signal_logic",
            "signal_every_n_candles",
            "pyramid_sizing",
            "add_triggers_R",
            "chandelier_atr_multiplier",
            "chandelier_atr_period",
            "news_sensitivity",
        }
        with Session(self.platform_engine) as session:
            overrides = session.execute(select(InstanceOverride)).scalars().all()
        out: list[CrossCheckResult] = []
        for ov in overrides:
            if ov.param_key in KNOWN_LOCKED:
                out.append(
                    CrossCheckResult(
                        check=CrossCheckName.OVERRIDE_DRIFT,
                        severity=FindingSeverity.WARN,
                        subject_type="instance",
                        subject_id=ov.instance_id,
                        message=(
                            f"InstanceOverride targets known bucket-A key "
                            f"{ov.param_key!r} on instance {ov.instance_id}"
                        ),
                        context={
                            "param_key": ov.param_key,
                            "param_value": ov.param_value,
                        },
                    )
                )
        return out

    # ---------- Cross-check 4: stale account state ----------

    def _check_stale_account_state(self) -> list[CrossCheckResult]:
        """For each account that has EVER had a snapshot, alert if no
        snapshot in the last `stale_snapshot_hours`. Accounts without any
        snapshot are skipped (they may simply not be deployed).
        """
        with Session(self.analytics_engine) as session:
            # Latest snapshot per account
            rows = (
                session.execute(
                    select(AccountStateSnapshot).order_by(desc(AccountStateSnapshot.ts_utc))
                )
                .scalars()
                .all()
            )
        latest_per_acct: dict[str, datetime] = {}
        for r in rows:
            if r.account_id not in latest_per_acct:
                latest_per_acct[r.account_id] = r.ts_utc

        now = self._now_fn()
        cutoff = now - timedelta(hours=self.stale_snapshot_hours)
        out: list[CrossCheckResult] = []
        for acct_id, last_ts in latest_per_acct.items():
            last_aware = last_ts if last_ts.tzinfo else last_ts.replace(tzinfo=UTC)
            if last_aware < cutoff:
                age_h = (now - last_aware).total_seconds() / 3600.0
                out.append(
                    CrossCheckResult(
                        check=CrossCheckName.STALE_ACCOUNT_STATE,
                        severity=FindingSeverity.WARN,
                        subject_type="account",
                        subject_id=acct_id,
                        message=(
                            f"No account_state_snapshot for {acct_id} in "
                            f"{age_h:.1f}h (limit {self.stale_snapshot_hours:.1f}h)"
                        ),
                        context={
                            "last_snapshot_ts": last_aware.isoformat(),
                            "age_hours": age_h,
                            "limit_hours": self.stale_snapshot_hours,
                        },
                    )
                )
        return out

    # ---------- Cross-check 5: assignment inconsistency ----------

    def _check_assignment_inconsistency(self) -> list[CrossCheckResult]:
        """Each ApprovedStrategy with a current_assignment must point to
        an Instance that exists in platform.db. Orphaned assignments = bug.
        """
        with Session(self.analytics_engine) as session:
            approved = session.execute(select(ApprovedStrategy)).scalars().all()
        with Session(self.platform_engine) as session:
            instance_ids = {row[0] for row in session.execute(select(Instance.instance_id)).all()}
        out: list[CrossCheckResult] = []
        for ap in approved:
            assign = ap.current_assignment_json or None
            if not assign:
                continue
            ref_instance = assign.get("instance_id")
            if ref_instance and ref_instance not in instance_ids:
                out.append(
                    CrossCheckResult(
                        check=CrossCheckName.ASSIGNMENT_INCONSISTENCY,
                        severity=FindingSeverity.CRITICAL,
                        subject_type="strategy",
                        subject_id=ap.strategy_id,
                        message=(
                            f"ApprovedStrategy {ap.strategy_id} assigned to "
                            f"instance {ref_instance!r} which does not exist"
                        ),
                        context={
                            "strategy_id": ap.strategy_id,
                            "assignment": assign,
                        },
                    )
                )
        return out

    # ---------- Cross-check 6: crisis flag stale ----------

    def _check_crisis_flag_stale(self) -> list[CrossCheckResult]:
        """crisis.lock present on disk but no audit_log entry indicating
        a recent crisis event = the lock may be stuck from a prior session.
        Stuck locks silently block all trading; surface them.
        """
        if self.crisis_lock_path is None or not self.crisis_lock_path.exists():
            return []

        # Look for any audit log entry mentioning a crisis action in last 7 days.
        # Crisis-module writes action_type starting with "CRISIS_" (e.g.
        # CRISIS_ACTIVATED, CRISIS_KILL_ALL); we match on prefix.
        now = self._now_fn()
        cutoff = now - timedelta(days=7)
        with Session(self.logs_engine) as session:
            recent = (
                session.execute(
                    select(AuditLogEntry)
                    .where(AuditLogEntry.ts_utc >= cutoff)
                    .where(AuditLogEntry.action_type.like("CRISIS_%"))
                )
                .scalars()
                .all()
            )
        if recent:
            return []

        # Lock exists but no recent crisis → likely stuck
        return [
            CrossCheckResult(
                check=CrossCheckName.CRISIS_FLAG_STALE,
                severity=FindingSeverity.CRITICAL,
                subject_type="platform",
                subject_id="crisis.lock",
                message=(
                    f"crisis.lock present at {self.crisis_lock_path} "
                    "but no crisis event in last 7 days — likely stuck"
                ),
                context={"lock_path": str(self.crisis_lock_path)},
            )
        ]

    # ---------- Persistence ----------

    def _persist(self, result: CrossCheckResult) -> None:
        self.findings_store.write_finding(
            source_module=SOURCE_MODULE,
            severity=result.severity,
            category=result.check.value,
            subject_type=result.subject_type,
            subject_id=result.subject_id,
            message=result.message,
            context=dict(result.context),
        )
