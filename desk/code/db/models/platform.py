"""platform.db schema — accounts, strategies, instances, overrides, system state.

Doctrine DATABASE.md §2 + STRATEGY_TEMPLATE_GUIDE §2, §7.
"""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
)
from sqlalchemy.orm import Mapped, mapped_column

from db.base import PlatformBase
from db.types import UsdMicros


def _utc_now() -> datetime:
    return datetime.now(tz=UTC)


class Account(PlatformBase):
    """One trading account (broker + login + server). Account-type drives
    which compliance rule-set applies (FTMO-strict / IC Markets / paper).
    """

    __tablename__ = "accounts"

    account_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    broker: Mapped[str] = mapped_column(String(32), nullable=False)  # ic_markets, ftmo, pepperstone
    account_type: Mapped[str] = mapped_column(String(16), nullable=False)  # paper, demo, live
    login: Mapped[int | None] = mapped_column(Integer, nullable=True)  # MT5 login (None for paper)
    server: Mapped[str | None] = mapped_column(String(64), nullable=True)
    mt5_path: Mapped[str | None] = mapped_column(String(256), nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="active")
    daily_dd_budget_pct: Mapped[float] = mapped_column(Float, nullable=False, default=5.0)
    # Phase 10 (#10 / 10.E): the account's KNOWN nominal funded balance — the static
    # total-DD floor anchor (config-first). The compliance gate measures total-DD against
    # this when total_dd_anchor="initial_balance", so the floor can't drift on a restart.
    # None → gate falls back to the observed first-poll equity (then trailing peak).
    initial_balance_usd: Mapped[float | None] = mapped_column(UsdMicros(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utc_now
    )

    __table_args__ = (Index("ix_accounts_broker_type", "broker", "account_type"),)


class Strategy(PlatformBase):
    """Strategy template registered with the platform. One row per template
    (not per instance). Status drives clone-eligibility.
    """

    __tablename__ = "strategies"

    strategy_id: Mapped[str] = mapped_column(String(64), primary_key=True)  # e.g. "audusd-asia"
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    # Phase 9 (D2): magic is now a FAMILY base, not a per-trade tag. Each spawned
    # instance gets a UNIQUE magic from a reserved band around this base (see
    # Instance.magic + instance_magic allocator). One base per template; the base
    # itself is never used to tag a live order.
    magic_base: Mapped[int] = mapped_column(Integer, nullable=False, unique=True)
    template_path: Mapped[str] = mapped_column(String(256), nullable=False)
    template_version: Mapped[str] = mapped_column(String(16), nullable=False)
    interface_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="draft")
    # draft | ready | deprecated | archived (per doctrine §7)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    registered_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utc_now
    )

    __table_args__ = (Index("ix_strategies_status", "status"),)


class Instance(PlatformBase):
    """A cloned strategy instance bound to an account. Naming follows Model B:
    `<strategy_id>.<magic_base>.<account_id>.<run_tag>` — the id-slot holds the
    template's stable `magic_base` (so the instance_id is stable across respawn
    and the reconciler stays idempotent). The UNIQUE per-instance broker tag is
    the separate `magic` column below (Phase 9 D2).
    """

    __tablename__ = "instances"

    instance_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    strategy_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("strategies.strategy_id"), nullable=False
    )
    account_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("accounts.account_id"), nullable=False
    )
    run_tag: Mapped[str] = mapped_column(String(32), nullable=False)  # run1, run2, xau, eth
    # Phase 9 (D2): the UNIQUE per-instance MT5 magic that tags this instance's
    # live orders. Allocated from the template family band at first spawn,
    # persisted here, reused on respawn/rehydration. This is what self-attributes
    # an order to its instance at the broker (lets V10a/V10b/V11 share one
    # account+instrument without modify/cancel hitting the wrong trade).
    magic: Mapped[int] = mapped_column(Integer, nullable=False, unique=True)
    instance_path: Mapped[str] = mapped_column(String(256), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="stopped")
    # stopped | running | paused | error
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utc_now
    )

    __table_args__ = (
        Index("ix_instances_strategy", "strategy_id"),
        Index("ix_instances_account", "account_id"),
        Index("ix_instances_status", "status"),
    )


class InstanceOverride(PlatformBase):
    """Bucket-B param overrides per instance. DB is source of truth;
    instance config.json is a cached snapshot (per Phase 4 design decision).

    No FK to `instances` on purpose: overrides may be configured BEFORE
    the instance is spawned (UI/CLI workflow). Spawner reads overrides
    by instance_id; orphan overrides without a matching Instance are
    harmless (just unused until a spawn matches).
    """

    __tablename__ = "instance_overrides"

    instance_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    param_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    param_value: Mapped[dict] = mapped_column(JSON, nullable=False)  # wrap scalars in {"v": ...}
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utc_now
    )


class SystemState(PlatformBase):
    """Key/value store for crisis-flag, app boot state, last_backup_time, etc."""

    __tablename__ = "system_state"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(String(1024), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utc_now
    )
