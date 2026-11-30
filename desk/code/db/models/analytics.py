"""analytics.db schema. Doctrine DATABASE.md.

Tables:
  tradable_symbols         — FTMO catalog cache (symbol_catalog module)
  approved_strategies      — paper-trader registry (Phase 4)
  account_state_snapshots  — high-frequency account poll history (Phase 4)
  daily_account_summary    — daily rollover roll-up (Phase 4)

Equity curve rendering reads from `account_state_snapshots` directly;
no separate `equity_snapshots` table for MVP (YAGNI — add if perf demands).
"""

from __future__ import annotations

from datetime import UTC, datetime
from datetime import date as date_cls

from sqlalchemy import JSON, Date, DateTime, Float, Index, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from db.base import AnalyticsBase
from db.types import UsdMicros


def _utc_now() -> datetime:
    return datetime.now(tz=UTC)


class TradableSymbol(AnalyticsBase):
    """One row from FTMO /symbols catalog. Refreshed periodically.

    `broker_names_json` accumulates broker-specific symbol naming as
    discovered via terminal-manager at runtime (e.g. IC Markets may
    use "AUDUSD" while another broker uses "AUDUSD.r"). Default empty.
    """

    __tablename__ = "tradable_symbols"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)

    # FTMO canonical
    clean_symbol: Mapped[str] = mapped_column(String(32), nullable=False, unique=True)
    display_symbol: Mapped[str] = mapped_column(String(32), nullable=False)
    asset_class: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    symbol_name: Mapped[str] = mapped_column(String(128), nullable=False)
    aliases_raw: Mapped[str] = mapped_column(String(256), nullable=False, default="")
    digits: Mapped[int] = mapped_column(Integer, nullable=False, default=5)

    # Per-broker name resolution (filled at runtime)
    # Schema: {"ic_markets": "AUDUSD", "ftmo": "AUDUSD"}
    broker_names_json: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)

    # Audit + freshness
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utc_now
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utc_now
    )
    last_ftmo_refresh_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    __table_args__ = (Index("ix_tradable_asset_class_clean", "asset_class", "clean_symbol"),)


class ApprovedStrategy(AnalyticsBase):
    """Registry of strategies that passed research + backtest gates and
    are eligible for paper-trader continuous mode + demo/live promotion.

    `current_assignment_json` schema: {"account_id": "...", "instance_id": "...", "mode": "paper|demo|live"}
    or None when unassigned (paper-trader auto-spawns in that case).
    """

    __tablename__ = "approved_strategies"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    strategy_id: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    version_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    approval_date: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    approver: Mapped[str] = mapped_column(String(64), nullable=False, default="operator")
    gates_passed_json: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    current_assignment_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    notes: Mapped[str] = mapped_column(String(512), nullable=False, default="")


class AccountStateSnapshot(AnalyticsBase):
    """Point-in-time snapshot of account financial state. Written every
    poll_interval_s (default 10s) by AccountStateProvider + on key events
    (trade open/close, news event, crisis trigger).

    `risk_at_entry_usd` is locked at trade-open time in `journals.trades`;
    this table never recomputes it. `open_positions_json` is denormalized
    for fast read of "what was open at moment T" without JOIN to positions.
    """

    __tablename__ = "account_state_snapshots"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_id: Mapped[str] = mapped_column(String(64), nullable=False)
    ts_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    # Raw from MT5 account_info
    balance: Mapped[float] = mapped_column(UsdMicros(), nullable=False)
    equity: Mapped[float] = mapped_column(UsdMicros(), nullable=False)
    margin: Mapped[float] = mapped_column(UsdMicros(), nullable=False, default=0.0)
    free_margin: Mapped[float] = mapped_column(UsdMicros(), nullable=False, default=0.0)
    margin_level_pct: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)

    # Derived
    floating_pnl_usd: Mapped[float] = mapped_column(UsdMicros(), nullable=False, default=0.0)
    open_positions_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    open_positions_json: Mapped[list] = mapped_column(JSON, nullable=False, default=list)

    # Reference points (carried from last rollover / peak tracking)
    day_start_balance: Mapped[float] = mapped_column(UsdMicros(), nullable=False)
    day_start_equity: Mapped[float] = mapped_column(UsdMicros(), nullable=False)
    peak_equity_today: Mapped[float] = mapped_column(UsdMicros(), nullable=False)
    peak_equity_all_time: Mapped[float] = mapped_column(UsdMicros(), nullable=False)

    # Derived DD percentages (computed; stored for fast read)
    dd_today_pct: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    dd_total_pct: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)

    # Snapshot trigger source for debug
    trigger: Mapped[str] = mapped_column(String(32), nullable=False, default="poll")
    # poll | trade_open | trade_close | news_event | crisis | manual

    __table_args__ = (Index("ix_account_snapshot_acct_ts", "account_id", "ts_utc"),)


