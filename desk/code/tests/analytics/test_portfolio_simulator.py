"""Tests for analytics.portfolio_simulator (Phase 7i — P11).

Acceptance criteria from PHASE7_PLATFORM_HARDENING.md §P11:
  1. Single-strategy simulation matches direct backtest
  2. Multi-strategy simulation produces correlated curves
  3. CLI / Python API documented (covered by module docstrings + tests)
  4. 3 uncorrelated strats produce expected sqrt-N variance reduction
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from math import sqrt

import numpy as np
import pandas as pd
import pytest

from analytics.portfolio_simulator import (
    StrategyTrack,
    hash_inputs,
    simulate_portfolio,
)

# ---------- Test helpers ----------


def _trades_df(
    *,
    start: datetime,
    n: int,
    r_values: list[float],
    interval_days: int = 7,
) -> pd.DataFrame:
    """Build a synthetic trades DataFrame. One trade every `interval_days`."""
    if len(r_values) != n:
        raise ValueError("r_values length must match n")
    rows = []
    for i in range(n):
        et = start + timedelta(days=i * interval_days)
        xt = et + timedelta(hours=12)
        rows.append({"entry_time": et, "exit_time": xt, "r_net": r_values[i]})
    return pd.DataFrame(rows)


# ---------- StrategyTrack validation ----------


class TestStrategyTrackValidation:
    def test_missing_column_raises(self) -> None:
        df = pd.DataFrame(
            {"entry_time": [datetime.now(tz=UTC)], "exit_time": [datetime.now(tz=UTC)]}
        )
        # missing r_net
        with pytest.raises(ValueError, match="missing required columns"):
            StrategyTrack(name="x", trades=df)

    def test_empty_trades_ok(self) -> None:
        df = pd.DataFrame(columns=["entry_time", "exit_time", "r_net"])
        # No exception — empty is valid input
        StrategyTrack(name="x", trades=df)


# ---------- Single-strategy result matches direct backtest ----------


class TestSingleStrategyMatchesBacktest:
    def test_total_r_matches_sum_of_r_net(self) -> None:
        """Acceptance #1: single-strategy aggregate total R equals the
        plain sum of trade r_net values."""
        start = datetime(2024, 1, 1, tzinfo=UTC)
        r_values = [+0.5, -1.0, +2.0, -0.3, +1.5]
        track = StrategyTrack(
            name="v17",
            trades=_trades_df(start=start, n=5, r_values=r_values),
        )
        result = simulate_portfolio([track])
        # Aggregate curve final value = sum of r_net
        assert result.aggregate_curve.iloc[-1] == pytest.approx(sum(r_values))
        # Per-strategy curve final value also matches
        assert result.per_strategy_curves["v17"].iloc[-1] == pytest.approx(sum(r_values))

    def test_single_strategy_correlation_is_trivial(self) -> None:
        start = datetime(2024, 1, 1, tzinfo=UTC)
        track = StrategyTrack(
            name="v17",
            trades=_trades_df(start=start, n=3, r_values=[1.0, 1.0, 1.0]),
        )
        result = simulate_portfolio([track])
        assert result.correlation_matrix.shape == (1, 1)
        assert result.correlation_matrix.iloc[0, 0] == 1.0
        assert "Only one strategy" in " ".join(result.notes)

    def test_single_negative_strategy_dd_is_positive(self) -> None:
        """Drawdown should always be reported as a positive number (R units lost)."""
        start = datetime(2024, 1, 1, tzinfo=UTC)
        track = StrategyTrack(
            name="losing",
            trades=_trades_df(start=start, n=4, r_values=[+1.0, +2.0, -5.0, +0.5]),
        )
        result = simulate_portfolio([track])
        # Peak was +3.0 (after 2 trades), trough -2.0 (after 3rd) → DD = 5.0
        assert result.max_combined_dd_r == pytest.approx(5.0, abs=1e-6)
        assert result.max_dd_window is not None


# ---------- Multi-strategy correlation + sqrt-N variance ----------


class TestMultiStrategy:
    def test_correlated_strats_produce_correlation_matrix(self) -> None:
        """Acceptance #2: multi-strategy run produces correlated curves."""
        start = datetime(2024, 1, 1, tzinfo=UTC)
        # Two strategies with PERFECTLY correlated monthly R
        r_a = [1.0, -1.0, 2.0, -0.5, 1.5, 0.0]
        r_b = [r * 2 for r in r_a]  # 2x amplitude, perfectly correlated
        t_a = StrategyTrack(
            name="A", trades=_trades_df(start=start, n=6, r_values=r_a, interval_days=30)
        )
        t_b = StrategyTrack(
            name="B", trades=_trades_df(start=start, n=6, r_values=r_b, interval_days=30)
        )
        result = simulate_portfolio([t_a, t_b])
        # Correlation A↔B should be ≈ +1
        corr_ab = result.correlation_matrix.loc["A", "B"]
        assert corr_ab == pytest.approx(1.0, abs=0.01)

    def test_anti_correlated_strats(self) -> None:
        start = datetime(2024, 1, 1, tzinfo=UTC)
        r_a = [1.0, -1.0, 2.0, -0.5, 1.5, 0.0]
        r_b = [-r for r in r_a]
        t_a = StrategyTrack(
            name="A", trades=_trades_df(start=start, n=6, r_values=r_a, interval_days=30)
        )
        t_b = StrategyTrack(
            name="B", trades=_trades_df(start=start, n=6, r_values=r_b, interval_days=30)
        )
        result = simulate_portfolio([t_a, t_b])
        corr_ab = result.correlation_matrix.loc["A", "B"]
        assert corr_ab == pytest.approx(-1.0, abs=0.01)
        # Aggregate sums should net to zero
        assert result.aggregate_curve.iloc[-1] == pytest.approx(0.0, abs=1e-6)

    def test_three_uncorrelated_strats_reduce_variance(self) -> None:
        """Acceptance #4: 3 uncorrelated strats reduce portfolio variance
        toward 1/N of individual variance (sqrt-N effect).

        Generate 3 strategies with independent Gaussian monthly R, all same
        mean+std. Portfolio variance should be approximately var/3 (sum of
        N independent variances = N × individual variance; portfolio var
        per strategy = total/N²; here we sum so std_total = std × √N and
        std_per_strat_equivalent = std × √N / N = std / √N).

        Test the variance-of-aggregate relationship directly: var(A+B+C)
        ≈ var(A) + var(B) + var(C) when uncorrelated.
        """
        rng = np.random.default_rng(seed=42)
        n_months = 60  # 5 years monthly samples — enough for stable variance
        tracks = []
        per_strategy_monthly_std = []
        start = datetime(2020, 1, 1, tzinfo=UTC)
        for name in ["A", "B", "C"]:
            # One trade per month with random r_net
            monthly_r = rng.normal(loc=0.5, scale=1.0, size=n_months)
            per_strategy_monthly_std.append(float(np.std(monthly_r, ddof=1)))
            tracks.append(
                StrategyTrack(
                    name=name,
                    trades=_trades_df(
                        start=start,
                        n=n_months,
                        r_values=list(monthly_r),
                        interval_days=30,
                    ),
                )
            )

        result = simulate_portfolio(tracks)

        # Pairwise correlations should all be near zero (independent draws)
        corr = result.correlation_matrix
        off_diag = [corr.loc[a, b] for a in ["A", "B", "C"] for b in ["A", "B", "C"] if a < b]
        for c in off_diag:
            assert abs(c) < 0.30, f"unexpectedly high corr: {c}"

        # var(A+B+C) ≈ var(A) + var(B) + var(C) when uncorrelated
        # → std of aggregate ≈ sqrt(sum of squared individual stds)
        monthly_agg_std = float(result.monthly_r_series.std(ddof=1))
        expected_std_independent = sqrt(sum(s**2 for s in per_strategy_monthly_std))
        # Allow 30% tolerance on N=60 samples (finite-sample noise)
        assert monthly_agg_std == pytest.approx(expected_std_independent, rel=0.30), (
            f"aggregate std {monthly_agg_std:.3f} not within 30% of "
            f"expected independent-sum std {expected_std_independent:.3f}"
        )


