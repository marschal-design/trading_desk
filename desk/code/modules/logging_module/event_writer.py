"""Event writer — handles INFO/WARN/CRITICAL events to logs.events.

Doctrine LOGDESIGN.md hybrid sync/async write architecture:
- INFO: async-queued (best-effort observability tier)
- WARN/CRITICAL: synchronous (must be persisted before continuing)

For Phase 1 MVP we use synchronous writes for all severities to keep
implementation simple. Async queue is a Phase 2 hardening enhancement.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import Engine
from sqlalchemy.orm import Session

from db.models.logs import LogEvent

_log = logging.getLogger(__name__)


class EventWriter:
    """Synchronous event writer. Phase 1 MVP scope.

    Future (Phase 2): hybrid async/sync routing per severity, in-memory
    buffer, flush on backpressure, 4-layer flooding protection.
    """

    def __init__(self, engine: Engine) -> None:
        self.engine = engine

    def write(
        self,
        *,
        severity: str,
        source: str,
        event_type: str,
        message: str,
        payload: dict[str, Any] | None = None,
        strategy_name: str | None = None,
        account_id: str | None = None,
        correlation_id: str | None = None,
        ts_utc: datetime | None = None,
    ) -> int:
        """Write a single event row. Returns the new event_id."""
        event = LogEvent(
            ts_utc=ts_utc or datetime.now(tz=UTC),
            severity=severity,
            source=source,
            event_type=event_type,
            message=message,
            payload_json=payload or {},
            strategy_name=strategy_name,
            account_id=account_id,
            correlation_id=correlation_id,
        )
        with Session(self.engine) as s:
            s.add(event)
            s.commit()
            s.refresh(event)
            return event.event_id
