"""Compose L1⊕L2⊕L3⊕L4 → EffectiveConfig. Doctrine §15.1-2.

L4 wins for tunable fields. Locked fields (compliance + safety) cannot
be overridden by L4 — attempts raise LockedFieldOverrideError, which
must be CRITICAL-audited by the caller (CONFIG action_category,
LOCKED_FIELD_OVERRIDE_ATTEMPT type).
"""

from __future__ import annotations

from typing import Any

from errors.taxonomy import ConfigError

from .schemas import (
    LOCKED_FIELDS,
    AccountConfigV1,
    EffectiveConfig,
    PlatformConfigV1,
    StrategyDefaultConfigV1,
    StrategyInstanceOverrideV1,
)


class ConfigComposeError(ConfigError):
    """Generic error during compose (e.g. missing required mapping)."""


class LockedFieldOverrideError(ConfigError):
    """L4 attempted to override a locked field. Doctrine §15.6:
    audit as CONFIG/LOCKED_FIELD_OVERRIDE_ATTEMPT (CRITICAL).
    """


def compose_effective(
    *,
    platform: PlatformConfigV1,
    account: AccountConfigV1,
    strat_default: StrategyDefaultConfigV1,
    instance_override: StrategyInstanceOverrideV1 | None = None,
) -> EffectiveConfig:
    """Build the EffectiveConfig from the 4 layers.

    Order: L1 base, L2 overlay, L3 overlay, L4 overlay (with locked-field check).

    The caller is responsible for:
    - audit-logging the CONFIG_RESOLVED entry with the result + hash
    - audit-logging any LockedFieldOverrideError as LOCKED_FIELD_OVERRIDE_ATTEMPT (CRITICAL)
    - rejecting the instance startup if compose raises
    """
    # Start from defaults (L1 + L2 + L3 layered)
    composed: dict[str, Any] = {
        # Identity
        "instance_name": "",  # filled below
        "account_id": account.account_id,
        "strategy_id": strat_default.strategy_id,
        # Locked compliance/safety (L1 → L2)
        "must_respect_restricted_events": platform.must_respect_restricted_events,
        "weekend_close": platform.weekend_close,
        "hash_chain_enabled": platform.hash_chain_enabled,
        "max_dd_pct": account.max_dd_pct,
        "prop_firm": account.prop_firm,
        "account_type": account.account_type,
        # Tunable (L3 defaults)
        "risk_pct": strat_default.risk_pct,
        "instrument": strat_default.instrument,
        "timeframe": strat_default.timeframe,
        "claude_enabled": strat_default.claude_enabled,
        "claude_pattern_a_enabled": strat_default.claude_pattern_a_enabled,
        "claude_pattern_e_enabled": strat_default.claude_pattern_e_enabled,
        "entry_window_utc": strat_default.entry_window_utc,
        "min_setup_quality": strat_default.min_setup_quality,
        "leverage": account.leverage,
    }

    # Apply L4 instance override
    if instance_override is None:
        # No override — instance_name MUST be supplied by caller
        raise ConfigComposeError(
            "instance_override is required (provides instance_name)",
            context={"strategy_id": strat_default.strategy_id},
        )

    composed["instance_name"] = instance_override.instance_name

    # Walk every extra field in the L4 override
    override_fields: dict[str, Any] = instance_override.model_dump(
        exclude={"schema_version", "instance_name"}
    )

    # Reject locked-field overrides BEFORE applying anything
    locked_attempts = [k for k in override_fields if k in LOCKED_FIELDS]
    if locked_attempts:
        raise LockedFieldOverrideError(
            f"L4 attempts to override locked field(s): {sorted(locked_attempts)}",
            context={
                "instance_name": instance_override.instance_name,
                "locked_fields_attempted": sorted(locked_attempts),
            },
        )

    # Apply tunable overrides
    for field_name, value in override_fields.items():
        if field_name in composed:
            composed[field_name] = value
        else:
            # Unknown field — could be future schema or typo. We warn via
            # error rather than silently ignore. Doctrine §15.2 schema_version
            # is the proper migration path; ad-hoc fields not allowed.
            raise ConfigComposeError(
                f"Unknown override field: {field_name!r}",
                context={
                    "instance_name": instance_override.instance_name,
                    "unknown_field": field_name,
                },
            )

    # Build the final EffectiveConfig — Pydantic validates the result
    return EffectiveConfig(**composed)
