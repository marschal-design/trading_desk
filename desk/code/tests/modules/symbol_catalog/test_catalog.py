"""Unit tests for SymbolCatalog — restriction-string parsing + lookups.

Uses recorded FTMO catalog snapshot fixture (no live API in CI).
"""

from __future__ import annotations

import pytest

from db.factory import DBFactory
from modules.symbol_catalog.catalog import Symbol, SymbolCatalog
from modules.symbol_catalog.ftmo_client import FTMOSymbol

# ---------- Fixture: canned FTMO catalog representative subset ----------


CANNED_SYMBOLS = [
    # Forex pairs (covers AUD/USD/EUR/GBP/JPY/CAD/CHF/NZD)
    FTMOSymbol(
        symbol="AUD/USD",
        cleanSymbol="AUDUSD",
        assetClass="Forex",
        symbolName="Australian Dollar vs US Dollar",
        digits=5,
    ),
    FTMOSymbol(
        symbol="EUR/USD",
        cleanSymbol="EURUSD",
        assetClass="Forex",
        symbolName="Euro vs US Dollar",
        digits=5,
    ),
    FTMOSymbol(
        symbol="GBP/USD",
        cleanSymbol="GBPUSD",
        assetClass="Forex",
        symbolName="British Pound vs US Dollar",
        digits=5,
    ),
    FTMOSymbol(
        symbol="USD/JPY",
        cleanSymbol="USDJPY",
        assetClass="Forex",
        symbolName="US Dollar vs Japanese Yen",
        digits=3,
    ),
    FTMOSymbol(
        symbol="USD/CAD",
        cleanSymbol="USDCAD",
        assetClass="Forex",
        symbolName="US Dollar vs Canadian Dollar",
        digits=5,
    ),
    FTMOSymbol(
        symbol="AUD/CAD",
        cleanSymbol="AUDCAD",
        assetClass="Forex",
        symbolName="Australian Dollar vs Canadian Dollar",
        digits=5,
    ),
    # Metals CFD
    FTMOSymbol(
        symbol="XAU/USD",
        cleanSymbol="XAUUSD",
        assetClass="Metals CFD",
        symbolName="Gold vs US Dollar",
        digits=2,
    ),
    # Indices CFD
    FTMOSymbol(
        symbol="US30.cash",
        cleanSymbol="US30",
        assetClass="Equities CFD",
        symbolName="Dow Jones Industrial Average",
        digits=1,
    ),
    FTMOSymbol(
        symbol="US100.cash",
        cleanSymbol="US100",
        assetClass="Equities CFD",
        symbolName="Nasdaq 100",
        digits=1,
    ),
    FTMOSymbol(
        symbol="DXY.cash",
        cleanSymbol="DXY",
        assetClass="Cash CFD",
        symbolName="US Dollar Index",
        digits=2,
    ),
    # Cash CFD (oil)
    FTMOSymbol(
        symbol="USOIL.cash",
        cleanSymbol="USOIL",
        assetClass="Cash CFD",
        symbolName="WTI Crude Oil",
        digits=2,
    ),
    # Crypto CFD (FTMO never restricts these)
    FTMOSymbol(
        symbol="BTC/USD",
        cleanSymbol="BTCUSD",
        assetClass="Crypto CFD",
        symbolName="Bitcoin vs US Dollar",
        digits=2,
    ),
    FTMOSymbol(
        symbol="ETH/USD",
        cleanSymbol="ETHUSD",
        assetClass="Crypto CFD",
        symbolName="Ether vs US Dollar",
        digits=2,
    ),
]


@pytest.fixture
def catalog():
    factory = DBFactory()
    engine = factory.analytics_engine()
    cat = SymbolCatalog(engine)
    cat.upsert_from_ftmo(CANNED_SYMBOLS)
    cat.load()
    yield cat
    factory.dispose_all()


# ---------- Symbol class ----------


class TestSymbolDataclass:
    def test_forex_currencies(self) -> None:
        s = Symbol(
            canonical="AUDUSD",
            display="AUD/USD",
            asset_class="Forex",
            name="x",
            aliases=(),
            digits=5,
        )
        assert s.is_forex is True
        assert s.currencies == ("AUD", "USD")

    def test_crypto_no_currencies(self) -> None:
        s = Symbol(
            canonical="BTCUSDT",
            display="x",
            asset_class="Crypto CFD",
            name="x",
            aliases=(),
            digits=2,
        )
        assert s.is_forex is False
        assert s.is_crypto is True
        assert s.currencies is None

    def test_for_broker_fallback(self) -> None:
        s = Symbol(
            canonical="AUDUSD",
            display="x",
            asset_class="Forex",
            name="x",
            aliases=(),
            digits=5,
            broker_names={"ic_markets": "AUDUSD.r"},
        )
        assert s.for_broker("ic_markets") == "AUDUSD.r"
        assert s.for_broker("ftmo") == "AUDUSD"  # fallback to canonical


# ---------- Catalog: upsert + load ----------


class TestCatalogUpsert:
    def test_load_returns_all(self, catalog) -> None:
        all_syms = catalog.all()
        assert len(all_syms) == len(CANNED_SYMBOLS)

    def test_get_by_canonical(self, catalog) -> None:
        s = catalog.get("AUDUSD")
        assert s is not None
        assert s.display == "AUD/USD"
        assert s.is_forex is True

    def test_unknown_returns_none(self, catalog) -> None:
        assert catalog.get("NOTREAL") is None

    def test_idempotent_upsert(self, catalog) -> None:
        # Re-upserting same data should not duplicate
        catalog.upsert_from_ftmo(CANNED_SYMBOLS)
        catalog.load()
        assert len(catalog.all()) == len(CANNED_SYMBOLS)


