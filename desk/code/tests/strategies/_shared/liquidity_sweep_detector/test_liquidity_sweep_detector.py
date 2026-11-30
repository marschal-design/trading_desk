"""Tests for strategies._shared.liquidity_sweep_detector."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from strategies._shared.liquidity_sweep_detector import detect_sweep
from strategies._shared.swing_tracker import Swing

from tests.strategies._shared.conftest import make_bar


def _swing(price: float, kind: str = "high") -> Swing:
    return Swing(bar_index=0, time=datetime(2026, 5, 17, tzinfo=UTC), price=price, kind=kind)


# ---------- detect_sweep ----------


class TestDetectSweep:
    def test_up_sweep_detected(self) -> None:
        # Swing high 1.10. ATR 0.005. min_wick_atr=0.3 → threshold 0.0015 → sweep level 1.1015
        # Bar wick high 1.105 > 1.1015 AND close 1.095 < 1.10 → SWEEP
        bar = make_bar(high=1.105, low=1.08, close=1.095, open=1.09)
        swing = _swing(price=1.10, kind="high")
        result = detect_sweep(bar, swing, atr=0.005, min_wick_atr_frac=0.3)
        assert result is not None
        assert result.direction == "up"
        assert result.swing_price == 1.10
        assert result.wick_extreme == 1.105

    def test_down_sweep_detected(self) -> None:
        # Swing low 1.00. ATR 0.005, threshold 0.0015 → sweep level 0.9985
        # Bar wick low 0.99 <= 0.9985 AND close 1.005 > 1.00 → SWEEP
        bar = make_bar(high=1.01, low=0.99, close=1.005, open=1.00)
        swing = _swing(price=1.00, kind="low")
        result = detect_sweep(bar, swing, atr=0.005, min_wick_atr_frac=0.3)
        assert result is not None
        assert result.direction == "down"
        assert result.swing_price == 1.00
        assert result.wick_extreme == 0.99

    def test_no_sweep_when_wick_doesnt_reach_threshold(self) -> None:
        # Swing high 1.10, threshold 0.0015 → level 1.1015. Bar wick 1.101 < 1.1015 → no sweep
        bar = make_bar(high=1.101, low=1.08, close=1.095)
        swing = _swing(price=1.10, kind="high")
        assert detect_sweep(bar, swing, atr=0.005, min_wick_atr_frac=0.3) is None

    def test_no_sweep_when_close_doesnt_come_back(self) -> None:
        # Wick beyond threshold but close > swing_high → no sweep (just a strong move up)
        bar = make_bar(high=1.105, low=1.08, close=1.103)  # close > 1.10
        swing = _swing(price=1.10, kind="high")
        assert detect_sweep(bar, swing, atr=0.005, min_wick_atr_frac=0.3) is None

    def test_wrong_swing_kind_returns_none(self) -> None:
        """A swing low can't trigger an up sweep."""
        bar = make_bar(high=1.105, low=0.95, close=1.095)
        swing = _swing(price=1.10, kind="low")  # low, not high
        # Function checks down sweep for kind="low" — wick low 0.95 not below 1.10-0.0015
        # so no sweep
        # Actually we'd need bar.low <= 1.10 - 0.0015 = 1.0985. bar.low is 0.95 which is <
        # So this would be a DOWN sweep against swing-low 1.10.
        # But realistically swing low at 1.10 is fine. close 1.095 > 1.10? No, 1.095 < 1.10.
        # So close back rule fails (need close > swing for down sweep).
        # → no sweep
        assert detect_sweep(bar, swing, atr=0.005, min_wick_atr_frac=0.3) is None

    def test_atr_negative_raises(self) -> None:
        bar = make_bar()
        swing = _swing(price=1.10, kind="high")
        with pytest.raises(ValueError, match="atr must be > 0"):
            detect_sweep(bar, swing, atr=-1.0, min_wick_atr_frac=0.3)

    def test_min_wick_atr_frac_negative_raises(self) -> None:
        bar = make_bar()
        swing = _swing(price=1.10, kind="high")
        with pytest.raises(ValueError, match="min_wick_atr_frac must be >= 0"):
            detect_sweep(bar, swing, atr=0.005, min_wick_atr_frac=-0.1)

    def test_zero_wick_atr_frac_allows_any_beyond_swing(self) -> None:
        # With threshold 0, even a tiny wick beyond swing counts
        bar = make_bar(high=1.101, low=1.08, close=1.095)
        swing = _swing(price=1.10, kind="high")
        result = detect_sweep(bar, swing, atr=0.005, min_wick_atr_frac=0.0)
        assert result is not None
        assert result.threshold_used == 0.0


