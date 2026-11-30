"""ApprovedStrategyRegistry — CRUD on `analytics.db.approved_strategies`.

Paper-trader consumes this (Phase 4 step 6) to know which strategies are
unassigned + due for paper continuous mode. Phase 5: read + write helpers.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from db.models import ApprovedStrategy


@dataclass(frozen=True)
class AssignmentInfo:
    account_id: str
    instance_id: str
    mode: str  # paper | demo | live


@dataclass(frozen=True)
class ApprovedStrategyRow:
    id: int
    strategy_id: str
    version_hash: str
    approval_date: datetime
    approver: str
    gates_passed: dict
    assignment: AssignmentInfo | None
    notes: str


class ApprovedStrategyRegistry:
    """Read + write to `analytics.db.approved_strategies`."""

    def __init__(self, engine: Engine) -> None:
        self.engine = engine

    # ---------- Write ----------

    def add(
        self,
        *,
        strategy_id: str,
        version_hash: str,
        gates_passed: dict | None = None,
        approver: str = "operator",
        notes: str = "",
        approval_date: datetime | None = None,
    ) -> ApprovedStrategyRow:
        """Add a new approved strategy (status: unassigned)."""
        when = approval_date or datetime.now(tz=UTC)
        with Session(self.engine) as session:
            row = ApprovedStrategy(
                strategy_id=strategy_id,
                version_hash=version_hash,
                approval_date=when,
                approver=approver,
                gates_passed_json=dict(gates_passed or {}),
                current_assignment_json=None,
                notes=notes,
            )
            session.add(row)
            session.commit()
            session.refresh(row)
            return _to_summary(row)

    def mark_assigned(
        self, strategy_id: str, *, account_id: str, instance_id: str, mode: str
    ) -> bool:
        """Set assignment fields. Mode ∈ {paper, demo, live}. Returns True
        if a row matched, False if strategy_id is unknown.
        """
        with Session(self.engine) as session:
            row = session.execute(
                select(ApprovedStrategy).where(ApprovedStrategy.strategy_id == strategy_id)
            ).scalar_one_or_none()
            if row is None:
                return False
            row.current_assignment_json = {
                "account_id": account_id,
                "instance_id": instance_id,
                "mode": mode,
            }
            session.commit()
        return True

    def mark_unassigned(self, strategy_id: str) -> bool:
        """Clear assignment (paper-trader auto-spawns these on its next tick)."""
        with Session(self.engine) as session:
            row = session.execute(
                select(ApprovedStrategy).where(ApprovedStrategy.strategy_id == strategy_id)
            ).scalar_one_or_none()
            if row is None:
                return False
            row.current_assignment_json = None
            session.commit()
        return True

    # ---------- Read ----------

    def get(self, strategy_id: str) -> ApprovedStrategyRow | None:
        with Session(self.engine) as session:
            row = session.execute(
                select(ApprovedStrategy).where(ApprovedStrategy.strategy_id == strategy_id)
            ).scalar_one_or_none()
        return _to_summary(row) if row is not None else None

    def list_all(self) -> list[ApprovedStrategyRow]:
        with Session(self.engine) as session:
            rows = session.execute(select(ApprovedStrategy)).scalars().all()
        return [_to_summary(r) for r in rows]

    def list_unassigned(self) -> list[ApprovedStrategyRow]:
        """Paper-trader auto-spawn target list.

        SQLite JSON `IS NULL` semantics differ from regular columns, so
        we filter in Python after a full read. Volume is bounded
        (one row per approved strategy, expected <100 for MVP scale).
        """
        with Session(self.engine) as session:
            rows = session.execute(select(ApprovedStrategy)).scalars().all()
        return [_to_summary(r) for r in rows if not r.current_assignment_json]

    def list_by_mode(self, mode: str) -> list[ApprovedStrategyRow]:
        """Filter by current assignment mode (paper / demo / live)."""
        with Session(self.engine) as session:
            rows = session.execute(select(ApprovedStrategy)).scalars().all()
        out: list[ApprovedStrategyRow] = []
        for r in rows:
            assign = r.current_assignment_json or None
            if assign and assign.get("mode") == mode:
                out.append(_to_summary(r))
        return out


def _to_summary(row: ApprovedStrategy) -> ApprovedStrategyRow:
    assignment = None
    raw_assign = row.current_assignment_json or None
    if raw_assign:
        assignment = AssignmentInfo(
            account_id=raw_assign["account_id"],
            instance_id=raw_assign["instance_id"],
            mode=raw_assign["mode"],
        )
    return ApprovedStrategyRow(
        id=row.id,
        strategy_id=row.strategy_id,
        version_hash=row.version_hash,
        approval_date=row.approval_date,
        approver=row.approver,
        gates_passed=dict(row.gates_passed_json or {}),
        assignment=assignment,
        notes=row.notes,
    )
