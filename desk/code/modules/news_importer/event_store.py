"""Event store — DB persistence for FTMO economic events.

Reads/writes logs.db.economic_events. Dedup on (ts_utc, title,
instrument_raw). On conflict, updates forecast/actual/previous (these
fields populate AFTER FTMO publishes the event).
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

from dateutil.parser import isoparse
from sqlalchemy import Engine, and_, select
from sqlalchemy.orm import Session

from db.models.logs import EconomicEvent
from modules.symbol_catalog.ftmo_client import FTMOEvent

_log = logging.getLogger(__name__)


class EventStore:
    """SQLAlchemy-backed event persistence."""

    def __init__(self, engine: Engine) -> None:
        self.engine = engine

    def upsert_events(self, events: list[FTMOEvent]) -> tuple[int, int]:
        """Insert new + update existing matching (ts_utc, title, instrument_raw).

        Returns (n_new, n_updated).
        """
        n_new = 0
        n_updated = 0
        now = datetime.now(tz=UTC)

        with Session(self.engine) as s:
            for ev in events:
                ts_utc = self._parse_iso_to_utc(ev.date)
                if ts_utc is None:
                    _log.warning("Skipping event with unparseable date: %r", ev.date)
                    continue

                row = s.scalars(
                    select(EconomicEvent).where(
                        and_(
                            EconomicEvent.ts_utc == ts_utc,
                            EconomicEvent.title == ev.title,
                            EconomicEvent.instrument_raw == ev.instrument,
                        )
                    )
                ).first()

                if row is None:
                    s.add(
                        EconomicEvent(
                            ts_utc=ts_utc,
                            title=ev.title,
                            instrument_raw=ev.instrument,
                            impact=ev.impact,
                            restriction=ev.restriction,
                            event_type=ev.eventType,
                            forecast=ev.forecast,
                            previous=ev.previous,
                            actual=ev.actual,
                            fetched_at=now,
                        )
                    )
                    n_new += 1
                else:
                    changed = False
                    if row.impact != ev.impact:
                        row.impact = ev.impact
                        changed = True
                    if row.restriction != ev.restriction:
                        row.restriction = ev.restriction
                        changed = True
                    if row.event_type != ev.eventType:
                        row.event_type = ev.eventType
                        changed = True
                    if row.forecast != ev.forecast:
                        row.forecast = ev.forecast
                        changed = True
                    if row.previous != ev.previous:
                        row.previous = ev.previous
                        changed = True
                    if row.actual != ev.actual:
                        row.actual = ev.actual
                        changed = True
                    if changed:
                        row.fetched_at = now
                        n_updated += 1
            s.commit()

        return n_new, n_updated

    def get_events_in_window(
        self, *, start: datetime, end: datetime, restricted_only: bool = False
    ) -> list[EconomicEvent]:
        with Session(self.engine) as s:
            q = select(EconomicEvent).where(
                EconomicEvent.ts_utc >= start, EconomicEvent.ts_utc <= end
            )
            if restricted_only:
                q = q.where(EconomicEvent.restriction.is_(True))
            return list(s.scalars(q.order_by(EconomicEvent.ts_utc)))

    def get_restricted_events_around(
        self, *, when: datetime, lookback: timedelta, lookahead: timedelta
    ) -> list[EconomicEvent]:
        """Restricted events in [when - lookback, when + lookahead]."""
        return self.get_events_in_window(
            start=when - lookback, end=when + lookahead, restricted_only=True
        )

    def count(self) -> int:
        with Session(self.engine) as s:
            from sqlalchemy import func

            return s.scalar(select(func.count()).select_from(EconomicEvent)) or 0

    def latest_fetch_time(self) -> datetime | None:
        """Newest `fetched_at` across the cached events (feed freshness)."""
        with Session(self.engine) as s:
            from sqlalchemy import func

            value = s.scalar(select(func.max(EconomicEvent.fetched_at)))
        if value is None:
            return None
        return value if value.tzinfo is not None else value.replace(tzinfo=UTC)

    @staticmethod
    def _parse_iso_to_utc(s: str) -> datetime | None:
        try:
            dt = isoparse(s)
        except (ValueError, TypeError):
            return None
        if dt.tzinfo is None:
            # FTMO always sends tz-aware ISO; if missing, assume UTC
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC)
