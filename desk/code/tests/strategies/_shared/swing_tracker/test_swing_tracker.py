"""Tests for strategies._shared.swing_tracker."""

from __future__ import annotations

from dataclasses import replace

import pytest
from strategies._shared.swing_tracker import (
    SwingTracker,
    find_swings,
)

from tests.strategies._shared.conftest import make_bars_sequence


def _vary_high_low(bars: list, idx: int, high: float, low: float):
    """Helper to set a bar's high/low for swing scenarios."""
    bars[idx] = replace(bars[idx], high=high, low=low)


# ---------- find_swings ----------


class TestFindSwings:
    def test_no_swings_in_flat_sequence(self) -> None:
        bars = make_bars_sequence(count=21, drift_per_bar=0.0)  # exactly same range
        # All bars have identical OHLC pattern; no swing because no strict inequality
        result = find_swings(bars, window=5)
        # In our make_bars_sequence helper bars are identical → no strict-greater bars
        assert result.highs == []
        assert result.lows == []

    def test_classic_swing_high(self) -> None:
        # Build 11 bars: bars[5] should be the swing high
        bars = make_bars_sequence(count=11, drift_per_bar=0.0)
        # Bump bars[5].high to make it strictly higher than all 5 each side
        bars = list(bars)
        _vary_high_low(bars, 5, high=1.5, low=0.5)
        result = find_swings(bars, window=5)
        assert len(result.highs) == 1
        assert result.highs[0].bar_index == 5
        assert result.highs[0].price == 1.5

    def test_classic_swing_low(self) -> None:
        bars = make_bars_sequence(count=11, drift_per_bar=0.0)
        bars = list(bars)
        _vary_high_low(bars, 5, high=0.5, low=0.3)  # low lower than surrounding
        result = find_swings(bars, window=5)
        assert len(result.lows) == 1
        assert result.lows[0].bar_index == 5
        assert result.lows[0].price == 0.3

    def test_no_swings_at_edges(self) -> None:
        # Build 11 bars, bump bars[0] (edge — needs window bars before it)
        bars = list(make_bars_sequence(count=11, drift_per_bar=0.0))
        _vary_high_low(bars, 0, high=99.0, low=0.5)
        result = find_swings(bars, window=5)
        # bars[0] not eligible — no swing detected
        assert result.highs == []

    def test_short_sequence_returns_empty(self) -> None:
        bars = make_bars_sequence(count=5)  # need 2*5+1 = 11
        result = find_swings(bars, window=5)
        assert result.highs == []
        assert result.lows == []

    def test_window_zero_raises(self) -> None:
        bars = make_bars_sequence(count=10)
        with pytest.raises(ValueError, match="window must be >= 1"):
            find_swings(bars, window=0)

    def test_swing_set_query_methods(self) -> None:
        bars = list(make_bars_sequence(count=21))
        _vary_high_low(bars, 5, high=2.0, low=0.5)
        _vary_high_low(bars, 15, high=3.0, low=0.5)
        result = find_swings(bars, window=5)
        assert len(result.highs) == 2
        assert result.latest_high().bar_index == 15
        assert len(result.highs_before(10)) == 1
        assert result.highs_before(10)[0].bar_index == 5


# ---------- SwingTracker (incremental) ----------


class TestSwingTracker:
    def test_matches_batch_find_swings(self) -> None:
        """Incremental tracker should produce same result as batch find_swings."""
        bars = list(make_bars_sequence(count=21))
        _vary_high_low(bars, 5, high=2.0, low=0.5)
        _vary_high_low(bars, 15, high=3.0, low=0.5)

        tracker = SwingTracker(window=5)
        for b in bars:
            tracker.update(b)

        batch = find_swings(bars, window=5)
        assert [s.bar_index for s in tracker.swings.highs] == [s.bar_index for s in batch.highs]
        assert [s.price for s in tracker.swings.highs] == [s.price for s in batch.highs]

    def test_swings_appear_after_confirmation_window(self) -> None:
        """Swing at bar i only confirmed after window bars on each side."""
        bars = list(make_bars_sequence(count=21))
        _vary_high_low(bars, 5, high=2.0, low=0.5)
        tracker = SwingTracker(window=5)
        # Feed first 10 bars (bar 5 has only 4 bars after it — not yet confirmed)
        for b in bars[:10]:
            tracker.update(b)
        # Not yet confirmed: only 4 bars after bar 5
        assert tracker.swings.highs == []
        # Feed one more — now bar 5 has 5 bars after, confirmation happens
        tracker.update(bars[10])
        assert len(tracker.swings.highs) == 1
        assert tracker.swings.highs[0].bar_index == 5

    def test_window_zero_raises(self) -> None:
        with pytest.raises(ValueError, match="window must be >= 1"):
            SwingTracker(window=0)


