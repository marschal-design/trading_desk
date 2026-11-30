"""correlation_check — multi-asset correlation + portfolio over-exposure flag.

Given a list of open positions and a historical correlation matrix,
computes a portfolio-correlation score and flags if exposure exceeds a
threshold. Used for multi-strategy / multi-instrument portfolios to
prevent stacking correlated positions (e.g. long AUDUSD + long NZDUSD =
effectively double-sized USD-short).

Public API:
  - PositionExposure dataclass (instrument, direction, lots)
  - portfolio_correlation_score(positions, correlation_matrix) -> float
  - is_over_exposed(score, threshold=0.7) -> bool

Pure functions. No I/O. Caller provides the correlation matrix
(typically from analytics-side rolling computation).
"""

from __future__ import annotations

__version__ = "1.0.0"

from .core import PositionExposure, is_over_exposed, portfolio_correlation_score

__all__ = ["PositionExposure", "is_over_exposed", "portfolio_correlation_score"]
