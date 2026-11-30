"""logs.db schema — events stream + audit_log chain + economic events.

Doctrine LOGDESIGN.md + §13.3.
"""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import JSON, Boolean, DateTime, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from db.base import LogsBase


def _utc_now() -> datetime:
    return datetime.now(tz=UTC)


class LogEvent(LogsBase):
    """A single log event row. INFO/WARN/CRITICAL severities all here.

    Per LOGDESIGN.md retention tiers:
    - 0-90d: hot raw events (this table)
    - 90-365d: aggregated daily summaries (separate table — Phase 1+ scope)
    - >365d: archived to JSONL.gz on disk (separate from DB)

    Heartbeat events (winglet.<name>.heartbeat) are written here only
    on state transitions per Approach B optimization (LOGDESIGN.md). For
    Phase 1 MVP we write every heartbeat; optimization comes in iteration.
    """

    __tablename__ = "events"

    event_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ts_utc: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=_utc_now,
        index=True,
    )
    severity: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    source: Mapped[str] = mapped_column(String(64), nullable=False, index=True)  # winglet name
    event_type: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    payload_json: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)

    # Denormalized for fast filtering (doctrine LOGDESIGN.md)
    strategy_name: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    account_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    correlation_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)

    __table_args__ = (
        # Composite index for time-range filter on a strategy
        Index("ix_events_strategy_ts", "strategy_name", "ts_utc"),
        # Composite for account + severity (e.g. "all CRITICAL on demo3")
        Index("ix_events_account_severity_ts", "account_id", "severity", "ts_utc"),
    )


class AuditLogEntry(LogsBase):
    """Hash-chained audit entry. Doctrine §13.3.

    Every safety-relevant event lives here. Forever-retention on live
    accounts; 5y on demo (per doctrine §13.8). NEVER trimmed (per §13).

    The chain is enforced at write time by the logging-module: each new
    row's `prev_hash` must match the canonical hash of the previous row.
    `verify_chain()` (audit.hash_chain) walks the chain to detect tampering.
    """

    __tablename__ = "audit_log"

    audit_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ts_utc: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=_utc_now,
        index=True,
    )
    action_category: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    action_type: Mapped[str] = mapped_column(String(64), nullable=False)
    severity: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    actor: Mapped[str] = mapped_column(String(32), nullable=False)
    target: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    correlation_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    account_type: Mapped[str | None] = mapped_column(String(16), nullable=True, index=True)

    context_json: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)

    # Hash-chain linkage. The genesis row uses GENESIS_PREV_HASH (64 zeros).
    # Each subsequent row's prev_hash = SHA256(canonical_json(previous row payload)).
    prev_hash: Mapped[str] = mapped_column(String(64), nullable=False)

    __table_args__ = (
        Index("ix_audit_correlation_ts", "correlation_id", "ts_utc"),
        Index("ix_audit_target_ts", "target", "ts_utc"),
    )


class EconomicEvent(LogsBase):
    """One row per scheduled news event from FTMO /economic-calendar.

    Persistent cache so platform queries don't need to hit FTMO API on
    every check. Refreshed periodically by news_importer poller (default
    every 5 minutes).

    Dedup by (ts_utc, title, instrument_raw). FTMO occasionally updates
    the same event (e.g. forecast/actual fields populate after release);
    upsert behavior preserves the latest values.
    """

    __tablename__ = "economic_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)

    # Event identity (FTMO-sourced)
    ts_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    title: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    instrument_raw: Mapped[str] = mapped_column(String(128), nullable=False)

    # FTMO classification
    impact: Mapped[str] = mapped_column(String(16), nullable=False)  # low/medium/high/holiday
    restriction: Mapped[bool] = mapped_column(Boolean, nullable=False, index=True)
    event_type: Mapped[str] = mapped_column(String(16), nullable=False, default="normal")

    # Optional values (pre/post release)
    forecast: Mapped[str | None] = mapped_column(String(64), nullable=True)
    previous: Mapped[str | None] = mapped_column(String(64), nullable=True)
    actual: Mapped[str | None] = mapped_column(String(64), nullable=True)

    # Source tracking
    source: Mapped[str] = mapped_column(String(32), nullable=False, default="ftmo")
    fetched_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(tz=UTC),
    )

    __table_args__ = (
        UniqueConstraint("ts_utc", "title", "instrument_raw", name="uq_event_dedup"),
        Index("ix_event_restriction_ts", "restriction", "ts_utc"),
    )
