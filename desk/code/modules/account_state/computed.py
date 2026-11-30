"""Derived metric helpers for AccountStateProvider.

Reference-state tracking is mutable across polls; everything else is pure.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from datetime import date as date_cls


@dataclass
class ReferenceState:
    """Per-account reference points carried between polls.

    Boot recovery: load from latest snapshot row in DB (see provider).
    """

    account_id: str
    current_utc_date: date_cls
    day_start_balance: float
    day_start_equity: float
    peak_equity_today: float
    peak_equity_all_time: float
    # Phase 10 (#10): the account's nominal starting balance — a STATIC anchor for
    # total-DD when the compliance profile uses total_dd_anchor="initial_balance"
    # (FTMO-classic overall-loss floor). Seeded at first init, never changes.
    initial_balance: float = 0.0


def apply_snapshot_to_reference(
    ref: ReferenceState, balance: float, equity: float, ts_utc: datetime
) -> tuple[ReferenceState, bool]:
    """Advance reference state with this poll's balance/equity. Returns
    (new_reference, rolled_over) where rolled_over=True iff UTC date
    changed since last poll (caller writes DailyAccountSummary row).
    """
    if ts_utc.tzinfo is None:
        ts_utc = ts_utc.replace(tzinfo=UTC)
    today = ts_utc.astimezone(UTC).date()
    rolled = today != ref.current_utc_date

    if rolled:
        # Carry all-time peak; reset day-scoped points.
        new_ref = ReferenceState(
            account_id=ref.account_id,
            current_utc_date=today,
            day_start_balance=balance,
            day_start_equity=equity,
            peak_equity_today=equity,  # start fresh
            peak_equity_all_time=max(ref.peak_equity_all_time, equity),
            initial_balance=ref.initial_balance,  # static anchor — carried forever
        )
    else:
        new_ref = ReferenceState(
            account_id=ref.account_id,
            current_utc_date=ref.current_utc_date,
            day_start_balance=ref.day_start_balance,
            day_start_equity=ref.day_start_equity,
            peak_equity_today=max(ref.peak_equity_today, equity),
            peak_equity_all_time=max(ref.peak_equity_all_time, equity),
            initial_balance=ref.initial_balance,
        )
    return new_ref, rolled


def compute_dd_pct(peak_equity: float, current_equity: float) -> float:
    """Drawdown % from peak. Returns 0.0 if no drawdown (current >= peak)
    or if peak is 0 (avoid div-by-zero on fresh account).
    """
    if peak_equity <= 0:
        return 0.0
    if current_equity >= peak_equity:
        return 0.0
    return (peak_equity - current_equity) / peak_equity * 100.0


def compute_position_r(
    *,
    direction: str,
    entry_price: float,
    current_price: float,
    risk_at_entry_usd: float,
    unrealized_pnl_usd: float,
) -> float:
    """Current R = unrealized_pnl / risk_at_entry. The risk denominator
    is LOCKED at entry — caller must not pass a recomputed value.

    Returns 0.0 if risk_at_entry is 0/negative (degenerate case).
    """
    if risk_at_entry_usd <= 0:
        return 0.0
    return unrealized_pnl_usd / risk_at_entry_usd


def compute_pct_to_tp(
    *, direction: str, entry_price: float, current_price: float, target_price: float
) -> float:
    """Progress toward TP as fraction of (target - entry) distance.
    1.0 = at TP, >1.0 = past TP (broker hadn't closed yet), <0 = wrong side.
    """
    span = target_price - entry_price if direction == "long" else entry_price - target_price
    if span <= 0:
        return 0.0
    moved = current_price - entry_price if direction == "long" else entry_price - current_price
    return moved / span


def compute_pct_to_sl(
    *, direction: str, entry_price: float, current_price: float, stop_price: float
) -> float:
    """Progress toward SL as fraction of (entry - stop) distance.
    1.0 = at SL, >1.0 = past SL, <0 = on profit side."""
    span = entry_price - stop_price if direction == "long" else stop_price - entry_price
    if span <= 0:
        return 0.0
    moved = entry_price - current_price if direction == "long" else current_price - entry_price
    return moved / span
