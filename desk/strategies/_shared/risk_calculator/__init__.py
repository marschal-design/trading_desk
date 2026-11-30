"""risk_calculator — lots from risk-budget; margin requirements.

Public API:
  - compute_lots_for_risk(*, risk_usd, sl_pips, instrument, broker, pip_value_fn)
  - compute_margin_required(*, lots, instrument, broker, price, leverage_fn)

Pip value and leverage resolution happen via injected callables so the helper
is testable without DB or symbol-catalog access. Production code passes
resolvers that consult `symbol-catalog`; tests pass mocks.
"""

from __future__ import annotations

__version__ = "1.0.0"

from .core import (
    LeverageResolver,
    PipValueResolver,
    compute_lots_for_risk,
    compute_margin_required,
)

__all__ = [
    "PipValueResolver",
    "LeverageResolver",
    "compute_lots_for_risk",
    "compute_margin_required",
]