# ---------- Edge cases ----------


class TestEdgeCases:
    def test_empty_tracks_list(self) -> None:
        result = simulate_portfolio([])
        assert result.aggregate_curve.empty
        assert result.max_combined_dd_r == 0.0
        assert "No strategy tracks" in " ".join(result.notes)

    def test_all_empty_tracks(self) -> None:
        empty_df = pd.DataFrame(columns=["entry_time", "exit_time", "r_net"])
        tracks = [
            StrategyTrack(name="A", trades=empty_df.copy()),
            StrategyTrack(name="B", trades=empty_df.copy()),
        ]
        result = simulate_portfolio(tracks)
        assert result.aggregate_curve.empty
        assert "All strategy tracks are empty" in " ".join(result.notes)

    def test_sharpe_undefined_when_only_one_monthly_sample(self) -> None:
        """With fewer than 2 calendar months of trade data, Sharpe is
        statistically undefined — caller should see None + note."""
        start = datetime(2024, 1, 1, tzinfo=UTC)
        # All trades within January 2024 → single monthly bucket
        track = StrategyTrack(
            name="single_month",
            trades=_trades_df(
                start=start,
                n=4,
                r_values=[+0.5, -0.5, +1.0, +0.2],
                interval_days=2,  # 2-day spacing keeps all 4 in January
            ),
        )
        result = simulate_portfolio([track])
        assert result.sharpe_proxy is None
        assert any("fewer than 2" in n.lower() for n in result.notes)

    def test_explicit_window_clips_outside_trades(self) -> None:
        start = datetime(2024, 1, 1, tzinfo=UTC)
        track = StrategyTrack(
            name="v17",
            trades=_trades_df(
                start=start,
                n=4,
                r_values=[+1.0, +2.0, +3.0, +4.0],
                interval_days=30,
            ),
        )
        # Clip the simulation window to a sub-range
        result = simulate_portfolio(
            [track],
            window_start=datetime(2024, 1, 1, tzinfo=UTC),
            window_end=datetime(2024, 3, 31, tzinfo=UTC),
        )
        # The curve should still have valid data within the window
        assert not result.aggregate_curve.empty
        assert result.aggregate_curve.iloc[-1] > 0


