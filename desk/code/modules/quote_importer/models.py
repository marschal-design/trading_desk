"""Quote data model — bid/ask/spread at a point in time."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True)
class Quote:
    """One bid/ask quote for an instrument at a specific time.

    **Producer-side type only**. The QuoteImporterWinglet uses this to build
    quotes from candle data (synth) or MT5 ticks (live — Phase 8+); the
    winglet converts to a plain dict via `_quote_to_payload()` before
    publishing on the bus.

    Consumers (PaperTraderWinglet, BusAccountHandle) receive dict payloads
    and access keys directly (`payload["bid"]`, `payload["spread_pips"]`).
    They do NOT reconstruct a Quote object — this keeps consumer code free
    of an import dependency on this module.

    If consumer-side type safety becomes valuable, add a
    `Quote.from_payload(dict) -> Quote` classmethod here (deferred —
    currently no consumer needs it).

    Source field discriminates between synthetic (paper) and broker (live)
    quotes. Production quotes can have multiple sources per instrument when
    multi-broker; subscribers filter by source if needed.
    """

    instrument: str
    bid: float
    ask: float
    spread: float  # ask - bid (price units, same precision as bid/ask)
    spread_pips: float  # spread expressed in pips for the instrument
    timestamp: datetime  # UTC
    source: str  # "synth" | "mt5_<account_id>" | "binance_ws" | ...
