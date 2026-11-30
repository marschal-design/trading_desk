"""analytics — research/operational tooling on top of journal data.

Phase 7+ sub-7i (P11). Contains pure-Python computational helpers that
operate on journal/research outputs without any runtime/bus integration.

Modules:
  portfolio_simulator — compose per-strategy trade tracks into a
    combined equity curve + correlation matrix + drawdown stats. Used
    for capacity planning ("can I run 5 strats parallel on one
    account?") and pre-pilot portfolio risk assessment.
"""

from __future__ import annotations

from .portfolio_simulator import (
    PortfolioSimResult,
    StrategyTrack,
    hash_inputs,
    simulate_portfolio,
)

__all__ = [
    "PortfolioSimResult",
    "StrategyTrack",
    "hash_inputs",
    "simulate_portfolio",
]
