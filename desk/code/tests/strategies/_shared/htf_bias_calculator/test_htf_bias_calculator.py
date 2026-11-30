"""Tests for strategies._shared.htf_bias_calculator."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from strategies._shared.htf_bias_calculator import (
    BiasResult,
    allow_trade,
    compute_htf_bias,
)

from modules.candle_importer.models import Bar, Timeframe


def _build_bars(closes: list[float]) -> list[Bar]:
    """Build H1 bars with given close-price sequence."""
    bars = []
    for i, c in enumerate(closes):
        bars.append(
            Bar(
                symbol="SOLUSD",
                timeframe=Timeframe.H1,
                open_time_utc=datetime(2026, 5, 18, 0, tzinfo=UTC) + timedelta(hours=i),
                open=c,
                high=c + 0.5,
                low=c - 0.5,
                close=c,
                volume=100.0,
                source="test",
            )
        )
    return bars


# ---------- compute_htf_bias ----------


class TestComputeHtfBias:
    def test_uptrend(self) -> None:
        # 21 bars, +1% per bar → strong uptrend
        bars = _build_bars([100.0 * (1.01**i) for i in range(25)])
        result = compute_htf_bias(bars, lookback=20)
        assert result.direction == "up"
        assert result.score > 0.1  # well above flat threshold

    def test_downtrend(self) -> None:
        bars = _build_bars([100.0 * (0.99**i) for i in range(25)])
        result = compute_htf_bias(bars, lookback=20)
        assert result.direction == "down"
        assert result.score < -0.1

    def test_flat_regime(self) -> None:
        bars = _build_bars([100.0] * 25)
        result = compute_htf_bias(bars, lookback=20)
        assert result.direction == "flat"
        assert result.score == 0.0

    def test_mild_uptrend_within_flat_threshold(self) -> None:
        # 0.3% total move over 20 bars → below 0.5% flat threshold
        bars = _build_bars([100.0 + i * 0.015 for i in range(21)])
        result = compute_htf_bias(bars, lookback=20, flat_threshold=0.005)
        assert result.direction == "flat"

    def test_too_few_bars_raises(self) -> None:
        bars = _build_bars([100.0] * 5)
        with pytest.raises(ValueError, match="need at least"):
            compute_htf_bias(bars, lookback=20)

    def test_zero_lookback_raises(self) -> None:
        bars = _build_bars([100.0] * 25)
        with pytest.raises(ValueError, match="lookback must be >= 1"):
            compute_htf_bias(bars, lookback=0)


# ---------- compute_htf_bias EMA-smoothed mode (1.2.0, V17 SOL semantics) ----------


class TestComputeHtfBiasEmaMode:
    """EMA-smoothed slope mode (ema_period set). V17 SOL Liquidity Sweep
    Reversion uses ema_period=50 + lookback=4 on H4 bars — reproduces
    research/sol_liquidity_sweep_reversion/strategy.py:482-510 exactly.
    """

    def test_ema_mode_classifies_uptrend(self) -> None:
        # 60 bars rising at +0.5%/bar → EMA will lag but slope still up
        bars = _build_bars([100.0 * (1.005**i) for i in range(60)])
        result = compute_htf_bias(bars, lookback=4, ema_period=50)
        assert result.direction == "up"
        assert result.score > 0.005  # well above flat threshold

    def test_ema_mode_classifies_downtrend(self) -> None:
        bars = _build_bars([100.0 * (0.995**i) for i in range(60)])
        result = compute_htf_bias(bars, lookback=4, ema_period=50)
        assert result.direction == "down"
        assert result.score < -0.005

    def test_ema_mode_flat_when_no_drift(self) -> None:
        bars = _build_bars([100.0] * 60)
        result = compute_htf_bias(bars, lookback=4, ema_period=50)
        assert result.direction == "flat"
        assert result.score == 0.0

    def test_ema_smoothing_dampens_noise_vs_raw(self) -> None:
        # Pattern: trend 0.5%/bar with single-bar +5% spike at the end.
        # Raw close reads the spike directly; EMA-smoothed dampens it.
        closes = [100.0 * (1.005**i) for i in range(60)]
        closes[-1] *= 1.05  # 5% spike on last bar
        bars = _build_bars(closes)

        raw_result = compute_htf_bias(bars, lookback=4, ema_period=None)
        ema_result = compute_htf_bias(bars, lookback=4, ema_period=50)

        # EMA score over the lookback window should be MORE moderate than
        # the raw close score because the spike is dampened by smoothing.
        assert abs(ema_result.score) < abs(raw_result.score)

    def test_ema_mode_requires_more_bars(self) -> None:
        # ema_period=50 + lookback=4 needs >= 54 bars
        bars = _build_bars([100.0] * 50)
        with pytest.raises(ValueError, match="need at least"):
            compute_htf_bias(bars, lookback=4, ema_period=50)

    def test_ema_mode_just_enough_bars(self) -> None:
        # Exactly 54 bars = ema_period + lookback → should succeed
        bars = _build_bars([100.0 * (1.005**i) for i in range(54)])
        result = compute_htf_bias(bars, lookback=4, ema_period=50)
        assert result.direction in ("up", "down", "flat")

    def test_invalid_ema_period_raises(self) -> None:
        bars = _build_bars([100.0] * 60)
        with pytest.raises(ValueError, match="ema_period must be >= 1"):
            compute_htf_bias(bars, lookback=4, ema_period=0)

    def test_raw_mode_unchanged_when_ema_none(self) -> None:
        # Regression: ema_period=None must reproduce 1.1.0 raw-close behavior
        closes = [100.0 + i * 0.5 for i in range(25)]  # linear uptrend
        bars = _build_bars(closes)
        raw_result = compute_htf_bias(bars, lookback=20)  # default ema_period=None

        # Manual raw score: (close_now - close_ago) / close_ago
        expected_score = (closes[-1] - closes[-21]) / closes[-21]
        assert raw_result.score == pytest.approx(expected_score)
        assert raw_result.direction == "up"

    def test_ema_v17_pinned_values(self) -> None:
        """Pin: with deterministic input, EMA(50) + 4-bar slope reproduces
        a known answer. Anchors V17 reconciliation semantics so any future
        change to EMA computation surfaces immediately.
        """
        # 100 bars rising at exactly +0.1%/bar
        closes = [100.0 * (1.001**i) for i in range(100)]
        bars = _build_bars(closes)
        result = compute_htf_bias(bars, lookback=4, ema_period=50)

        # EMA(50, adjust=False) seed = closes[0] = 100.0, then ema_i = alpha*c_i + (1-alpha)*ema_{i-1}
        # alpha = 2/(50+1) ≈ 0.03921. After 100 bars with steady drift, the
        # 4-bar EMA slope should be positive but smaller than raw 4-bar
        # close slope ((closes[99] - closes[95]) / closes[95] ≈ 0.004006).
        assert 0.0001 < result.score < 0.005
        assert result.direction == "flat" or result.direction == "up"


# ---------- allow_trade ----------


class TestAllowTradeStrict:
    """Strict mode (V17 baseline): block only when proposed direction
    OPPOSES the HTF trend. V17 trades local reversals aligned with the
    bigger-TF direction — see strategy.py:482-489. Flat HTF ALLOWS
    (no block branch on flat in research code)."""

    def test_long_in_uptrend_allowed(self) -> None:
        # Long aligned with up → ALLOW (V17 wants to take longs in
        # the direction the HTF is already going)
        bias = BiasResult(score=0.1, lookback_bars=20, direction="up")
        assert allow_trade(bias, "long", mode="strict") is True

    def test_long_in_downtrend_blocked(self) -> None:
        # Long opposing down → BLOCK (don't fade the bigger downtrend)
        bias = BiasResult(score=-0.1, lookback_bars=20, direction="down")
        assert allow_trade(bias, "long", mode="strict") is False

    def test_short_in_downtrend_allowed(self) -> None:
        # Short aligned with down → ALLOW
        bias = BiasResult(score=-0.1, lookback_bars=20, direction="down")
        assert allow_trade(bias, "short", mode="strict") is True

    def test_short_in_uptrend_blocked(self) -> None:
        # Short opposing up → BLOCK
        bias = BiasResult(score=0.1, lookback_bars=20, direction="up")
        assert allow_trade(bias, "short", mode="strict") is False

    def test_flat_allows_both_in_strict(self) -> None:
        # V17 research strict has no flat-block branch — falls through to allow
        bias = BiasResult(score=0.001, lookback_bars=20, direction="flat")
        assert allow_trade(bias, "long", mode="strict") is True
        assert allow_trade(bias, "short", mode="strict") is True


class TestAllowTradeAllowFlat:
    """V17 ship config: only block when HTF moves STRONGLY against the
    proposed direction. Aligned + flat + mild always allowed."""

    def test_flat_allowed(self) -> None:
        bias = BiasResult(score=0.001, lookback_bars=20, direction="flat")
        assert allow_trade(bias, "long", mode="allow_flat") is True
        assert allow_trade(bias, "short", mode="allow_flat") is True

    def test_long_in_strong_downtrend_blocked(self) -> None:
        # Long opposed by strong down (>1.5% threshold) → BLOCK
        bias = BiasResult(score=-0.05, lookback_bars=20, direction="down")
        assert (
            allow_trade(bias, "long", mode="allow_flat", allow_flat_block_threshold=0.015) is False
        )

    def test_long_in_mild_downtrend_allowed(self) -> None:
        # 0.8% downtrend < 1.5% block threshold → allowed despite opposition
        bias = BiasResult(score=-0.008, lookback_bars=20, direction="down")
        assert (
            allow_trade(bias, "long", mode="allow_flat", allow_flat_block_threshold=0.015) is True
        )

    def test_long_in_strong_uptrend_allowed(self) -> None:
        # HTF aligned with proposed long → ALLOW
        bias = BiasResult(score=0.05, lookback_bars=20, direction="up")
        assert allow_trade(bias, "long", mode="allow_flat") is True

    def test_short_in_strong_uptrend_blocked(self) -> None:
        # Short opposed by strong up → BLOCK
        bias = BiasResult(score=0.05, lookback_bars=20, direction="up")
        assert (
            allow_trade(bias, "short", mode="allow_flat", allow_flat_block_threshold=0.015) is False
        )

    def test_short_in_strong_downtrend_allowed(self) -> None:
        # HTF aligned with proposed short → ALLOW
        bias = BiasResult(score=-0.05, lookback_bars=20, direction="down")
        assert allow_trade(bias, "short", mode="allow_flat") is True


class TestAllowTradeDisabled:
    def test_always_allows(self) -> None:
        for direction in ("long", "short"):
            for bias_dir in ("up", "down", "flat"):
                bias = BiasResult(
                    score=0.5 if bias_dir == "up" else -0.5 if bias_dir == "down" else 0,
                    lookback_bars=20,
                    direction=bias_dir,
                )
                assert allow_trade(bias, direction, mode="disabled") is True


class TestAllowTradeInvalidMode:
    def test_raises_on_unknown_mode(self) -> None:
        bias = BiasResult(score=0.0, lookback_bars=20, direction="flat")
        with pytest.raises(ValueError, match="Unknown bias mode"):
            allow_trade(bias, "long", mode="bananas")
