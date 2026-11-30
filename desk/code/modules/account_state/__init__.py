"""account-state-provider — high-frequency account snapshot polling.

Addresses gap from prior projects where PnL / RR / % change / history
couldn't be reconstructed reliably (see Phase 4 kickoff 2026-05-11).

Architecture (per kickoff decision):
  - Shares MT5 process with candle-importer per broker (1 connection per
    broker type). Account-state-provider takes an AccountHandle (read
    methods only) and polls it.
  - poll_interval_s default 10s + event-triggered snapshots
    (trade open/close, news event, crisis)
  - Locked-at-entry invariant: position risk_at_entry_usd READ from
    journals.db.trades, never recomputed from current SL distance.
  - Daily rollover at 00:00 UTC → writes DailyAccountSummary row,
    resets day-scoped reference points, preserves all-time peak.

Bus publish on `account.state.<account_id>` is wired by a separate
adapter (Phase 4 step 5+ when BusOrchestrator lands).
"""

from .computed import (
    ReferenceState,
    apply_snapshot_to_reference,
    compute_dd_pct,
)
from .models import AccountSnapshot, PositionSnapshot, snapshot_from_payload
from .persister import AccountStateWriter
from .provider import AccountStateProvider

__all__ = [
    "AccountSnapshot",
    "AccountStateProvider",
    "AccountStateWriter",
    "PositionSnapshot",
    "ReferenceState",
    "apply_snapshot_to_reference",
    "compute_dd_pct",
    "snapshot_from_payload",
]
