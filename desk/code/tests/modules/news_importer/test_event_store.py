"""Tests for EventStore — DB persistence + dedup."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from db.factory import DBFactory
from db.models.logs import EconomicEvent
from modules.news_importer.event_store import EventStore
from modules.symbol_catalog.ftmo_client import FTMOEvent


def _ev(
    *,
    title: str = "NFP",
    instrument: str = "USD + US Indices + XAUUSD + DXY",
    impact: str = "high",
    restriction: bool = True,
    date: str = "2026-05-08T14:30:00+02:00",
    forecast: str | None = None,
    actual: str | None = None,
) -> FTMOEvent:
    return FTMOEvent(
        title=title,
        impact=impact,
        instrument=instrument,
        restriction=restriction,
        eventType="normal",
        date=date,
        forecast=forecast,
        actual=actual,
    )


@pytest.fixture
def store():
    factory = DBFactory()
    s = EventStore(factory.logs_engine())
    yield s
    factory.dispose_all()


class TestUpsert:
    def test_first_insert(self, store) -> None:
        n_new, n_updated = store.upsert_events([_ev()])
        assert n_new == 1
        assert n_updated == 0

    def test_duplicate_ignored(self, store) -> None:
        store.upsert_events([_ev()])
        n_new, n_updated = store.upsert_events([_ev()])
        # Same content → no change recorded
        assert n_new == 0
        assert n_updated == 0

    def test_updated_actual_field_counts_as_update(self, store) -> None:
        store.upsert_events([_ev(forecast="180K", actual=None)])
        # Same event, now actual populated (post-release)
        n_new, n_updated = store.upsert_events([_ev(forecast="180K", actual="190K")])
        assert n_new == 0
        assert n_updated == 1

    def test_different_instrument_treated_separately(self, store) -> None:
        store.upsert_events(
            [_ev(title="NFP", instrument="USD"), _ev(title="NFP", instrument="EUR")]
        )
        # Two different keys (ts+title same, instrument differs)
        assert store.count() == 2

    def test_unparseable_date_skipped(self, store) -> None:
        bad = _ev(date="not-a-date")
        n_new, _ = store.upsert_events([bad])
        assert n_new == 0


class TestQueries:
    def test_get_in_window(self, store) -> None:
        store.upsert_events(
            [
                _ev(title="Event1", date="2026-05-08T10:00:00+00:00"),
                _ev(title="Event2", date="2026-05-08T14:00:00+00:00"),
                _ev(title="Event3", date="2026-05-08T18:00:00+00:00"),
            ]
        )
        rows = store.get_events_in_window(
            start=datetime(2026, 5, 8, 12, tzinfo=UTC),
            end=datetime(2026, 5, 8, 16, tzinfo=UTC),
        )
        assert len(rows) == 1
        assert rows[0].title == "Event2"

    def test_restricted_only_filter(self, store) -> None:
        store.upsert_events(
            [
                _ev(title="Restricted", restriction=True),
                _ev(title="NotRestricted", restriction=False, instrument="JPY"),
            ]
        )
        rows = store.get_events_in_window(
            start=datetime(2026, 5, 8, tzinfo=UTC),
            end=datetime(2026, 5, 9, tzinfo=UTC),
            restricted_only=True,
        )
        assert len(rows) == 1
        assert rows[0].title == "Restricted"

    def test_around_helper(self, store) -> None:
        when = datetime(2026, 5, 8, 14, 30, tzinfo=UTC)
        store.upsert_events([_ev(date=when.isoformat())])
        rows = store.get_restricted_events_around(
            when=when, lookback=timedelta(minutes=5), lookahead=timedelta(minutes=5)
        )
        assert len(rows) == 1


class TestTimezoneNormalization:
    def test_event_with_offset_stored_as_utc(self, store) -> None:
        store.upsert_events([_ev(date="2026-05-08T14:30:00+02:00")])
        with Session(store.engine) as s:
            row = s.scalar(select(EconomicEvent))
            # 14:30 +02 == 12:30 UTC
            assert row is not None
            assert row.ts_utc.hour == 12
            assert row.ts_utc.minute == 30
