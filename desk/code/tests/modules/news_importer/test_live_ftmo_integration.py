"""End-to-end live integration: real FTMO API → store → query.

Gated as local_only with INTEGRATION_TEST_REAL_FTMO=1.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta

import pytest

from db.factory import DBFactory
from modules.news_importer.event_store import EventStore
from modules.news_importer.poller import NewsPoller
from modules.news_importer.restriction_check import RestrictionChecker
from modules.symbol_catalog.catalog import SymbolCatalog
from modules.symbol_catalog.ftmo_client import FTMOClient

_LIVE = os.environ.get("INTEGRATION_TEST_REAL_FTMO") == "1"

pytestmark = pytest.mark.local_only

skip_if_not_live = pytest.mark.skipif(not _LIVE, reason="set INTEGRATION_TEST_REAL_FTMO=1")


@skip_if_not_live
@pytest.mark.asyncio
async def test_live_ftmo_to_store_roundtrip() -> None:
    """Full flow: FTMO API → poller upsert → store query → restriction check."""
    factory = DBFactory()
    try:
        # Build catalog with real FTMO data
        client = FTMOClient()
        catalog = SymbolCatalog(factory.analytics_engine())
        symbols = await client.fetch_symbols()
        catalog.upsert_from_ftmo(symbols)
        catalog.load()
        assert len(catalog.all()) > 50

        # Build store + poller
        store = EventStore(factory.logs_engine())
        poller = NewsPoller(
            ftmo_client=client,
            event_store=store,
            poll_interval_s=999.0,  # we trigger manually
            lookback_days=14,
            lookahead_days=0,
        )

        # Pull past 14 days
        n_new, _ = await poller.refresh_now()
        print(f"\n  Live: pulled {n_new} new events")
        assert n_new > 0  # any normal week has at least a few events

        # Restriction check: build checker + query for AUDUSD around recent restricted event
        checker = RestrictionChecker(event_store=store, symbol_catalog=catalog)

        # Find a recent restricted event
        now = datetime.now(tz=UTC)
        restricted = store.get_events_in_window(
            start=now - timedelta(days=14),
            end=now,
            restricted_only=True,
        )
        assert len(restricted) > 0, "Past 14d should normally have ≥1 restricted event"

        # Pick first AUDUSD-affecting event (USD, AUD, or matching specific)
        relevant = None
        for ev in restricted:
            matches = catalog.match_restriction_string(ev.instrument_raw)
            if any(m.canonical == "AUDUSD" for m in matches):
                relevant = ev
                break

        if relevant:
            # Query at exact event time → must be restricted
            result = checker.is_restricted_at("AUDUSD", relevant.ts_utc)
            assert result.is_restricted is True
            assert len(result.matching_events) >= 1
            print(f"  Verified AUDUSD restricted at {relevant.ts_utc}: {relevant.title}")
        else:
            print("  No AUDUSD-affecting restricted event in past 14d window")
    finally:
        factory.dispose_all()
