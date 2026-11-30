"""4-layer Pydantic schemas. Doctrine §15.1-2.

Schema versioning: each layer has explicit `schema_version` literal.
Migrations live in config/migrations/ when bumping versions.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

# Locked fields cannot be overridden by L4 instance config. These are
# compliance + safety fields where deviation per-instance would break
# platform invariants. Doctrine §15.1.
LOCKED_FIELDS: frozenset[str] = frozenset(
    {
        "must_respect_restricted_events",
        "weekend_close",
        "max_dd_pct",
        "hash_chain_enabled",
        "audit_retention_live",
        "audit_retention_demo",
    }
)


# ---------- L1 Platform ----------


class LogRetentionConfig(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    hot_days: int = Field(default=90, ge=1, le=365)
    aggregated_days: int = Field(default=275, ge=0, le=730)  # 90-365 → ~275 days warm window
    archive_enabled: bool = True


class PlatformConfigV1(BaseModel):
    """L1 — applies to all accounts and strategies."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: Literal[1] = 1

    # Compliance + safety (locked by §15.1)
    must_respect_restricted_events: bool = True
    weekend_close: bool = True
    hash_chain_enabled: bool = True
    audit_retention_live: Literal["forever"] = "forever"
    audit_retention_demo: str = "5y"  # ISO-ish duration; expanded by retention scheduler

    # Operational settings
    cost_budget_monthly_usd: float | None = None  # API path opt-in only; None = CLI mode
    log_retention: LogRetentionConfig = LogRetentionConfig()

    # CI/dev toggles
    debug_mode: bool = False


# ---------- L2 Account ----------


class AccountConfigV1(BaseModel):
    """L2 — per broker account."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: Literal[1] = 1

    account_id: str
    prop_firm: Literal["ftmo", "ic_markets", "pepperstone", "demo"]
    account_type: Literal["demo", "live", "paper"] = "demo"
    server: str | None = None  # broker server name (e.g. "ICMarketsEU-Demo")

    # Locked by §15.1 (cannot override at L4)
    max_dd_pct: float = Field(default=4.5, gt=0, le=10.0)  # 4.5% safety margin under FTMO 5%

    # Sizing baseline
    base_risk_pct: float = Field(default=0.5, gt=0, le=5.0)
    leverage: int = Field(default=100, ge=1, le=500)

    # Credentials reference (resolved at runtime via DPAPI)
    login_ref: str | None = None  # e.g. "@dpapi:mt5_login_demo2"
    password_ref: str | None = None


# ---------- L3 Strategy default ----------


class StrategyDefaultConfigV1(BaseModel):
    """L3 — per strategy template default config."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: Literal[1] = 1

    strategy_id: str
    strategy_version: str
    instrument: str  # e.g. "AUDUSD"
    timeframe: str  # e.g. "1H"

    # Tunable parameters (overridable at L4)
    risk_pct: float = Field(default=0.5, gt=0)
    entry_window_utc: tuple[str, str] | None = None  # ("00:00", "06:00") for Asia
    min_setup_quality: float = Field(default=0.6, ge=0, le=1.0)

    # Claude consults (sectie 11) — defaults all disabled per doctrine
    claude_enabled: bool = False  # mandatory fallback toggle per §13.8
    claude_pattern_a_enabled: bool = False  # pre-trade
    claude_pattern_e_enabled: bool = False  # active-trade


# ---------- L4 Strategy instance override ----------


class StrategyInstanceOverrideV1(BaseModel):
    """L4 — per-instance overrides to L3 defaults.

    Only fields the user wants to override should be present. Missing
    fields fall through to L3 → L2 → L1 in compose order.

    Locked fields from §15.1 are rejected at compose time, not at parse
    time (so the schema accepts them, but compose raises). This makes
    error messages precise about WHY a field can't be set here.
    """

    model_config = ConfigDict(frozen=True, extra="allow")

    schema_version: Literal[1] = 1

    instance_name: str  # e.g. "audusd-asia.1003.demo2.run1"

    # Any tunable field from L3 may be overridden here. We allow extra
    # so users can override fields without editing this schema; the
    # compose step checks against LOCKED_FIELDS.


# ---------- Effective composed config ----------


class EffectiveConfig(BaseModel):
    """The final composed config, ready for runtime consumption.

    This is NOT a layer that's stored on disk. It's built fresh at
    instance startup via compose_effective(L1, L2, L3, L4) and audited
    via CONFIG_RESOLVED entry with hash.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    # Identity
    instance_name: str
    account_id: str
    strategy_id: str

    # From L1 (locked)
    must_respect_restricted_events: bool
    weekend_close: bool
    hash_chain_enabled: bool

    # From L2 (locked at L4)
    max_dd_pct: float
    prop_firm: str
    account_type: str

    # Tunable (L3 default, L4 may override)
    risk_pct: float
    instrument: str
    timeframe: str
    claude_enabled: bool
    claude_pattern_a_enabled: bool
    claude_pattern_e_enabled: bool

    # Optional fields
    entry_window_utc: tuple[str, str] | None = None
    min_setup_quality: float = 0.6
    leverage: int = 100
