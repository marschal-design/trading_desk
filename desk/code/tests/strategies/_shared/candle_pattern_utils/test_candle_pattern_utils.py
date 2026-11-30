"""Tests for strategies._shared.candle_pattern_utils."""

from __future__ import annotations

from strategies._shared.candle_pattern_utils import (
    is_doji,
    is_engulfing,
    is_inside_bar,
    is_marubozu,
    is_pin_bar,
)

from tests.strategies._shared.conftest import make_bar

# ---------- is_engulfing ----------


class TestIsEngulfing:
    def test_bullish_engulfing(self) -> None:
        prev = make_bar(open=1.10, high=1.11, low=1.08, close=1.09)  # red
        cur = make_bar(open=1.085, high=1.115, low=1.085, close=1.105)  # green engulfs
        assert is_engulfing(prev, cur, "bullish") is True
        assert is_engulfing(prev, cur, "auto") is True
        assert is_engulfing(prev, cur, "bearish") is False

    def test_bearish_engulfing(self) -> None:
        prev = make_bar(open=1.08, high=1.10, low=1.075, close=1.095)  # green
        cur = make_bar(open=1.10, high=1.10, low=1.07, close=1.075)  # red engulfs
        assert is_engulfing(prev, cur, "bearish") is True
        assert is_engulfing(prev, cur, "auto") is True
        assert is_engulfing(prev, cur, "bullish") is False

    def test_not_engulfing_when_body_smaller(self) -> None:
        prev = make_bar(open=1.10, high=1.12, low=1.08, close=1.085)  # red, big body
        cur = make_bar(open=1.087, high=1.10, low=1.087, close=1.093)  # green, small body inside
        assert is_engulfing(prev, cur, "auto") is False

    def test_not_engulfing_same_color(self) -> None:
        prev = make_bar(open=1.10, high=1.105, low=1.095, close=1.098)  # red
        cur = make_bar(open=1.097, high=1.108, low=1.095, close=1.107)  # green
        # Cur engulfs prev body, but doesn't trigger bullish-engulfing
        # if both bars overlap is not strict body-engulfing
        # Actually here: prev close=1.098, cur open=1.097 <= 1.098 OK
        #                prev open=1.10,  cur close=1.107 >= 1.10 OK
        # → is bullish engulfing. Adjusting test: make prev a green bar.
        prev = make_bar(open=1.095, high=1.105, low=1.090, close=1.098)  # green
        assert is_engulfing(prev, cur, "auto") is False  # both green = not engulfing


# ---------- is_pin_bar ----------


class TestIsPinBar:
    def test_lower_pin(self) -> None:
        # Body 1.00-1.005, lower wick to 0.97 = wick of 0.03, body 0.005 → ratio 6.0
        bar = make_bar(open=1.000, high=1.006, low=0.970, close=1.005)
        assert is_pin_bar(bar, min_wick_ratio=2.0) is True

    def test_upper_pin(self) -> None:
        bar = make_bar(open=1.000, high=1.030, low=0.999, close=1.005)
        assert is_pin_bar(bar, min_wick_ratio=2.0) is True

    def test_no_pin_balanced_wicks(self) -> None:
        # Body = 0.010 (open 1.00 to close 1.010), upper wick = 0.005, lower wick = 0.005
        # Neither wick reaches 2× body
        bar = make_bar(open=1.000, high=1.015, low=0.995, close=1.010)
        assert is_pin_bar(bar, min_wick_ratio=2.0) is False

    def test_zero_body_returns_false(self) -> None:
        # open == close: doji-like — use is_doji instead
        bar = make_bar(open=1.00, high=1.02, low=0.98, close=1.00)
        assert is_pin_bar(bar) is False

    def test_strict_threshold(self) -> None:
        # wick exactly 2× body — passes (>=)
        bar = make_bar(
            open=1.000, high=1.001, low=0.990, close=1.005
        )  # body=0.005, lower wick=0.010
        assert is_pin_bar(bar, min_wick_ratio=2.0) is True


# ---------- is_doji ----------


class TestIsDoji:
    def test_classic_doji(self) -> None:
        # Body 0.0001 (0.001%), range 0.001 → ratio 0.1
        bar = make_bar(open=1.000, high=1.001, low=0.999, close=1.0001)
        assert is_doji(bar) is True

    def test_zero_range_treated_as_doji(self) -> None:
        bar = make_bar(open=1.00, high=1.00, low=1.00, close=1.00)
        assert is_doji(bar) is True

    def test_solid_body_not_doji(self) -> None:
        bar = make_bar(open=1.00, high=1.012, low=0.998, close=1.010)
        assert is_doji(bar) is False

    def test_custom_threshold(self) -> None:
        # body/range = 0.5 / 1.0 = 50%
        bar = make_bar(open=1.00, high=1.50, low=0.50, close=1.50)
        assert is_doji(bar, max_body_ratio=0.4) is False
        assert is_doji(bar, max_body_ratio=0.6) is True


# ---------- is_inside_bar ----------


class TestIsInsideBar:
    def test_strict_containment(self) -> None:
        prev = make_bar(high=1.10, low=1.00)
        cur = make_bar(high=1.08, low=1.02)
        assert is_inside_bar(prev, cur) is True

    def test_equal_high_or_low_not_inside(self) -> None:
        prev = make_bar(high=1.10, low=1.00)
        cur = make_bar(high=1.10, low=1.05)
        assert is_inside_bar(prev, cur) is False

    def test_breakout(self) -> None:
        prev = make_bar(high=1.10, low=1.00)
        cur = make_bar(high=1.15, low=1.02)
        assert is_inside_bar(prev, cur) is False


# ---------- is_marubozu ----------


class TestIsMarubozu:
    def test_classic_marubozu(self) -> None:
        # Open=low, close=high — both wicks near zero
        bar = make_bar(open=1.00, high=1.10, low=1.00, close=1.10)
        assert is_marubozu(bar) is True

    def test_with_small_wicks_within_threshold(self) -> None:
        bar = make_bar(open=1.001, high=1.10, low=1.000, close=1.099)
        # range = 0.10, upper wick = 0.001 (1%), lower wick = 0.001 (1%) → both < 5%
        assert is_marubozu(bar, max_wick_ratio=0.05) is True

    def test_large_wicks_not_marubozu(self) -> None:
        bar = make_bar(open=1.00, high=1.20, low=0.90, close=1.10)
        # range = 0.30, body 0.10, upper wick 0.10 (33%), lower wick 0.10 (33%)
        assert is_marubozu(bar) is False

    def test_zero_range_not_marubozu(self) -> None:
        bar = make_bar(open=1.00, high=1.00, low=1.00, close=1.00)
        assert is_marubozu(bar) is False
