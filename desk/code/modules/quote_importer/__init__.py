"""quote-importer — real-time bid/ask quote stream per instrument.

Phase 7+ (sub-phase 7d). Publishes `quote.<instrument>` topic with bid/ask/
spread payloads. Strategies access spread indirectly via BusAccountHandle
gate check (P2 spread-too-wide rejection, lands in 7e).

Per account_type semantics:
  - paper: synthesize 1 tick per candle close from cost_model
  - demo/live: MT5 SymbolInfoTick polled @ ~10Hz (deferred to Phase 8
    when live broker bridge is built)

This module owns the per-minute aggregation roll-up into
`analytics.db.quote_aggregates` for spread monitoring + UI display.
"""

from __future__ import annotations

from .models import Quote
from .winglet import QuoteImporterWinglet

__all__ = ["Quote", "QuoteImporterWinglet"]
