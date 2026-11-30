"""cache.db schema — derived / regenerable data with TTL.

Per doctrine DATABASE.md: cache.db is the "expire-able" tier. Rows have
explicit TTL (`expires_at` column) and consumers MUST check before
trusting. A background sweep can be added later to evict expired rows —
for v1 we just write + filter on read.
"""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import JSON, DateTime, Float, Index, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from db.base import CacheBase


def _utc_now() -> datetime:
    return datetime.now(tz=UTC)


class ClaudeConsultCache(CacheBase):
    """Cached Claude consult decisions to avoid re-running identical setups.

    Phase 7+ (P5). Cache key = SHA-256 of canonical-serialized
    (strat_id, setup_dict) — strategies that fire similar signals (e.g.
    same FVG zone every few bars) get the cached decision instead of
    burning a Claude subprocess call every time.

    TTL: 1 hour default (caller checks `expires_at`). Pre-prune sweep
    runs at strategy spawn time + periodic janitor (post-MVP). For v1
    we write rows + filter on read.

    Sensitive content (full prompt, full response) is stored ONLY here
    with TTL deletion. The audit log only carries `prompt_hash + decision
    + latency` so the prompt body never lands in long-term retention.

    LRU: per-strategy limit ~10k entries enforced by janitor (post-MVP).
    """

    __tablename__ = "claude_consult_cache"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    setup_hash: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    # SHA-256 hex of canonical serialization
    strategy_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    instance_id: Mapped[str] = mapped_column(String(128), nullable=False)
    decision_approved: Mapped[bool] = mapped_column(nullable=False)
    decision_reason: Mapped[str] = mapped_column(String(256), nullable=False, default="")
    decision_confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    decision_source: Mapped[str] = mapped_column(String(32), nullable=False)
    # "claude" | "cache" | "fallback_timeout" | "fallback_disabled"
    latency_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    # Sensitive — stored here with TTL eviction, NOT in audit logs
    full_prompt: Mapped[str] = mapped_column(String, nullable=False, default="")
    full_response: Mapped[str] = mapped_column(String, nullable=False, default="")
    setup_payload_json: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utc_now
    )
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, index=True
    )

    __table_args__ = (
        Index("ix_consult_cache_strat_hash", "strategy_id", "setup_hash"),
        Index("ix_consult_cache_expires", "expires_at"),
    )


class PortfolioSimRun(CacheBase):
    """Cached portfolio_simulator result (Phase 7+ P11).

    Portfolio simulation is a research/operational tool — given N strategy
    trade-tracks, compose them into per-strategy + aggregate equity curves
    plus correlation matrix + drawdown stats. Reruns with identical inputs
    are deterministic; cache key = SHA-256 of canonical-serialized inputs.

    TTL: 7 days default. After expiry the cache miss recomputes from raw
    trade data. Sample sizes are small (~hundreds of trades), so recompute
    is cheap (~seconds) — TTL exists only to keep cache.db from growing
    unboundedly.
    """

    __tablename__ = "portfolio_sim_runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    inputs_hash: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    # SHA-256 hex of the canonical serialization of the input bundle:
    # sorted(strategy_names) + per-strategy trade counts + the run params
    # (initial_balance, sim_horizon, etc).

    n_strategies: Mapped[int] = mapped_column(Integer, nullable=False)
    n_trades_total: Mapped[int] = mapped_column(Integer, nullable=False)
    sim_window_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    sim_window_end: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    # Headline outputs
    max_combined_dd_r: Mapped[float] = mapped_column(Float, nullable=False)
    aggregate_total_r: Mapped[float] = mapped_column(Float, nullable=False)
    aggregate_sharpe: Mapped[float | None] = mapped_column(Float, nullable=True)
    avg_monthly_r: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)

    # Full result blob (per-strategy curves, correlation matrix, etc).
    # Schema: see analytics/portfolio_simulator.py::PortfolioSimResult.to_dict.
    result_json: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utc_now
    )
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, index=True
    )

    __table_args__ = (
        Index("ix_portfolio_sim_inputs_hash", "inputs_hash"),
        Index("ix_portfolio_sim_expires", "expires_at"),
    )
