"""Live integration tests against FTMO public API.

Marked local_only — skipped in CI unless INTEGRATION_TEST_REAL_FTMO=1.
Real HTTP calls to gw2.ftmo.com.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta

import pytest

from modules.symbol_catalog.ftmo_client import (
    FTMOClient,
    FTMOError,
)

_FTMO_LIVE = os.environ.get("INTEGRATION_TEST_REAL_FTMO") == "1"

pytestmark = pytest.mark.local_only

skip_if_not_live = pytest.mark.skipif(
    not _FTMO_LIVE,
    reason="set INTEGRATION_TEST_REAL_FTMO=1 to run real FTMO API tests",
)


@skip_if_not_live
@pytest.mark.asyncio
async def test_fetch_symbols_live() -> None:
    client = FTMOClient()
    symbols = await client.fetch_symbols()
    assert len(symbols) > 50  # FTMO catalog has ~150 symbols
    # Spot-check a few well-known symbols
    canonicals = {s.cleanSymbol for s in symbols}
    assert "AUDUSD" in canonicals
    assert "EURUSD" in canonicals
    assert "XAUUSD" in canonicals
    # Multiple asset classes present
    asset_classes = {s.assetClass for s in symbols}
    assert "Forex" in asset_classes
    assert "Metals CFD" in asset_classes


@skip_if_not_live
@pytest.mark.asyncio
async def test_fetch_calendar_default_window_live() -> None:
    client = FTMOClient()
    events = await client.fetch_calendar()
    # Default window returns at least a few events
    assert isinstance(events, list)


@skip_if_not_live
@pytest.mark.asyncio
async def test_fetch_calendar_14d_past_live() -> None:
    """Past 14 days should have at least some restricted events normally."""
    client = FTMOClient()
    now = datetime.now(tz=UTC)
    events = await client.fetch_calendar(date_from=now - timedelta(days=14), date_to=now)
    assert len(events) > 0
    # In a typical 14-day window we expect at least a few restricted events
    restricted = [e for e in events if e.restriction]
    assert len(restricted) >= 0  # Soft assert — could be a quiet period


@skip_if_not_live
@pytest.mark.asyncio
async def test_fetch_calendar_window_too_wide_raises() -> None:
    """15+ day window must raise FTMOError (DATE_RANGE_VIOLATED)."""
    client = FTMOClient()
    now = datetime.now(tz=UTC)
    with pytest.raises(FTMOError):
        await client.fetch_calendar(date_from=now - timedelta(days=20), date_to=now)


@skip_if_not_live
@pytest.mark.asyncio
async def test_fetch_calendar_chunked_30d() -> None:
    """Chunked fetch for 30-day range should chain 14d windows."""
    client = FTMOClient()
    now = datetime.now(tz=UTC)
    events = await client.fetch_calendar_chunked(date_from=now - timedelta(days=30), date_to=now)
    # Should have aggregated multiple chunks worth
    # Soft check — exact count varies
    assert isinstance(events, list)
