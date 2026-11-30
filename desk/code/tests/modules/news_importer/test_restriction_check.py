"""Tests for RestrictionChecker — the AUDUSD-priority test cases.

Covers Stijn-confirmed scope: USD events affect AUDUSD, AUD events
affect AUDUSD, CAD events do NOT, crypto excluded, time window logic.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from db.factory import DBFactory
from modules.news_importer.event_store import EventStore
from modules.news_importer.restriction_check import RestrictionChecker
from modules.symbol_catalog.catalog import SymbolCatalog
from modules.symbol_catalog.ftmo_client import FTMOEvent, FTMOSymbol

_CANNED_SYMBOLS = [
    FTMOSymbol(
        symbol="AUD/USD", cleanSymbol="AUDUSD", assetClass="Forex", symbolName="x", digits=5
    ),
    FTMOSymbol(
        symbol="EUR/USD", cleanSymbol="EURUSD", assetClass="Forex", symbolName="x", digits=5
    ),
    FTMOSymbol(
        symbol="USD/CAD", cleanSymbol="USDCAD", assetClass="Forex", symbolName="x", digits=5
    ),
    FTMOSymbol(
        symbol="AUD/CAD", cleanSymbol="AUDCAD", assetClass="Forex", symbolName="x", digits=5
    ),
    FTMOSymbol(
        symbol="GBP/USD", cleanSymbol="GBPUSD", assetClass="Forex", symbolName="x", digits=5
    ),
    FTMOSymbol(
        symbol="XAU/USD", cleanSymbol="XAUUSD", assetClass="Metals CFD", symbolName="x", digits=2
    ),
    FTMOSymbol(
        symbol="BTC/USD", cleanSymbol="BTCUSD", assetClass="Crypto CFD", symbolName="x", digits=2
    ),
    FTMOSymbol(
        symbol="ETH/USD", cleanSymbol="ETHUSD", assetClass="Crypto CFD", symbolName="x", digits=2
    ),
]


def _ev(
    *,
    title: str,
    instrument: str,
    date: datetime,
    restriction: bool = True,
    impact: str = "high",
) -> FTMOEvent:
    return FTMOEvent(
        title=title,
        impact=impact,
        instrument=instrument,
        restriction=restriction,
        eventType="normal",
        date=date.isoformat(),
    )


@pytest.fixture
def setup():
    factory = DBFactory()
    store = EventStore(factory.logs_engine())
    catalog = SymbolCatalog(factory.analytics_engine())
    catalog.upsert_from_ftmo(_CANNED_SYMBOLS)
    catalog.load()
    checker = RestrictionChecker(event_store=store, symbol_catalog=catalog)
    yield store, catalog, checker
    factory.dispose_all()


# ---------- AUDUSD-priority tests (Stijn pilot) ----------


class TestAUDUSDPilot:
    def test_nfp_blocks_audusd(self, setup) -> None:
        store, _, checker = setup
        nfp_time = datetime(2026, 5, 8, 14, 30, tzinfo=UTC)
        store.upsert_events(
            [
                _ev(
                    title="Non-Farm Employment Change",
                    instrument="USD + US Indices + XAUUSD + DXY",
                    date=nfp_time,
                )
            ]
        )

        # 30 min before NFP — within 70-min lookback → restricted
        result = checker.is_restricted_at("AUDUSD", nfp_time - timedelta(minutes=30))
        assert result.is_restricted is True
        assert len(result.matching_events) == 1
        assert result.matching_events[0].title == "Non-Farm Employment Change"

    def test_fomc_blocks_audusd(self, setup) -> None:
        store, _, checker = setup
        fomc_time = datetime(2026, 5, 8, 18, 0, tzinfo=UTC)
        store.upsert_events(
            [
                _ev(
                    title="FOMC Statement",
                    instrument="USD + US Indices + XAUUSD + DXY",
                    date=fomc_time,
                )
            ]
        )
        result = checker.is_restricted_at("AUDUSD", fomc_time)
        assert result.is_restricted is True

    def test_rba_cash_rate_blocks_audusd(self, setup) -> None:
        store, _, checker = setup
        rba_time = datetime(2026, 5, 5, 6, 30, tzinfo=UTC)
        store.upsert_events([_ev(title="Cash Rate", instrument="AUD", date=rba_time)])
        result = checker.is_restricted_at("AUDUSD", rba_time)
        assert result.is_restricted is True

    def test_cad_event_does_not_block_audusd(self, setup) -> None:
        """CAD-only event (BoC) should NOT restrict AUDUSD."""
        store, _, checker = setup
        boc_time = datetime(2026, 5, 8, 15, 45, tzinfo=UTC)
        store.upsert_events([_ev(title="Overnight Rate", instrument="CAD", date=boc_time)])
        result = checker.is_restricted_at("AUDUSD", boc_time)
        assert result.is_restricted is False
        assert result.matching_events == []

    def test_eur_event_does_not_block_audusd(self, setup) -> None:
        """EUR-only event (ECB) should NOT restrict AUDUSD."""
        store, _, checker = setup
        ecb_time = datetime(2026, 5, 8, 14, 15, tzinfo=UTC)
        store.upsert_events([_ev(title="Main Refinancing Rate", instrument="EUR", date=ecb_time)])
        result = checker.is_restricted_at("AUDUSD", ecb_time)
        assert result.is_restricted is False


# ---------- Time window edge cases ----------


class TestTimeWindow:
    def test_just_inside_lookback_is_restricted(self, setup) -> None:
        store, _, checker = setup
        ev_time = datetime(2026, 5, 8, 14, 30, tzinfo=UTC)
        store.upsert_events([_ev(title="NFP", instrument="USD", date=ev_time)])
        # 69 min before — within default 70-min lookback
        result = checker.is_restricted_at("AUDUSD", ev_time - timedelta(minutes=69))
        assert result.is_restricted is True

    def test_just_outside_lookback_not_restricted(self, setup) -> None:
        store, _, checker = setup
        ev_time = datetime(2026, 5, 8, 14, 30, tzinfo=UTC)
        store.upsert_events([_ev(title="NFP", instrument="USD", date=ev_time)])
        # 71 min before — outside default 70-min lookback
        result = checker.is_restricted_at("AUDUSD", ev_time - timedelta(minutes=71))
        assert result.is_restricted is False

    def test_just_inside_lookahead_is_restricted(self, setup) -> None:
        store, _, checker = setup
        ev_time = datetime(2026, 5, 8, 14, 30, tzinfo=UTC)
        store.upsert_events([_ev(title="NFP", instrument="USD", date=ev_time)])
        result = checker.is_restricted_at("AUDUSD", ev_time + timedelta(minutes=29))
        assert result.is_restricted is True

    def test_just_outside_lookahead_not_restricted(self, setup) -> None:
        store, _, checker = setup
        ev_time = datetime(2026, 5, 8, 14, 30, tzinfo=UTC)
        store.upsert_events([_ev(title="NFP", instrument="USD", date=ev_time)])
        result = checker.is_restricted_at("AUDUSD", ev_time + timedelta(minutes=31))
        assert result.is_restricted is False


# ---------- Crypto exclusion ----------


class TestCryptoExclusion:
    def test_btcusd_never_restricted_even_with_usd_event(self, setup) -> None:
        """Doctrine: crypto pairs are NEVER restricted by FTMO."""
        store, _, checker = setup
        nfp_time = datetime(2026, 5, 8, 14, 30, tzinfo=UTC)
        store.upsert_events(
            [
                _ev(
                    title="Non-Farm Employment Change",
                    instrument="USD + US Indices + XAUUSD + DXY",
                    date=nfp_time,
                )
            ]
        )
        result = checker.is_restricted_at("BTCUSD", nfp_time)
        assert result.is_restricted is False

    def test_ethusd_never_restricted(self, setup) -> None:
        store, _, checker = setup
        ev_time = datetime(2026, 5, 8, 14, 30, tzinfo=UTC)
        store.upsert_events([_ev(title="FOMC", instrument="USD", date=ev_time)])
        result = checker.is_restricted_at("ETHUSD", ev_time)
        assert result.is_restricted is False


# ---------- Restriction flag handling ----------


class TestRestrictionFlag:
    def test_non_restricted_event_does_not_block(self, setup) -> None:
        """An event with restriction=False should NOT block, even if
        instrument matches."""
        store, _, checker = setup
        ev_time = datetime(2026, 5, 8, 14, 30, tzinfo=UTC)
        store.upsert_events(
            [
                _ev(
                    title="Some Low Impact USD Event",
                    instrument="USD",
                    date=ev_time,
                    restriction=False,
                )
            ]
        )
        result = checker.is_restricted_at("AUDUSD", ev_time)
        assert result.is_restricted is False


# ---------- XAUUSD specific ----------


class TestXAUUSD:
    def test_nfp_blocks_xauusd_via_specific_match(self, setup) -> None:
        """XAUUSD is in 'USD + US Indices + XAUUSD + DXY' as exact match."""
        store, _, checker = setup
        nfp_time = datetime(2026, 5, 8, 14, 30, tzinfo=UTC)
        store.upsert_events(
            [
                _ev(
                    title="NFP",
                    instrument="USD + US Indices + XAUUSD + DXY",
                    date=nfp_time,
                )
            ]
        )
        result = checker.is_restricted_at("XAUUSD", nfp_time)
        assert result.is_restricted is True


# ---------- Feed freshness (audit H10) ----------


def test_stale_or_never_fetched_feed_fails_closed(setup) -> None:
    """An empty/stale calendar means "unknown", not "no news"."""
    store, catalog, _ = setup
    checker = RestrictionChecker(
        event_store=store,
        symbol_catalog=catalog,
        max_age=timedelta(minutes=15),
    )
    now = datetime.now(tz=UTC)
    result = checker.is_restricted_at("AUDUSD", now)
    assert result.is_restricted is True
    assert result.reason == "news_unavailable"


def test_fresh_unrelated_feed_allows_the_instrument(setup) -> None:
    store, catalog, _ = setup
    now = datetime.now(tz=UTC)
    store.upsert_events([_ev(title="RBA Rate", instrument="AUD", date=now - timedelta(days=3))])
    checker = RestrictionChecker(
        event_store=store,
        symbol_catalog=catalog,
        max_age=timedelta(minutes=15),
    )
    result = checker.is_restricted_at("EURUSD", now)
    assert result.is_restricted is False
    assert result.reason == ""


def test_max_age_none_keeps_legacy_behaviour(setup) -> None:
    store, catalog, _ = setup
    result = RestrictionChecker(event_store=store, symbol_catalog=catalog).is_restricted_at(
        "AUDUSD", datetime.now(tz=UTC)
    )
    assert result.is_restricted is False
