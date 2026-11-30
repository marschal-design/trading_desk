"""AccountStateProvider data models.

In-memory snapshot shape — the DB row mirror is `analytics.db.AccountStateSnapshot`.
We keep these as plain dataclasses (not Pydantic) for speed: the provider
takes O(10) snapshots per minute and JSON-encodes them for bus publish.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime


@dataclass(frozen=True)
class PositionSnapshot:
    """One open position with locked-at-entry economics.

    `risk_at_entry_usd` is READ from journals.db.trades (locked when the
    trade was opened); never recomputed from current SL distance. If a
    matching trade row is not found (orphan broker position), the provider
    logs a WARNING and best-effort computes from current SL distance.
    """

    ticket: int
    trade_id: str | None
    instrument: str
    direction: str  # long / short
    lots: float
    entry_price: float
    current_price: float
    stop_price: float
    target_price: float
    # Locked at entry — invariant
    risk_at_entry_usd: float
    target_at_entry_usd: float
    rr_at_entry: float
    # Live-computed
    unrealized_pnl_usd: float
    current_r: float
    pct_to_tp: float
    pct_to_sl: float
    opened_at: datetime
    # True when the journals.trades lookup failed (broker-side orphan)
    is_orphan: bool = False


@dataclass(frozen=True)
class AccountSnapshot:
    """Point-in-time account financial state with derived DD metrics."""

    account_id: str
    ts_utc: datetime
    # Raw from MT5 account_info
    balance: float
    equity: float
    margin: float
    free_margin: float
    margin_level_pct: float
    # Derived
    floating_pnl_usd: float
    open_positions: list[PositionSnapshot] = field(default_factory=list)
    # Reference points
    day_start_balance: float = 0.0
    day_start_equity: float = 0.0
    peak_equity_today: float = 0.0
    peak_equity_all_time: float = 0.0
    # Phase 10 (#10): static total-DD anchor (account's nominal start balance). The
    # gate uses this when the profile's total_dd_anchor="initial_balance".
    initial_balance: float = 0.0
    # Derived DD %
    dd_today_pct: float = 0.0
    dd_total_pct: float = 0.0
    # Provenance
    trigger: str = "poll"
    # poll | trade_open | trade_close | news_event | crisis | manual | boot

    @property
    def open_positions_count(self) -> int:
        return len(self.open_positions)


def snapshot_from_payload(payload: dict) -> AccountSnapshot:
    """Rehydrate an AccountSnapshot from a bus `account.state.<id>` payload —
    the inverse of `winglet._snapshot_to_payload`.

    Raises KeyError/ValueError on a malformed payload; callers consuming live
    bus traffic should catch + log (the gate winglet + the persister both do).
    Optional fields default to 0.0 / empty so an older publisher stays readable.
    """
    ts_utc = datetime.fromisoformat(payload["ts_utc"])
    if ts_utc.tzinfo is None:
        ts_utc = ts_utc.replace(tzinfo=UTC)

    positions: list[PositionSnapshot] = []
    for p in payload.get("open_positions", []) or []:
        opened_at = p.get("opened_at")
        if isinstance(opened_at, str):
            opened_at = datetime.fromisoformat(opened_at)
            if opened_at.tzinfo is None:
                opened_at = opened_at.replace(tzinfo=UTC)
        positions.append(
            PositionSnapshot(
                ticket=p["ticket"],
                trade_id=p.get("trade_id"),
                instrument=p["instrument"],
                direction=p["direction"],
                lots=p["lots"],
                entry_price=p["entry_price"],
                current_price=p["current_price"],
                stop_price=p["stop_price"],
                target_price=p["target_price"],
                risk_at_entry_usd=p["risk_at_entry_usd"],
                target_at_entry_usd=p["target_at_entry_usd"],
                rr_at_entry=p["rr_at_entry"],
                unrealized_pnl_usd=p["unrealized_pnl_usd"],
                current_r=p["current_r"],
                pct_to_tp=p["pct_to_tp"],
                pct_to_sl=p["pct_to_sl"],
                opened_at=opened_at,
                is_orphan=p.get("is_orphan", False),
            )
        )

    return AccountSnapshot(
        account_id=payload["account_id"],
        ts_utc=ts_utc,
        balance=payload["balance"],
        equity=payload["equity"],
        margin=payload.get("margin", 0.0),
        free_margin=payload.get("free_margin", 0.0),
        margin_level_pct=payload.get("margin_level_pct", 0.0),
        floating_pnl_usd=payload.get("floating_pnl_usd", 0.0),
        open_positions=positions,
        day_start_balance=payload.get("day_start_balance", 0.0),
        day_start_equity=payload.get("day_start_equity", 0.0),
        peak_equity_today=payload.get("peak_equity_today", 0.0),
        peak_equity_all_time=payload.get("peak_equity_all_time", 0.0),
        initial_balance=payload.get("initial_balance", 0.0),
        dd_today_pct=payload.get("dd_today_pct", 0.0),
        dd_total_pct=payload.get("dd_total_pct", 0.0),
        trigger=payload.get("trigger", "poll"),
    )