# ---------- hash_inputs ----------


class TestHashInputs:
    def test_same_inputs_same_hash(self) -> None:
        start = datetime(2024, 1, 1, tzinfo=UTC)
        t1 = StrategyTrack(
            name="A",
            trades=_trades_df(start=start, n=3, r_values=[1.0, -0.5, 1.5]),
        )
        # Build the SAME track again
        t2 = StrategyTrack(
            name="A",
            trades=_trades_df(start=start, n=3, r_values=[1.0, -0.5, 1.5]),
        )
        assert hash_inputs([t1]) == hash_inputs([t2])

    def test_strategy_order_does_not_matter(self) -> None:
        start = datetime(2024, 1, 1, tzinfo=UTC)
        t_a = StrategyTrack(
            name="A",
            trades=_trades_df(start=start, n=2, r_values=[1.0, -0.5]),
        )
        t_b = StrategyTrack(
            name="B",
            trades=_trades_df(start=start, n=2, r_values=[0.5, 1.5]),
        )
        # Order swap should NOT change the hash (we sort internally)
        assert hash_inputs([t_a, t_b]) == hash_inputs([t_b, t_a])

    def test_different_trades_different_hash(self) -> None:
        start = datetime(2024, 1, 1, tzinfo=UTC)
        t1 = StrategyTrack(
            name="A",
            trades=_trades_df(start=start, n=2, r_values=[1.0, -0.5]),
        )
        t2 = StrategyTrack(
            name="A",
            trades=_trades_df(start=start, n=2, r_values=[1.0, -0.6]),
        )
        assert hash_inputs([t1]) != hash_inputs([t2])
