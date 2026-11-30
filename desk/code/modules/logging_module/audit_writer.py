"""Audit writer — hash-chained writes to logs.audit_log. Doctrine §13.3.

Each new entry's `prev_hash` references the canonical hash of the
previous entry's content (excluding its own prev_hash field). Writes
are serialized via an asyncio Lock to prevent race conditions on the
chain head.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import Engine, desc, select
from sqlalchemy.orm import Session

from audit.entry import ActionCategory, Actor, AuditSeverity
from audit.hash_chain import GENESIS_PREV_HASH, compute_chain_hash
from db.models.logs import AuditLogEntry

_log = logging.getLogger(__name__)


class AuditWriter:
    """Hash-chained audit writer.

    Thread-safety: chain integrity requires serialized writes, so we
    use an asyncio Lock. For multi-process scenarios (multiple modules
    writing to the same audit log via separate processes) the partial
    unique index OR a DB-level row lock would be needed; for MVP all
    writes go through the logging-module winglet (single async loop).
    """

    def __init__(self, engine: Engine) -> None:
        self.engine = engine
        self._lock = asyncio.Lock()

    async def write(
        self,
        *,
        action_category: ActionCategory | str,
        action_type: str,
        severity: AuditSeverity | str,
        actor: Actor | str,
        target: str | None = None,
        correlation_id: str | None = None,
        account_type: str | None = None,
        context: dict[str, Any] | None = None,
        ts_utc: datetime | None = None,
    ) -> int:
        """Write a single audit row, computing prev_hash from the
        current chain head. Returns the new audit_id.
        """
        async with self._lock:
            return await asyncio.to_thread(
                self._write_sync,
                action_category=str(action_category),
                action_type=action_type,
                severity=str(severity),
                actor=str(actor),
                target=target,
                correlation_id=correlation_id,
                account_type=account_type,
                context=context or {},
                ts_utc=ts_utc or datetime.now(tz=UTC),
            )

    def _write_sync(
        self,
        *,
        action_category: str,
        action_type: str,
        severity: str,
        actor: str,
        target: str | None,
        correlation_id: str | None,
        account_type: str | None,
        context: dict[str, Any],
        ts_utc: datetime,
    ) -> int:
        with Session(self.engine) as s:
            # Find current chain head (most recent audit_id)
            head = s.scalars(
                select(AuditLogEntry).order_by(desc(AuditLogEntry.audit_id)).limit(1)
            ).first()

            if head is None:
                prev_hash = GENESIS_PREV_HASH
            else:
                prev_hash = compute_chain_hash(self._head_payload(head))

            entry = AuditLogEntry(
                ts_utc=ts_utc,
                action_category=action_category,
                action_type=action_type,
                severity=severity,
                actor=actor,
                target=target,
                correlation_id=correlation_id,
                account_type=account_type,
                context_json=context,
                prev_hash=prev_hash,
            )
            s.add(entry)
            s.commit()
            s.refresh(entry)
            return entry.audit_id

    @staticmethod
    def _head_payload(row: AuditLogEntry) -> dict[str, Any]:
        """Build the canonical payload of an existing audit row, exactly
        matching what AuditEntry.to_chain_payload() produces. Must stay
        in sync with audit.entry.AuditEntry serialization.
        """
        return {
            "ts_utc": row.ts_utc.isoformat(),
            "action_category": row.action_category,
            "action_type": row.action_type,
            "severity": row.severity,
            "actor": row.actor,
            "target": row.target,
            "context_json": row.context_json,
            "correlation_id": row.correlation_id,
            "account_type": row.account_type,
        }
