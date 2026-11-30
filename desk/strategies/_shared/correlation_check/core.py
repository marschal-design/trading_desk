"""Multi-asset correlation scoring."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True)
class PositionExposure:
    """One open position's direction + size for correlation scoring."""

    instrument: str
    direction: Literal["long", "short"]
    lots: float


def portfolio_correlation_score(
    positions: Sequence[PositionExposure],
    correlation_matrix: dict[tuple[str, str], float],
) -> float:
    """Compute a weighted-pairwise-correlation score for the portfolio.

    Algorithm:
      1. Sign-adjust each position's "effective lots" by direction (long = +,
         short = −).
      2. For each pair (i, j), correlation contribution = sign(i) × sign(j) ×
         lots(i) × lots(j) × correlation(i, j).
      3. Normalize by total absolute lots squared so result lies roughly
         in [-1, 1].

    A score near +1 = highly correlated stacking (over-exposed). Near -1 =
    hedged. Near 0 = uncorrelated / balanced.

    Args:
        positions: open positions (typically from `account.get_open_positions`)
        correlation_matrix: dict keyed by (instrument_a, instrument_b) → corr
                            value in [-1, 1]. Missing pairs treated as 0
                            (no correlation). Symmetric expected but
                            single-direction entries also work (caller's
                            responsibility).

    Returns:
        Weighted correlation score. Caller passes to is_over_exposed().

    Raises:
        ValueError: if any correlation value is outside [-1, 1].
    """
    for k, v in correlation_matrix.items():
        if not -1.0 <= v <= 1.0:
            raise ValueError(f"Correlation {k} = {v} outside [-1, 1]")

    if not positions:
        return 0.0

    def _sign(d: str) -> float:
        return 1.0 if d == "long" else -1.0

    # Sign-adjusted weights
    weighted = [(p.instrument, _sign(p.direction) * p.lots) for p in positions]
    total_abs = sum(abs(w) for _, w in weighted)
    if total_abs == 0:
        return 0.0

    score = 0.0
    for i in range(len(weighted)):
        inst_i, w_i = weighted[i]
        for j in range(i, len(weighted)):
            inst_j, w_j = weighted[j]
            if i == j:
                # Self-correlation = 1, contribution = w_i^2 / total^2
                score += (w_i * w_j) / (total_abs * total_abs)
            else:
                corr = correlation_matrix.get((inst_i, inst_j), 0.0)
                if corr == 0.0:
                    corr = correlation_matrix.get((inst_j, inst_i), 0.0)
                # Counted once × 2 because matrix is symmetric
                score += 2 * (w_i * w_j * corr) / (total_abs * total_abs)
    return score


def is_over_exposed(score: float, threshold: float = 0.7) -> bool:
    """True if portfolio correlation score exceeds threshold (over-stacking).

    Threshold 0.7 = "70% of portfolio variance comes from correlated
    direction" — common rule of thumb for "don't stack more".
    """
    if not 0.0 < threshold <= 1.0:
        raise ValueError(f"threshold must be in (0, 1], got {threshold}")
    return score > threshold
