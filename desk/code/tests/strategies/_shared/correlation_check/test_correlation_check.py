"""Tests for strategies._shared.correlation_check."""

from __future__ import annotations

import pytest
from strategies._shared.correlation_check import (
    PositionExposure,
    is_over_exposed,
    portfolio_correlation_score,
)


class TestPortfolioCorrelationScore:
    def test_empty_returns_zero(self) -> None:
        assert portfolio_correlation_score([], {}) == 0.0

    def test_single_position_returns_one(self) -> None:
        positions = [PositionExposure("AUDUSD", "long", 1.0)]
        # Self-correlation only: w^2 / w^2 = 1
        assert portfolio_correlation_score(positions, {}) == pytest.approx(1.0)

    def test_two_correlated_same_direction(self) -> None:
        positions = [
            PositionExposure("AUDUSD", "long", 1.0),
            PositionExposure("NZDUSD", "long", 1.0),
        ]
        # Both long, highly correlated (0.9) → score > 0.9
        score = portfolio_correlation_score(positions, {("AUDUSD", "NZDUSD"): 0.9})
        assert score > 0.9

    def test_hedged_pair(self) -> None:
        positions = [
            PositionExposure("AUDUSD", "long", 1.0),
            PositionExposure("AUDUSD", "short", 1.0),  # same instrument opposite
        ]
        # Sign-adjusted weights cancel → low correlation score
        score = portfolio_correlation_score(positions, {("AUDUSD", "AUDUSD"): 1.0})
        # Self-corr of long+long = 1 self, of short+short = 1 self, but cross is -1*1 = -1
        # Total: (1*1 + 1*1 + 2*(-1*1)) / (2*2) = 0
        assert abs(score) < 0.01

    def test_invalid_correlation_raises(self) -> None:
        positions = [PositionExposure("X", "long", 1.0)]
        with pytest.raises(ValueError, match="outside"):
            portfolio_correlation_score(positions, {("X", "Y"): 1.5})


class TestIsOverExposed:
    def test_basic(self) -> None:
        assert is_over_exposed(0.8, threshold=0.7) is True
        assert is_over_exposed(0.5, threshold=0.7) is False
        assert is_over_exposed(0.7, threshold=0.7) is False  # strict

    def test_invalid_threshold(self) -> None:
        with pytest.raises(ValueError):
            is_over_exposed(0.5, threshold=0.0)
        with pytest.raises(ValueError):
            is_over_exposed(0.5, threshold=1.5)