class DailyAccountSummary(AnalyticsBase):
    """One row per (account_id, date) — written at 00:00 UTC rollover.
    Source data for daily P&L review + FTMO min-trading-days compliance.
    """

    __tablename__ = "daily_account_summary"

    account_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    date: Mapped[date_cls] = mapped_column(Date, primary_key=True)
    opening_balance: Mapped[float] = mapped_column(UsdMicros(), nullable=False)
    closing_balance: Mapped[float] = mapped_column(UsdMicros(), nullable=False)
    high_water_mark: Mapped[float] = mapped_column(UsdMicros(), nullable=False)
    low_water_mark: Mapped[float] = mapped_column(UsdMicros(), nullable=False)
    max_drawdown_today_pct: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    trades_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    realized_pnl_usd: Mapped[float] = mapped_column(UsdMicros(), nullable=False, default=0.0)
    total_volume_lots: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utc_now
    )


class AuditFinding(AnalyticsBase):
    """Generic finding row written by any auditor-style module.

    Used by `claude-cli-admin` (Phase 5 step 3) and `strategy-grouping`
    (Phase 5 step 2). `source_module` discriminates writers; consumers
    filter by category or subject to see relevant findings.

    Lifecycle:
      status='open' (newly written)
        → 'acknowledged' (user saw it, deferred)
        → 'resolved' (root cause fixed)
        OR 'dismissed' (false positive)
    """

    __tablename__ = "audit_findings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ts_utc: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utc_now, index=True
    )
    source_module: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    # claude-cli-admin | strategy-grouping | future modules
    severity: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    # info | warn | critical
    category: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    # hash_chain_break | magic_conflict | override_drift | stale_account |
    # assignment_inconsistency | crisis_flag_stale | same_instrument_concentration |
    # dd_budget_exceeded | etc.
    subject_type: Mapped[str] = mapped_column(String(32), nullable=False)
    # account | instance | strategy | trade | platform
    subject_id: Mapped[str] = mapped_column(String(128), nullable=False)
    message: Mapped[str] = mapped_column(String(512), nullable=False)
    context_json: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)

    status: Mapped[str] = mapped_column(String(16), nullable=False, default="open", index=True)
    # open | acknowledged | resolved | dismissed
    acknowledged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    acknowledged_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    resolution_note: Mapped[str] = mapped_column(String(512), nullable=False, default="")

    __table_args__ = (
        Index("ix_findings_source_status", "source_module", "status"),
        Index("ix_findings_subject", "subject_type", "subject_id"),
    )


class NewsDispatchEvent(AnalyticsBase):
    """Audit row for each news.event_imminent dispatch + the actions taken.

    Phase 7+ (P1) — one row per (event_id, instance_id) so we can
    reconstruct WHO got auto-closed at WHEN for WHICH event. FTMO compliance
    trail.
    """

    __tablename__ = "news_dispatch_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    event_name: Mapped[str] = mapped_column(String(256), nullable=False)
    impact: Mapped[str] = mapped_column(String(16), nullable=False)
    currencies_csv: Mapped[str] = mapped_column(String(64), nullable=False)
    scheduled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    restriction_window_start: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    restriction_window_end: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )

    # Per-target audit record. NULL instance_id = winglet-level dispatch
    # (e.g. paper-trader scanned positions but no specific instance owned them).
    instance_id: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    account_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    action_taken: Mapped[str] = mapped_column(String(64), nullable=False)
    # action_taken values:
    #   "force_close_position" — open position auto-closed by paper-trader/broker
    #   "cancel_pending_order" — pending limit/stop order cancelled
    #   "dispatch_on_news_event" — orchestrator pushed NewsEvent to strategy
    #   "no_action" — instance is on affected account but had no exposure
    details_json: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    dispatched_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utc_now
    )

    __table_args__ = (
        Index("ix_news_dispatch_event_instance", "event_id", "instance_id"),
        Index("ix_news_dispatch_dispatched_at", "dispatched_at"),
    )


