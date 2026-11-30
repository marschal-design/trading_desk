"""Restriction check — given (instrument, time), is trading restricted?

Doctrine: 70 min before / 30 min after restricted event = no-trade
window. These defaults match Stijn's old paper-trading economic_calendar
behavior with extra safety margin over FTMO's official 2 min.

Algorithm:
  1. Pull all RESTRICTED events in [time - 70min, time + 30min]
  2. For each event, parse instrument_raw via SymbolCatalog matcher
  3. If our instrument's canonical name is in matched set → restricted

Crypto exclusion is handled by SymbolCatalog (currency code matches
exclude crypto pairs because asset_class != Forex).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from db.models.logs import EconomicEvent
from modules.symbol_catalog.catalog import SymbolCatalog

from .event_store import EventStore

DEFAULT_LOOKBACK = timedelta(minutes=70)
DEFAULT_LOOKAHEAD = timedelta(minutes=30)
DEFAULT_MAX_FEED_AGE = timedelta(minutes=15)


@dataclass(frozen=True)
class RestrictionResult:
    is_restricted: bool
    matching_events: list[EconomicEvent]  # events that triggered the restriction
    instrument_canonical: str
    when: datetime
    reason: str = ""  # "" | news_unavailable — why the answer was forced


class RestrictionChecker:
    """Combine EventStore + SymbolCatalog to answer 'is X restricted at T?'.

    The two collaborators come in via constructor → easy to test with
    in-memory DB + canned catalog.

    `max_age` makes the answer fail CLOSED when the calendar feed is stale: an
    empty/stale cache is indistinguishable from "no news", so trading it as
    unrestricted is exactly wrong (audit H10). Pass None to disable (replay/tests).
    """

    def __init__(
        self,
        *,
        event_store: EventStore,
        symbol_catalog: SymbolCatalog,
        lookback: timedelta = DEFAULT_LOOKBACK,
        lookahead: timedelta = DEFAULT_LOOKAHEAD,
        max_age: timedelta | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.event_store = event_store
        self.symbol_catalog = symbol_catalog
        self.lookback = lookback
        self.lookahead = lookahead
        self.max_age = max_age
        self._clock = clock or (lambda: datetime.now(tz=UTC))

    def is_restricted_at(self, instrument_canonical: str, when: datetime) -> RestrictionResult:
        """Returns RestrictionResult with list of matching events.

        Restriction window per event: [event_time - lookback, event_time + lookahead].
        We're restricted iff ANY restricted event has a window covering `when`
        AND matches the instrument.

        Equivalently: query for events whose timestamp E satisfies
        `when - lookahead <= E <= when + lookback` (mirror of the window).
        """
        # Crypto pairs are NEVER restricted by FTMO — short-circuit
        sym = self.symbol_catalog.get(instrument_canonical)
        if sym is not None and sym.is_crypto:
            return RestrictionResult(
                is_restricted=False,
                matching_events=[],
                instrument_canonical=instrument_canonical,
                when=when,
            )

        # Fail closed when the feed is stale/never fetched: "no events" then means
        # "we do not know", not "nothing scheduled".
        if self.max_age is not None:
            latest = self.event_store.latest_fetch_time()
            now = self._clock()
            if now.tzinfo is None:
                now = now.replace(tzinfo=UTC)
            if latest is None or (now - latest) > self.max_age:
                return RestrictionResult(
                    is_restricted=True,
                    matching_events=[],
                    instrument_canonical=instrument_canonical,
                    when=when,
                    reason="news_unavailable",
                )

        # Mirror window: events whose restriction span covers `when`
        candidates = self.event_store.get_events_in_window(
            start=when - self.lookahead,
            end=when + self.lookback,
            restricted_only=True,
        )

        # Filter to only events affecting THIS instrument
        matching: list[EconomicEvent] = []
        for ev in candidates:
            matched_symbols = self.symbol_catalog.match_restriction_string(ev.instrument_raw)
            for ms in matched_symbols:
                if ms.canonical == instrument_canonical:
                    matching.append(ev)
                    break

        return RestrictionResult(
            is_restricted=bool(matching),
            matching_events=matching,
            instrument_canonical=instrument_canonical,
            when=when,
        )