# ---------- Broker name management ----------


class TestBrokerNames:
    def test_update_and_lookup(self, catalog) -> None:
        ok = catalog.update_broker_name(
            canonical="AUDUSD", broker_id="ic_markets", broker_name="AUDUSD"
        )
        assert ok is True
        catalog.load()
        s = catalog.get("AUDUSD")
        assert s.broker_names["ic_markets"] == "AUDUSD"

    def test_find_by_broker_name(self, catalog) -> None:
        catalog.update_broker_name(
            canonical="AUDUSD", broker_id="ic_markets", broker_name="AUDUSD.r"
        )
        catalog.load()
        s = catalog.find_by_broker_name("ic_markets", "AUDUSD.r")
        assert s is not None
        assert s.canonical == "AUDUSD"

    def test_find_by_broker_name_canonical_fallback(self, catalog) -> None:
        # No broker name set — but if broker uses canonical naming, finder
        # should still match (common case for IC Markets)
        s = catalog.find_by_broker_name("some_broker", "EURUSD")
        assert s is not None
        assert s.canonical == "EURUSD"


# ---------- Restriction-string parsing (the critical use case) ----------


class TestRestrictionMatcher:
    def test_single_currency_usd(self, catalog) -> None:
        matches = catalog.match_restriction_string("USD")
        # All Forex pairs containing USD
        canonicals = {s.canonical for s in matches}
        assert "AUDUSD" in canonicals
        assert "EURUSD" in canonicals
        assert "GBPUSD" in canonicals
        assert "USDJPY" in canonicals
        assert "USDCAD" in canonicals
        # AUDCAD does NOT contain USD
        assert "AUDCAD" not in canonicals
        # Crypto + non-Forex assets should NOT match plain "USD"
        assert "BTCUSD" not in canonicals
        assert "ETHUSD" not in canonicals
        assert "XAUUSD" not in canonicals

    def test_single_currency_aud(self, catalog) -> None:
        matches = catalog.match_restriction_string("AUD")
        canonicals = {s.canonical for s in matches}
        assert "AUDUSD" in canonicals
        assert "AUDCAD" in canonicals
        # Pairs without AUD shouldn't match
        assert "EURUSD" not in canonicals

    def test_specific_symbol_xauusd(self, catalog) -> None:
        matches = catalog.match_restriction_string("XAUUSD")
        assert len(matches) == 1
        assert matches[0].canonical == "XAUUSD"

    def test_specific_symbol_dxy(self, catalog) -> None:
        matches = catalog.match_restriction_string("DXY")
        assert len(matches) == 1
        assert matches[0].canonical == "DXY"

    def test_us_indices_group(self, catalog) -> None:
        matches = catalog.match_restriction_string("US Indices")
        canonicals = {s.canonical for s in matches}
        assert "US30" in canonicals
        assert "US100" in canonicals

    def test_crude_oil_group(self, catalog) -> None:
        matches = catalog.match_restriction_string("Crude Oil")
        canonicals = {s.canonical for s in matches}
        assert "USOIL" in canonicals

    def test_multi_token_real_ftmo_restriction(self, catalog) -> None:
        """The actual FTMO restriction string for NFP/FOMC."""
        matches = catalog.match_restriction_string("USD + US Indices + XAUUSD + DXY")
        canonicals = {s.canonical for s in matches}
        # USD-pairs
        assert "AUDUSD" in canonicals
        assert "EURUSD" in canonicals
        # US Indices
        assert "US30" in canonicals
        assert "US100" in canonicals
        # Specific symbols
        assert "XAUUSD" in canonicals
        assert "DXY" in canonicals
        # Crypto excluded
        assert "BTCUSD" not in canonicals

    def test_unknown_token_returns_empty(self, catalog) -> None:
        # Should log warning but not crash
        matches = catalog.match_restriction_string("NONSENSE")
        assert matches == []

    def test_multi_token_with_unknown_still_matches_known(self, catalog) -> None:
        matches = catalog.match_restriction_string("USD + NONSENSE + XAUUSD")
        canonicals = {s.canonical for s in matches}
        assert "AUDUSD" in canonicals  # USD matched
        assert "XAUUSD" in canonicals  # Specific matched
        # NONSENSE just gets skipped


# ---------- Edge cases ----------


class TestEdgeCases:
    def test_empty_restriction_string(self, catalog) -> None:
        assert catalog.match_restriction_string("") == []

    def test_whitespace_only(self, catalog) -> None:
        assert catalog.match_restriction_string("   ") == []

    def test_extra_whitespace_around_plus(self, catalog) -> None:
        # "USD  +  XAUUSD" — multiple spaces tolerable
        matches = catalog.match_restriction_string("USD  +  XAUUSD")
        canonicals = {s.canonical for s in matches}
        assert "AUDUSD" in canonicals
        assert "XAUUSD" in canonicals

    def test_dedup_when_token_overlaps(self, catalog) -> None:
        # "USD + AUDUSD" — AUDUSD matched twice (via USD currency + exact)
        matches = catalog.match_restriction_string("USD + AUDUSD")
        canonicals = [s.canonical for s in matches]
        # Should dedupe
        assert canonicals.count("AUDUSD") == 1
