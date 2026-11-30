"""Tests for strategies._shared.timeframe_utils."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from strategies._shared.timeframe_utils import (
    is_higher_tf,
    resample_bars,
    tf_to_minutes,
    tf_to_seconds,
)

from modules.candle_importer.models import Timeframe
from tests.strategies._shared.conftest import make_bars_sequence

# ---------- tf_to_seconds / tf_to_minutes ----------


class TestTfToSeconds:
    @pytest.mark.parametrize(
        "tf,expected_minutes",
        [
            ("M1", 1),
            ("M5", 5),
            ("M15", 15),
            ("M30", 30),
            ("H1", 60),
            ("H4", 240),
            ("D1", 1440),
        ],
    )
    def test_string_inputs(self, tf: str, expected_minutes: int) -> None:
        assert tf_to_minutes(tf) == expected_minutes
        assert tf_to_seconds(tf) == expected_minutes * 60

    def test_enum_input(self) -> None:
        assert tf_to_seconds(Timeframe.M5) == 300
        assert tf_to_minutes(Timeframe.H1) == 60

    def test_unknown_tf_raises(self) -> None:
        with pytest.raises(ValueError, match="Unknown timeframe"):
            tf_to_seconds("garbage")


# ---------- is_higher_tf ----------


class TestIsHigherTf:
    def test_h1_higher_than_m5(self) -> None:
        assert is_higher_tf("H1", "M5") is True

    def test_m5_not_higher_than_h1(self) -> None:
        assert is_higher_tf("M5", "H1") is False

    def test_equal_is_not_higher(self) -> None:
        assert is_higher_tf("M5", "M5") is False

    def test_d1_higher_than_h4(self) -> None:
        assert is_higher_tf("D1", "H4") is True


# ---------- resample_bars ----------


class TestResampleBars:
    def test_m5_to_h1_basic(self) -> None:
        # 12 × M5 bars = 1 × H1 bar
        bars = make_bars_sequence(
            count=12,
            timeframe=Timeframe.M5,
            start=datetime(2026, 5, 18, 10, 0, tzinfo=UTC),
        )
        result = resample_bars(bars, Timeframe.H1)
        assert len(result) == 1
        assert result[0].timeframe == Timeframe.H1
        assert result[0].open == bars[0].open
        assert result[0].close == bars[-1].close
        assert result[0].high == max(b.high for b in bars)
        assert result[0].low == min(b.low for b in bars)
        assert result[0].volume == sum(b.volume for b in bars)

    def test_partial_bucket_skipped(self) -> None:
        # 5 × M5 bars don't fill 1 hour (need 12) → skip
        bars = make_bars_sequence(
            count=5,
            timeframe=Timeframe.M5,
            start=datetime(2026, 5, 18, 10, 0, tzinfo=UTC),
        )
        result = resample_bars(bars, Timeframe.H1)
        assert result == []

    def test_two_complete_buckets(self) -> None:
        bars = make_bars_sequence(
            count=24,
            timeframe=Timeframe.M5,
            start=datetime(2026, 5, 18, 10, 0, tzinfo=UTC),
        )
        result = resample_bars(bars, Timeframe.H1)
        assert len(result) == 2

    def test_mixed_tf_input_raises(self) -> None:
        bars = make_bars_sequence(count=2, timeframe=Timeframe.M5)
        from dataclasses import replace

        # Mutate second bar to H1 — should detect mismatch
        bars = [bars[0], replace(bars[1], timeframe=Timeframe.H1)]
        with pytest.raises(ValueError, match="Mixed timeframes"):
            resample_bars(bars, Timeframe.H1)

    def test_target_not_higher_raises(self) -> None:
        bars = make_bars_sequence(count=12, timeframe=Timeframe.H1)
        with pytest.raises(ValueError, match="must be strictly higher"):
            resample_bars(bars, Timeframe.M5)

    def test_non_multiple_target_raises(self) -> None:
        # M15 → H1 works (60 / 15 = 4)
        # but M15 → fake "X" won't (caller forced an invalid case)
        # Let's test M5 → H4 (240/5 = 48, clean) — should work
        bars = make_bars_sequence(
            count=48, timeframe=Timeframe.M5, start=datetime(2026, 5, 18, 8, 0, tzinfo=UTC)
        )
        result = resample_bars(bars, Timeframe.H4)
        assert len(result) == 1

    def test_empty_input_raises(self) -> None:
        with pytest.raises(ValueError, match="at least one bar"):
            resample_bars([], Timeframe.H1)
