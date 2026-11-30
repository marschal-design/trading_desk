"""FindingsStore — generic CRUD on `analytics.db.audit_findings`.

Used by claude-cli-admin + strategy-grouping (Phase 5). Future modules
that produce findings (e.g. Phase 6 UI manual flagging) use the same
store. Severity + category strings are stable enough for filters and
analytics — keep them documented in the writer's source file.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import desc, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from db.models import AuditFinding


class FindingSeverity(StrEnum):
    INFO = "info"
    WARN = "warn"
    CRITICAL = "critical"


class FindingStatus(StrEnum):
    OPEN = "open"
    ACKNOWLEDGED = "acknowledged"
    RESOLVED = "resolved"
    DISMISSED = "dismissed"


@dataclass(frozen=True)
class FindingSummary:
    """Read view of one finding row — flat shape for callers."""

    id: int
    ts_utc: datetime
    source_module: str
    severity: FindingSeverity
    category: str
    subject_type: str
    subject_id: str
    message: str
    context: dict[str, Any]
    status: FindingStatus


class FindingsStore:
    """One store per analytics.db engine. Thread-safe via SQLAlchemy sessions."""

    def __init__(self, engine: Engine) -> None:
        self.engine = engine

    # ---------- Write ----------

    def write_finding(
        self,
        *,
        source_module: str,
        severity: FindingSeverity | str,
        category: str,
        subject_type: str,
        subject_id: str,
        message: str,
        context: dict[str, Any] | None = None,
    ) -> int:
        """Insert a new finding (status=open). Returns the new id."""
        sev = severity.value if isinstance(severity, FindingSeverity) else severity
        row = AuditFinding(
            source_module=source_module,
            severity=sev,
            category=category,
            subject_type=subject_type,
            subject_id=subject_id,
            message=message,
            context_json=dict(context or {}),
            status=FindingStatus.OPEN.value,
        )
        with Session(self.engine) as session:
            session.add(row)
            session.commit()
            return row.id

    # ---------- Read ----------

    def list_open(
        self,
        *,
        source_module: str | None = None,
        category: str | None = None,
        severity: FindingSeverity | str | None = None,
        limit: int = 200,
    ) -> list[FindingSummary]:
        """Return open findings, newest first. Optional filters compose."""
        stmt = select(AuditFinding).where(AuditFinding.status == FindingStatus.OPEN.value)
        if source_module is not None:
            stmt = stmt.where(AuditFinding.source_module == source_module)
        if category is not None:
            stmt = stmt.where(AuditFinding.category == category)
        if severity is not None:
            sev = severity.value if isinstance(severity, FindingSeverity) else severity
            stmt = stmt.where(AuditFinding.severity == sev)
        # ts_utc is second-resolution in SQLite; id breaks ties so "newest first"
        # stays deterministic when several findings land in the same second.
        stmt = stmt.order_by(desc(AuditFinding.ts_utc), desc(AuditFinding.id)).limit(limit)
        with Session(self.engine) as session:
            rows = session.execute(stmt).scalars().all()
        return [_to_summary(r) for r in rows]

    def get(self, finding_id: int) -> FindingSummary | None:
        with Session(self.engine) as session:
            row = session.get(AuditFinding, finding_id)
        return _to_summary(row) if row is not None else None

    def count_open_by_category(self, *, source_module: str | None = None) -> dict[str, int]:
        """Histogram of open findings per category. Useful for dashboards."""
        stmt = select(AuditFinding).where(AuditFinding.status == FindingStatus.OPEN.value)
        if source_module is not None:
            stmt = stmt.where(AuditFinding.source_module == source_module)
        with Session(self.engine) as session:
            rows = session.execute(stmt).scalars().all()
        out: dict[str, int] = {}
        for r in rows:
            out[r.category] = out.get(r.category, 0) + 1
        return out

    # ---------- State transitions ----------

    def acknowledge(self, finding_id: int, *, by: str, note: str = "") -> bool:
        return self._transition(finding_id, FindingStatus.ACKNOWLEDGED, by=by, note=note)

    def resolve(self, finding_id: int, *, by: str, note: str = "") -> bool:
        return self._transition(finding_id, FindingStatus.RESOLVED, by=by, note=note)

    def dismiss(self, finding_id: int, *, by: str, note: str = "") -> bool:
        return self._transition(finding_id, FindingStatus.DISMISSED, by=by, note=note)

    def _transition(
        self, finding_id: int, new_status: FindingStatus, *, by: str, note: str
    ) -> bool:
        with Session(self.engine) as session:
            row = session.get(AuditFinding, finding_id)
            if row is None:
                return False
            row.status = new_status.value
            # `acknowledged_*` describes acknowledgement only. Resolving or
            # dismissing a finding used to overwrite it, falsifying the "user saw
            # this" trail (audit M14).
            if new_status is FindingStatus.ACKNOWLEDGED and row.acknowledged_at is None:
                row.acknowledged_at = datetime.now(tz=UTC)
                row.acknowledged_by = by
            if note:
                row.resolution_note = note
            session.commit()
        return True


def _to_summary(row: AuditFinding) -> FindingSummary:
    return FindingSummary(
        id=row.id,
        ts_utc=row.ts_utc,
        source_module=row.source_module,
        severity=FindingSeverity(row.severity),
        category=row.category,
        subject_type=row.subject_type,
        subject_id=row.subject_id,
        message=row.message,
        context=dict(row.context_json or {}),
        status=FindingStatus(row.status),
    )
