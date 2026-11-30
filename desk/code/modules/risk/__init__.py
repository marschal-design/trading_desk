"""Platform risk module (Phase 10 — Account Protection & Risk Discipline).

The platform is the authoritative risk gatekeeper (not the strategy): it sizes every order
from risk-per-trade and enforces account protection centrally, deterministically, with no
live-API dependency. See desk/PHASE10_ACCOUNT_PROTECTION.md.

Public surface:
  - InstrumentSpec / InstrumentSpecProvider / UnknownInstrumentError — broker contract specs
    (tick size/value, volume bounds) used to convert risk-USD ↔ lots.
"""

from __future__ import annotations

from .governor import (
    DEFAULT_RISK_BASE_USD,
    PLATFORM_DEFAULT_RISK_PCT,
    RiskGovernor,
    SizingResult,
    resolve_risk_pct,
)
from .instrument_specs import (
    InstrumentSpec,
    InstrumentSpecProvider,
    UnknownInstrumentError,
)

__all__ = [
    "DEFAULT_RISK_BASE_USD",
    "PLATFORM_DEFAULT_RISK_PCT",
    "InstrumentSpec",
    "InstrumentSpecProvider",
    "RiskGovernor",
    "SizingResult",
    "UnknownInstrumentError",
    "resolve_risk_pct",
]