# ---------- next_bar close-back window (sub-7L audit fix V5) ----------


class TestNextBarCloseBack:
    """V17 SOL semantic: wick on bar N, close-back accepted on bar N OR N+1."""

    def test_up_sweep_close_back_on_next_bar(self) -> None:
        """Bar N wicks above swing but closes ABOVE swing (no close-back).
        Bar N+1 closes BELOW swing → V17 accepts this as a sweep."""
        wick_bar = make_bar(high=1.105, low=1.099, close=1.102)
        next_bar = make_bar(high=1.103, low=1.090, close=1.095)
        swing = _swing(price=1.10, kind="high")
        result = detect_sweep(wick_bar, swing, atr=0.005, min_wick_atr_frac=0.3, next_bar=next_bar)
        assert result is not None
        assert result.direction == "up"
        assert result.wick_extreme == 1.105
        assert result.close == 1.095  # close from next_bar, not wick_bar

    def test_up_sweep_close_back_on_wick_bar_still_works(self) -> None:
        """Even with next_bar provided, same-bar close-back still works."""
        wick_bar = make_bar(high=1.105, low=1.090, close=1.095)
        next_bar = make_bar(high=1.110, low=1.100, close=1.106)  # closes above
        swing = _swing(price=1.10, kind="high")
        result = detect_sweep(wick_bar, swing, atr=0.005, min_wick_atr_frac=0.3, next_bar=next_bar)
        assert result is not None
        assert result.close == 1.095  # close from wick_bar — found first

    def test_up_sweep_no_close_back_in_either_bar(self) -> None:
        """Wick on bar N, but neither N nor N+1 close back below swing → no sweep."""
        wick_bar = make_bar(high=1.105, low=1.099, close=1.102)
        next_bar = make_bar(high=1.110, low=1.100, close=1.105)
        swing = _swing(price=1.10, kind="high")
        result = detect_sweep(wick_bar, swing, atr=0.005, min_wick_atr_frac=0.3, next_bar=next_bar)
        assert result is None

    def test_down_sweep_close_back_on_next_bar(self) -> None:
        wick_bar = make_bar(high=1.105, low=1.095, close=1.098)
        # wick_bar low=1.095 < swing-threshold; close=1.098 < swing 1.10 → NOT closed back
        next_bar = make_bar(high=1.110, low=1.100, close=1.105)
        swing = _swing(price=1.10, kind="low")
        result = detect_sweep(wick_bar, swing, atr=0.005, min_wick_atr_frac=0.3, next_bar=next_bar)
        assert result is not None
        assert result.direction == "down"
        assert result.wick_extreme == 1.095
        assert result.close == 1.105

    def test_no_next_bar_argument_preserves_old_behavior(self) -> None:
        """Without next_bar, behavior is unchanged from 1.0.0."""
        wick_bar = make_bar(high=1.105, low=1.099, close=1.102)
        swing = _swing(price=1.10, kind="high")
        # close=1.102 > swing 1.10 → no close-back on same bar → no sweep
        result = detect_sweep(wick_bar, swing, atr=0.005, min_wick_atr_frac=0.3)
        assert result is None

    def test_wick_must_be_on_first_bar_not_next(self) -> None:
        """If wick condition fails on bar N, next_bar can't rescue it —
        the wick must be on bar N itself."""
        wick_bar = make_bar(high=1.099, low=1.090, close=1.095)  # NO wick beyond swing
        next_bar = make_bar(high=1.110, low=1.090, close=1.095)  # next bar wicks
        swing = _swing(price=1.10, kind="high")
        result = detect_sweep(wick_bar, swing, atr=0.005, min_wick_atr_frac=0.3, next_bar=next_bar)
        assert result is None