# ---------- strict_side="either" (sub-7L audit fix V4) ----------


class TestStrictSideEither:
    """V17 SOL research semantic: center is max of window AND strictly
    greater than at least ONE side. Ties allowed on the other side.
    Recognizes flat-top swings the strict "both" mode rejects."""

    def test_flat_top_left_tie_recognized_as_swing(self) -> None:
        """Two bars tie for the high on the LEFT side of the center,
        right side is clearly lower → strict_side="either" finds it,
        strict_side="both" doesn't."""
        bars = list(make_bars_sequence(count=11))
        # Create a flat-top: bars 4 + 5 both at 2.0 high, surrounding lower.
        # Center i=5, left bar i=4 also at 2.0 (tie). Right side all lower.
        _vary_high_low(bars, 4, high=2.0, low=0.5)
        _vary_high_low(bars, 5, high=2.0, low=0.5)
        # strict "both": bar 5 has bar 4 at equal high → not a swing
        result_strict = find_swings(bars, window=2, strict_side="both")
        # Neither bar 4 nor bar 5 should appear (both tied)
        assert all(s.bar_index not in (4, 5) for s in result_strict.highs)
        # strict "either": bar 5 IS max of window AND strictly higher than
        # right-side max → counts as swing high
        result_either = find_swings(bars, window=2, strict_side="either")
        either_indices = [s.bar_index for s in result_either.highs]
        assert 5 in either_indices

    def test_flat_top_right_tie_also_recognized(self) -> None:
        """Same as above but tie on the RIGHT side."""
        bars = list(make_bars_sequence(count=11))
        _vary_high_low(bars, 5, high=2.0, low=0.5)
        _vary_high_low(bars, 6, high=2.0, low=0.5)
        result_either = find_swings(bars, window=2, strict_side="either")
        either_indices = [s.bar_index for s in result_either.highs]
        # bar 5 should be a swing: max of window, strictly higher than left side
        assert 5 in either_indices

    def test_flat_top_both_sides_tie_still_rejected(self) -> None:
        """Even strict_side="either" rejects when BOTH sides tie."""
        bars = list(make_bars_sequence(count=11))
        # Make 3 bars tie at the max — center has tie on both sides
        _vary_high_low(bars, 4, high=2.0, low=0.5)
        _vary_high_low(bars, 5, high=2.0, low=0.5)
        _vary_high_low(bars, 6, high=2.0, low=0.5)
        result_either = find_swings(bars, window=2, strict_side="either")
        # No swing high at 5 — neither side strictly lower
        either_indices = [s.bar_index for s in result_either.highs]
        assert 5 not in either_indices

    def test_either_falls_back_to_strict_for_clean_peaks(self) -> None:
        """A clean strict-peak should be found in both modes."""
        bars = list(make_bars_sequence(count=11))
        _vary_high_low(bars, 5, high=2.0, low=0.5)
        # No ties; clean isolated peak
        result_strict = find_swings(bars, window=2, strict_side="both")
        result_either = find_swings(bars, window=2, strict_side="either")
        assert [s.bar_index for s in result_strict.highs] == [
            s.bar_index for s in result_either.highs
        ]

    def test_flat_bottom_swing_low_either(self) -> None:
        """Mirror test for swing low with left-tie."""
        bars = list(make_bars_sequence(count=11))
        _vary_high_low(bars, 4, high=1.5, low=0.1)
        _vary_high_low(bars, 5, high=1.5, low=0.1)
        result_either = find_swings(bars, window=2, strict_side="either")
        either_lows = [s.bar_index for s in result_either.lows]
        assert 5 in either_lows

    def test_invalid_strict_side_raises(self) -> None:
        bars = list(make_bars_sequence(count=11))
        with pytest.raises(ValueError, match="strict_side must be"):
            find_swings(bars, window=2, strict_side="left_only")  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="strict_side must be"):
            SwingTracker(window=2, strict_side="bananas")  # type: ignore[arg-type]

    def test_tracker_either_matches_batch(self) -> None:
        """Incremental tracker with strict_side="either" must match batch."""
        bars = list(make_bars_sequence(count=21))
        _vary_high_low(bars, 5, high=2.0, low=0.5)
        _vary_high_low(bars, 6, high=2.0, low=0.5)
        _vary_high_low(bars, 10, high=2.5, low=0.5)

        tracker = SwingTracker(window=3, strict_side="either")
        for b in bars:
            tracker.update(b)
        batch = find_swings(bars, window=3, strict_side="either")
        assert [s.bar_index for s in tracker.swings.highs] == [s.bar_index for s in batch.highs]