class QuoteAggregate(AnalyticsBase):
    """Per-minute roll-up of quote stream events for an instrument.

    Phase 7+ (P2 + quote-importer 7d). One row per (instrument, minute_utc).
    Tick-level quotes are NOT persisted — only per-minute summaries — to keep
    storage bounded (60 rows/hour/instrument is sustainable indefinitely).

    Aggregates are computed by quote-importer from the in-memory tick stream
    + flushed at minute boundary. If no tick arrived in a given minute, no
    row is written (sparse storage).
    """

    __tablename__ = "quote_aggregates"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    instrument: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    minute_utc: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, index=True
    )
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    # "synth" | "mt5_<account_id>" | ...

    open_bid: Mapped[float] = mapped_column(Float, nullable=False)
    open_ask: Mapped[float] = mapped_column(Float, nullable=False)
    # Spread stats — mean / max / min over the minute's ticks
    avg_spread: Mapped[float] = mapped_column(Float, nullable=False)
    max_spread: Mapped[float] = mapped_column(Float, nullable=False)
    min_spread: Mapped[float] = mapped_column(Float, nullable=False)
    sample_count: Mapped[int] = mapped_column(Integer, nullable=False)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utc_now
    )

    __table_args__ = (Index("ix_quote_agg_instrument_minute", "instrument", "minute_utc"),)


class SpreadRejection(AnalyticsBase):
    """One row per RejectedSignal where reason='spread_too_wide' or
    'quote_stale'. Used for spread monitoring + rejection rate analysis.

    Phase 7+ (P2). 🚧 Writes deferred to Phase 8 BrokerBridge — for sub-7e
    the audit trail flows via `logs.audit` topic (hash-chained in
    logs.db.audit_log_entries) which carries the same event-shape data.
    The dedicated table is prep for fast aggregate queries (spread
    rejection rate per instrument over 24h, etc.) which will land
    consistently with margin_rejections when broker-bridge writes all
    rejection types via a single helper. Until then the table stays
    empty; queries for spread rejection history should read logs.db.
    """

    __tablename__ = "spread_rejections"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    instance_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    instrument: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    reason: Mapped[str] = mapped_column(String(32), nullable=False)
    # "spread_too_wide" | "quote_stale"
    spread_observed: Mapped[float | None] = mapped_column(Float, nullable=True)
    max_acceptable: Mapped[float | None] = mapped_column(Float, nullable=True)
    quote_age_seconds: Mapped[float | None] = mapped_column(Float, nullable=True)
    ts_utc: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utc_now, index=True
    )


class MarginRejection(AnalyticsBase):
    """One row per RejectedSignal where reason='insufficient_margin'.

    Phase 7+ (P7) — written by broker-bridge at fill time on demo/live
    accounts. Paper accounts skip margin checks. This table is prep for
    Phase 8 broker bridge.
    """

    __tablename__ = "margin_rejections"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    instance_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    account_id: Mapped[str] = mapped_column(String(64), nullable=False)
    instrument: Mapped[str] = mapped_column(String(32), nullable=False)
    lots: Mapped[float] = mapped_column(Float, nullable=False)
    margin_required_usd: Mapped[float] = mapped_column(UsdMicros(), nullable=False)
    free_margin_usd: Mapped[float] = mapped_column(UsdMicros(), nullable=False)
    leverage: Mapped[float] = mapped_column(Float, nullable=False)
    ts_utc: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utc_now, index=True
    )
