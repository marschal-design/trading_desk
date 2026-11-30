"""4-layer Pydantic config hierarchy. Doctrine §15.

L1 platform → L2 account → L3 strat-default → L4 strat-instance (L4 wins).
Locked fields (compliance + safety) cannot be overridden by L4.
Secrets via @dpapi:<name> reference syntax (resolved in-memory only).
"""

from .compose import ConfigComposeError, LockedFieldOverrideError, compose_effective
from .dpapi_resolver import (
    DPAPI_REFERENCE_PREFIX,
    contains_dpapi_references,
    resolve_dpapi_references,
)
from .schemas import (
    LOCKED_FIELDS,
    AccountConfigV1,
    EffectiveConfig,
    LogRetentionConfig,
    PlatformConfigV1,
    StrategyDefaultConfigV1,
    StrategyInstanceOverrideV1,
)

__all__ = [
    "AccountConfigV1",
    "ConfigComposeError",
    "DPAPI_REFERENCE_PREFIX",
    "EffectiveConfig",
    "LOCKED_FIELDS",
    "LockedFieldOverrideError",
    "LogRetentionConfig",
    "PlatformConfigV1",
    "StrategyDefaultConfigV1",
    "StrategyInstanceOverrideV1",
    "compose_effective",
    "contains_dpapi_references",
    "resolve_dpapi_references",
]
