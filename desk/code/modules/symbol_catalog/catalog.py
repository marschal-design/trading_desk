"""Symbol + SymbolCatalog — in-memory + DB-backed lookup.

Loaded by every module that needs to resolve symbol names. Refreshed
from FTMO /symbols by SymbolCatalogModule (winglet) — but lookups are
always from local DB cache, never live API.

Restriction-string parsing (for news-importer):
  "USD + US Indices + XAUUSD + DXY" → split on " + " → match each token
  against:
    - Currency code (3-letter, present in any Forex symbol)
    - Specific symbol (exact match on cleanSymbol)
    - Asset group ("US Indices" → equities CFD with US prefix)
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime

from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from db.models.analytics import TradableSymbol

from .ftmo_client import FTMOSymbol

_log = logging.getLogger(__name__)


# Asset class buckets used by FTMO restriction strings
ASSET_GROUPS: dict[str, set[str]] = {
    # Group label → expected asset_class membership AND name prefix
    "US Indices": {"Equities CFD"},  # filtered further by name prefix below
    "Crude Oil": {"Cash CFD"},  # USOIL, UKOIL etc.
}

# Hardcoded symbol-prefix membership for known groups (FTMO calls them
# by group name in restriction strings). Kept here rather than DB because
# this is FTMO's grouping convention, not user data.
GROUP_SYMBOL_PREFIXES: dict[str, list[str]] = {
    "US Indices": ["US30", "US100", "US500", "USTECH", "USA"],
    "Crude Oil": ["USOIL", "UKOIL", "WTI", "BRENT"],
}


@dataclass(frozen=True)
class Symbol:
    """One tradable instrument."""

    canonical: str  # FTMO cleanSymbol e.g. "AUDUSD"
    display: str  # FTMO symbol e.g. "AUD/USD"
    asset_class: str
    name: str  # human-readable
    aliases: tuple[str, ...]  # parsed from FTMO aliases_raw
    digits: int
    broker_names: dict[str, str] = field(default_factory=dict)

    @property
    def is_forex(self) -> bool:
        return self.asset_class == "Forex"

    @property
    def is_crypto(self) -> bool:
        return self.asset_class == "Crypto CFD"

    @property
    def currencies(self) -> tuple[str, str] | None:
        """For Forex pairs return (base, quote) e.g. ('AUD', 'USD')."""
        if not self.is_forex:
            return None
        if len(self.canonical) != 6:
            return None
        return (self.canonical[:3], self.canonical[3:])

    def for_broker(self, broker_id: str) -> str:
        """Return broker-specific symbol name; fallback to canonical."""
        return self.broker_names.get(broker_id, self.canonical)


def _parse_aliases(raw: str) -> tuple[str, ...]:
    if not raw:
        return ()
    parts: list[str] = []
    for sep in (",", "|", "\n"):
        if sep in raw:
            parts.extend(p.strip() for p in raw.split(sep) if p.strip())
            break
    else:
        # No separator — treat as single alias
        if raw.strip():
            parts.append(raw.strip())
    return tuple(parts)


class SymbolCatalog:
    """DB-backed catalog. Reads tradable_symbols from analytics.db."""

    def __init__(self, engine: Engine) -> None:
        self.engine = engine
        self._cache: dict[str, Symbol] = {}
        self._loaded: bool = False

    # ---------- Loading ----------

    def load(self) -> None:
        """Load all symbols from DB into memory. Call after refresh."""
        with Session(self.engine) as s:
            rows = list(s.scalars(select(TradableSymbol)))
        self._cache = {r.clean_symbol: self._row_to_symbol(r) for r in rows}
        self._loaded = True
        _log.info("SymbolCatalog loaded %d symbols", len(self._cache))

    def upsert_from_ftmo(self, ftmo_symbols: list[FTMOSymbol]) -> int:
        """Persist FTMO catalog data. Returns # new+updated rows."""
        now = datetime.now(tz=UTC)
        n_changed = 0
        with Session(self.engine) as s:
            for fs in ftmo_symbols:
                row = s.scalars(
                    select(TradableSymbol).where(TradableSymbol.clean_symbol == fs.cleanSymbol)
                ).first()
                if row is None:
                    row = TradableSymbol(
                        clean_symbol=fs.cleanSymbol,
                        display_symbol=fs.symbol,
                        asset_class=fs.assetClass,
                        symbol_name=fs.symbolName,
                        aliases_raw=fs.aliases,
                        digits=fs.digits,
                        last_ftmo_refresh_at=now,
                    )
                    s.add(row)
                    n_changed += 1
                else:
                    # Update if anything changed
                    changed = False
                    if row.display_symbol != fs.symbol:
                        row.display_symbol = fs.symbol
                        changed = True
                    if row.asset_class != fs.assetClass:
                        row.asset_class = fs.assetClass
                        changed = True
                    if row.symbol_name != fs.symbolName:
                        row.symbol_name = fs.symbolName
                        changed = True
                    if row.aliases_raw != fs.aliases:
                        row.aliases_raw = fs.aliases
                        changed = True
                    if row.digits != fs.digits:
                        row.digits = fs.digits
                        changed = True
                    row.last_ftmo_refresh_at = now
                    if changed:
                        row.updated_at = now
                        n_changed += 1
            s.commit()
        # Invalidate in-memory cache
        self._loaded = False
        return n_changed

    def update_broker_name(self, *, canonical: str, broker_id: str, broker_name: str) -> bool:
        """Set broker-specific name for one symbol. Returns True if updated."""
        with Session(self.engine) as s:
            row = s.scalars(
                select(TradableSymbol).where(TradableSymbol.clean_symbol == canonical)
            ).first()
            if row is None:
                return False
            names = dict(row.broker_names_json or {})
            if names.get(broker_id) == broker_name:
                return False
            names[broker_id] = broker_name
            row.broker_names_json = names
            row.updated_at = datetime.now(tz=UTC)
            s.commit()
        self._loaded = False
        return True

    # ---------- Lookups ----------

    def _ensure_loaded(self) -> None:
        if not self._loaded:
            self.load()

    def get(self, canonical: str) -> Symbol | None:
        self._ensure_loaded()
        return self._cache.get(canonical)

    def all(self) -> list[Symbol]:
        self._ensure_loaded()
        return list(self._cache.values())

    def find_by_broker_name(self, broker_id: str, broker_symbol: str) -> Symbol | None:
        """Reverse lookup: given a broker-specific name, find canonical Symbol."""
        self._ensure_loaded()
        for sym in self._cache.values():
            if sym.broker_names.get(broker_id) == broker_symbol:
                return sym
            # Fallback: canonical might match if broker uses canonical naming
            if not sym.broker_names.get(broker_id) and sym.canonical == broker_symbol:
                return sym
        return None

    def match_restriction_string(self, restriction_str: str) -> list[Symbol]:
        """Parse a FTMO restriction string into matched Symbols.

        Examples:
          "USD" → all Forex pairs containing USD
          "AUD" → all Forex pairs containing AUD
          "USD + US Indices + XAUUSD + DXY"
            → USD pairs + US Indices Equities + XAUUSD + DXY
          "Crude Oil" → USOIL/UKOIL/etc.
        """
        self._ensure_loaded()
        result: dict[str, Symbol] = {}  # dedup by canonical
        for token in self._tokenize(restriction_str):
            for sym in self._match_token(token):
                result[sym.canonical] = sym
        return list(result.values())

    @staticmethod
    def _tokenize(s: str) -> list[str]:
        """Split on ' + ' with whitespace tolerance."""
        return [t.strip() for t in s.split("+") if t.strip()]

    def _match_token(self, token: str) -> list[Symbol]:
        # Strategy:
        # 1. Exact canonical match (XAUUSD, DXY)
        # 2. Currency code (3 letters) → all Forex pairs containing it
        # 3. Asset group ("US Indices", "Crude Oil") → prefix match in
        #    relevant asset_class
        matches: list[Symbol] = []

        # 1. Exact canonical
        sym = self.get(token)
        if sym is not None:
            matches.append(sym)
            return matches

        # Try uppercase canonical (sometimes restriction string differs in case)
        sym = self.get(token.upper())
        if sym is not None:
            matches.append(sym)
            return matches

        # 2. Currency code
        if len(token) == 3 and token.isupper():
            for s in self._cache.values():
                ccys = s.currencies
                if ccys and token in ccys:
                    matches.append(s)
            return matches

        # 3. Asset group
        if token in GROUP_SYMBOL_PREFIXES:
            prefixes = GROUP_SYMBOL_PREFIXES[token]
            for s in self._cache.values():
                for p in prefixes:
                    if s.canonical.startswith(p):
                        matches.append(s)
                        break
            return matches

        # No match — log for visibility
        _log.warning("Unknown restriction token %r — no symbols matched", token)
        return []

    # ---------- Internals ----------

    @staticmethod
    def _row_to_symbol(r: TradableSymbol) -> Symbol:
        return Symbol(
            canonical=r.clean_symbol,
            display=r.display_symbol,
            asset_class=r.asset_class,
            name=r.symbol_name,
            aliases=_parse_aliases(r.aliases_raw),
            digits=r.digits,
            broker_names=dict(r.broker_names_json or {}),
        )
