"""Tests for strategies._shared.trailing_stop."""

from __future__ import annotations

import pytest
from strategies._shared.trailing_stop import (
    compute_atr_trail,
    compute_chandelier_trail,
    compute_fixed_pip_trail,
)


class TestAtrTrail:
    def test_long_tightens(self) -> None:
        new_sl = compute_atr_trail(
            direction="long",
            current_price=1.10,
            current_sl=1.05,
            atr=0.01,
            multiplier=3.0,
        )
        # proposed = 1.10 - 0.03 = 1.07, which is > current 1.05 → tighten
        assert new_sl == pytest.approx(1.07)

    def test_long_never_loosens(self) -> None:
        # Price retraces; proposed would be 1.04, but current_sl=1.05 — keep
        new_sl = compute_atr_trail(
            direction="long",
            current_price=1.07,
            current_sl=1.05,
            atr=0.01,
            multiplier=3.0,
        )
        # proposed = 1.07 - 0.03 = 1.04 < current 1.05 → keep 1.05
        assert new_sl == 1.05

    def test_short_tightens(self) -> None:
        new_sl = compute_atr_trail(
            direction="short",
            current_price=1.00,
            current_sl=1.05,
            atr=0.01,
            multiplier=3.0,
        )
        # proposed = 1.00 + 0.03 = 1.03 < current 1.05 → tighten
        assert new_sl == pytest.approx(1.03)

    def test_invalid_atr_raises(self) -> None:
        with pytest.raises(ValueError, match=">"):
            compute_atr_trail(
                direction="long",
                current_price=1.0,
                current_sl=0.95,
                atr=0.0,
                multiplier=3.0,
            )


class TestFixedPipTrail:
    def test_long_basic(self) -> None:
        new_sl = compute_fixed_pip_trail(
            direction="long",
            current_price=1.1000,
            current_sl=1.0900,
            pip_size=0.0001,
            pip_distance=50,
        )
        # 1.1000 - 50 * 0.0001 = 1.0950 > current 1.0900 → tighten
        assert new_sl == pytest.approx(1.0950)


class TestChandelierTrail:
    def test_long_uses_highest_high(self) -> None:
        new_sl = compute_chandelier_trail(
            direction="long",
            highest_high=1.20,
            lowest_low=0.0,  # irrelevant for long
            atr=0.01,
            multiplier=3.0,
            current_sl=1.05,
        )
        # proposed = 1.20 - 0.03 = 1.17 > current 1.05 → tighten
        assert new_sl == pytest.approx(1.17)

    def test_short_uses_lowest_low(self) -> None:
        new_sl = compute_chandelier_trail(
            direction="short",
            highest_high=0.0,  # irrelevant
            lowest_low=0.90,
            atr=0.01,
            multiplier=3.0,
            current_sl=0.95,
        )
        # proposed = 0.90 + 0.03 = 0.93 < current 0.95 → tighten
        assert new_sl == pytest.approx(0.93)

    def test_long_never_loosens_on_atr_spike(self) -> None:
        # ATR piekt → proposed zakt ONDER current_sl → clamp (ratchet)
        new_sl = compute_chandelier_trail(
            direction="long",
            highest_high=1.20,
            lowest_low=0.0,
            atr=0.10,
            multiplier=3.0,
            current_sl=1.05,
        )
        # proposed = 1.20 - 0.30 = 0.90 < current 1.05 → clamp op 1.05
        assert new_sl == pytest.approx(1.05)

    def test_short_never_loosens_on_atr_spike(self) -> None:
        new_sl = compute_chandelier_trail(
            direction="short",
            highest_high=0.0,
            lowest_low=0.90,
            atr=0.10,
            multiplier=3.0,
            current_sl=0.95,
        )
        # proposed = 0.90 + 0.30 = 1.20 > current 0.95 → clamp op 0.95
        assert new_sl == pytest.approx(0.95)
