"""FakeCalendar — controlled news event injection for tests.

Doctrine §14.3: integration_ci uses FakeCalendar instead of real
FTMO/ForexFactory feeds. Inject restricted events at specific UTC
timestamps; tests verify strategy + manager behave correctly.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta


@dataclass
class FakeNewsEvent:
    """A scheduled news event for the fake calendar."""

    name: str  # e.g. "FOMC Rate Decision", "CPI"
    instrument: str  # e.g. "USD" (currency code) or "ALL"
    ts_utc: datetime
    is_restricted: bool = True  # FTMO restricted = no-trade window
    severity: str = "high"  # "high", "medium", "low"


class FakeCalendar:
    """In-memory calendar with manually inserted events.

    Usage:
        cal = FakeCalendar()
        cal.add_event(FakeNewsEvent(
            name="FOMC", instrument="USD",
            ts_utc=datetime(2026, 5, 8, 18, 0, tzinfo=timezone.utc),
        ))
        nxt = cal.next_event_for("USD", now=datetime(2026, 5, 8, 17, 0, tzinfo=timezone.utc))
        assert nxt is not None and nxt.is_restricted
    """

    def __init__(self) -> None:
        self.events: list[FakeNewsEvent] = []

    def add_event(self, event: FakeNewsEvent) -> None:
        self.events.append(event)

    def add_events(self, events: list[FakeNewsEvent]) -> None:
        self.events.extend(events)

    def clear(self) -> None:
        self.events.clear()

    def next_event_for(
        self,
        instrument: str,
        *,
        now: datetime,
    ) -> FakeNewsEvent | None:
        """Return earliest future event matching instrument or "ALL"."""
        candidates = [
            e
            for e in self.events
            if e.ts_utc >= now and (e.instrument == instrument or e.instrument == "ALL")
        ]
        if not candidates:
            return None
        return min(candidates, key=lambda e: e.ts_utc)

    def is_restricted_at(
        self,
        instrument: str,
        *,
        now: datetime,
        window_minutes_before: int = 70,
        window_minutes_after: int = 30,
    ) -> bool:
        """Doctrine §15.6: news-restricted = hard no-trade gate.
        Default 70 min before + 30 min after for FTMO compliance.
        """
        for e in self.events:
            if not e.is_restricted:
                continue
            if e.instrument != instrument and e.instrument != "ALL":
                continue
            window_start = e.ts_utc - timedelta(minutes=window_minutes_before)
            window_end = e.ts_utc + timedelta(minutes=window_minutes_after)
            if window_start <= now <= window_end:
                return True
        return False

    def events_in_window(
        self,
        instrument: str,
        *,
        start: datetime,
        end: datetime,
    ) -> list[FakeNewsEvent]:
        return [
            e
            for e in self.events
            if start <= e.ts_utc <= end and (e.instrument == instrument or e.instrument == "ALL")
        ]
