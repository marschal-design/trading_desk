"""Tests for strategies._shared.bos_detector."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from strategies._shared.bos_detector import detect_bos
from strategies._shared.swing_tracker import Swing, SwingSet

from tests.strategies._shared.conftest import make_bar


def _swing_set(highs: list | None = None, lows: list | None = None) -> SwingSet:
    return SwingSet(highs=highs or [], lows=lows or [])


# ---------- detect_bos ----------


class TestDetectBos:
    def test_bullish_bos(self) -> None:
        # Last bar close > swing high
        bars = [
            make_bar(close=1.05),
            make_bar(close=1.07),
            make_bar(close=1.12),  # closes above swing high 1.10
        ]
        swings = _swing_set(
            highs=[
                Swing(bar_index=0, time=datetime(2026, 5, 18, tzinfo=UTC), price=1.10, kind="high")
            ]
        )
        result = detect_bos(bars, swings, direction="bullish")
        assert result is not None
        assert result.direction == "bullish"
        assert result.break_price == 1.12
        assert result.swing_price == 1.10
        assert result.break_bar_index == 2
        assert result.swing_bar_index == 0

    def test_bearish_bos(self) -> None:
        bars = [
            make_bar(close=1.05),
            make_bar(close=0.98),
            make_bar(close=0.92),
        ]
        swings = _swing_set(
            lows=[
                Swing(bar_index=0, time=datetime(2026, 5, 18, tzinfo=UTC), price=0.95, kind="low")
            ]
        )
        result = detect_bos(bars, swings, direction="bearish")
        assert result is not None
        assert result.direction == "bearish"
        assert result.break_price == 0.92

    def test_no_bos_when_close_doesnt_exceed(self) -> None:
        bars = [make_bar(close=1.05), make_bar(close=1.08)]
        swings = _swing_set(
            highs=[
                Swing(bar_index=0, time=datetime(2026, 5, 18, tzinfo=UTC), price=1.10, kind="high")
            ]
        )
        assert detect_bos(bars, swings, direction="bullish") is None

    def test_no_bos_with_empty_swings(self) -> None:
        bars = [make_bar(close=1.10)]
        assert detect_bos(bars, _swing_set(), direction="auto") is None

    def test_swing_at_current_bar_skipped(self) -> None:
        """The current bar's own swing (if any) shouldn't be a BOS reference."""
        bars = [make_bar(close=1.05), make_bar(close=1.20)]
        swings = _swing_set(
            highs=[
                Swing(bar_index=1, time=datetime(2026, 5, 18, tzinfo=UTC), price=1.10, kind="high")
            ]
        )
        # Swing is AT the breakout bar — should be ignored
        assert detect_bos(bars, swings, direction="bullish") is None

    def test_auto_returns_most_recent_break(self) -> None:
        bars = [make_bar(close=1.05), make_bar(close=1.15)]
        swings = _swing_set(
            highs=[
                Swing(bar_index=0, time=datetime(2026, 5, 18, tzinfo=UTC), price=1.10, kind="high")
            ],
            lows=[
                Swing(bar_index=0, time=datetime(2026, 5, 18, tzinfo=UTC), price=0.90, kind="low")
            ],
        )
        # Close 1.15 breaks high (1.10) but not low (0.90)
        result = detect_bos(bars, swings, direction="auto")
        assert result is not None
        assert result.direction == "bullish"

    def test_empty_bars_raises(self) -> None:
        with pytest.raises(ValueError, match="at least one bar"):
            detect_bos([], _swing_set())

    def test_picks_most_recent_broken_swing(self) -> None:
        """If multiple swings are broken, pick the most recent one."""
        bars = [make_bar(close=1.20)]
        swings = _swing_set(
            highs=[
                Swing(
                    bar_index=-3, time=datetime(2026, 5, 18, tzinfo=UTC), price=1.05, kind="high"
                ),
                Swing(
                    bar_index=-2, time=datetime(2026, 5, 18, tzinfo=UTC), price=1.10, kind="high"
                ),
                Swing(
                    bar_index=-1, time=datetime(2026, 5, 18, tzinfo=UTC), price=1.15, kind="high"
                ),
            ]
        )
        result = detect_bos(bars, swings, direction="bullish")
        assert result is not None
        assert result.swing_price == 1.15  # most recent


# ---------- Anti-pattern filters (sub-7L audit fix V6) ----------


class TestAntiPatternFilters:
    """V17 SOL semantics: optional bar-shape filters that reject
    low-conviction or overextended breaks."""

    def _build_breaking_bar(
        self,
        *,
        open_: float = 1.10,
        high: float = 1.20,
        low: float = 1.09,
        close: float = 1.18,
    ):
        return make_bar(open=open_, high=high, low=low, close=close)

    def _swings(self):
        return _swing_set(
            highs=[
                Swing(
                    bar_index=-3, time=datetime(2026, 5, 18, tzinfo=UTC), price=1.15, kind="high"
                ),
            ]
        )

    def test_displacement_filter_rejects_small_bar(self) -> None:
        """bar range = 0.005, atr = 0.05, displacement min mult 1.0 →
        range < 1.0 × 0.05 → reject."""
        bar = self._build_breaking_bar(open_=1.18, high=1.181, low=1.176, close=1.180)
        # close 1.180 > swing 1.15 → would be BOS without filter
        result_no_filter = detect_bos([bar], self._swings(), direction="bullish")
        assert result_no_filter is not None
        # With displacement filter
        result_with = detect_bos(
            [bar],
            self._swings(),
            direction="bullish",
            atr=0.05,
            min_displacement_atr_mult=1.0,
        )
        assert result_with is None

    def test_displacement_filter_passes_large_bar(self) -> None:
        bar = self._build_breaking_bar(open_=1.10, high=1.21, low=1.10, close=1.20)
        # range = 0.11 > 1.0 × 0.05 → passes displacement
        result = detect_bos(
            [bar],
            self._swings(),
            direction="bullish",
            atr=0.05,
            min_displacement_atr_mult=1.0,
        )
        assert result is not None

    def test_max_range_filter_rejects_overextended_bar(self) -> None:
        """bar range = 0.30, atr = 0.05, max range mult 2.0 → range
        > 2.0 × 0.05 = 0.10 → reject."""
        bar = self._build_breaking_bar(open_=1.05, high=1.35, low=1.05, close=1.20)
        result = detect_bos(
            [bar],
            self._swings(),
            direction="bullish",
            atr=0.05,
            max_range_atr_mult=2.0,
        )
        assert result is None

    def test_body_cover_filter_rejects_wick_only_break(self) -> None:
        """close just barely past swing 1.15, body small → body × 0.5
        wouldn't cover the 'beyond' distance."""
        # open 1.17, close 1.151 → body 0.019, beyond 0.001 < 0.5 × 0.019
        bar = self._build_breaking_bar(open_=1.17, high=1.20, low=1.149, close=1.151)
        result = detect_bos(
            [bar],
            self._swings(),
            direction="bullish",
            atr=0.05,
            min_body_pct_beyond=0.5,
        )
        assert result is None

    def test_body_cover_filter_passes_strong_break(self) -> None:
        """Big body that covers well past the swing."""
        # open 1.14, close 1.20 → body 0.06, beyond 0.05; 0.5 × 0.06 = 0.03
        # beyond 0.05 ≥ 0.03 → passes
        bar = self._build_breaking_bar(open_=1.14, high=1.21, low=1.13, close=1.20)
        result = detect_bos(
            [bar],
            self._swings(),
            direction="bullish",
            atr=0.05,
            min_body_pct_beyond=0.5,
        )
        assert result is not None

    def test_no_filters_no_atr_unchanged_behavior(self) -> None:
        """If no anti-pattern params set, atr is not required."""
        bar = self._build_breaking_bar()
        result = detect_bos([bar], self._swings(), direction="bullish")
        assert result is not None

    def test_anti_pattern_set_without_atr_raises(self) -> None:
        bar = self._build_breaking_bar()
        with pytest.raises(ValueError, match="require atr"):
            detect_bos(
                [bar],
                self._swings(),
                direction="bullish",
                min_displacement_atr_mult=1.0,  # atr=None
            )

    def test_v17_full_combo_rejects_chop_passes_proper(self) -> None:
        """All three V17 filters combined (1.0, 2.0, 0.5)."""
        # Chop bar: small range
        chop = self._build_breaking_bar(open_=1.18, high=1.181, low=1.176, close=1.180)
        assert (
            detect_bos(
                [chop],
                self._swings(),
                direction="bullish",
                atr=0.05,
                min_displacement_atr_mult=1.0,
                max_range_atr_mult=2.0,
                min_body_pct_beyond=0.5,
            )
            is None
        )

        # Proper bar: solid range + body covers beyond
        proper = self._build_breaking_bar(open_=1.12, high=1.21, low=1.11, close=1.20)
        result = detect_bos(
            [proper],
            self._swings(),
            direction="bullish",
            atr=0.05,
            min_displacement_atr_mult=1.0,
            max_range_atr_mult=2.0,
            min_body_pct_beyond=0.5,
        )
        assert result is not None
        assert result.direction == "bullish"
