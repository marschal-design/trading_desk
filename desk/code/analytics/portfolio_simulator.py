"""Portfolio simulator (Phase 7+ P11).

Composes per-strategy trade tracks into a combined equity curve +
correlation matrix + drawdown stats. Used for capacity planning ("can
I run 5 strats parallel on one account?") and pre-pilot portfolio
risk assessment.

This is a **research / operational tool**, not runtime infrastructure.
No bus topics, no winglet — pure Python that takes pandas DataFrames
and returns a dataclass result. Optional cache.db persistence for
expensive runs.

### Contract

Input: a list of `StrategyTrack` — each is a (strategy_name, trades_df)
pair. The `trades_df` must have at minimum:
- `entry_time` (datetime) — start of the trade
- `exit_time` (datetime) — end of the trade
- `r_net` (float) — realized R-multiple after costs

Output: `PortfolioSimResult` with:
- per-strategy equity curves (cumulative R) on a unified time grid
- aggregate equity curve (sum across strategies)
- max combined drawdown in R units + the time window where it occurred
- pairwise correlation matrix (per-strategy monthly R)
- average monthly R + Sharpe proxy

### CLI

```
python -m analytics.portfolio_simulator \\
    --tracks v17_sol:results_v3_1/trades_V17.csv:r_net \\
             setup_a_btc:results_v1_2/trades.csv:r_net \\
    --start 2021-01-01 --end 2026-01-01
```

Loads each CSV, builds StrategyTrack from the named columns, runs the
simulation, prints the headline summary. Optional `--cache <engine>`
caches the result in a `cache.db` engine.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import sys
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import pandas as pd

_log = logging.getLogger(__name__)


# ---------- Input + output dataclasses ----------


@dataclass(frozen=True)
class StrategyTrack:
    """One strategy's realized trade record.

    The simulator treats `r_net` as the canonical realized return per
    trade (R-multiples, NET of costs). Caller is responsible for any
    cost adjustments — the simulator just composes.

    `trades` MUST have non-null entry_time, exit_time, r_net columns.
    """

    name: str
    trades: pd.DataFrame  # entry_time, exit_time, r_net

    def __post_init__(self) -> None:
        # __post_init__ on frozen dataclasses can run validation but cannot
        # mutate — assertions only.
        required = {"entry_time", "exit_time", "r_net"}
        missing = required - set(self.trades.columns)
        if missing:
            raise ValueError(
                f"StrategyTrack[{self.name}] missing required columns: {sorted(missing)}"
            )


@dataclass(frozen=True)
class PortfolioSimResult:
    """Aggregate output of one simulation run."""

    # Per-strategy cumulative R curves on a daily time grid. Each Series'
    # index is the unified daily date range; value at date D = sum of
    # r_net for all trades exited on or before D.
    per_strategy_curves: dict[str, pd.Series]
    # Sum of per_strategy_curves on the same time grid.
    aggregate_curve: pd.Series
    # Worst peak-to-trough drawdown on aggregate_curve, in R units.
    max_combined_dd_r: float
    # (peak_date, trough_date) of the max DD window.
    max_dd_window: tuple[datetime, datetime] | None
    # Pairwise Pearson correlation matrix of per-strategy MONTHLY R.
    # Square DataFrame indexed by strategy_name. Diagonal = 1.0.
    correlation_matrix: pd.DataFrame
    # Per-month sum of aggregate r_net.
    monthly_r_series: pd.Series
    avg_monthly_r: float
    # Sharpe proxy = mean_monthly_r / std_monthly_r (NOT annualized; this
    # is the monthly-Sharpe — caller multiplies by sqrt(12) if needed).
    sharpe_proxy: float | None
    # Diagnostic notes (warnings, degenerate-case explanations).
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        """JSON-serializable view for cache persistence."""
        return {
            "strategies": list(self.per_strategy_curves.keys()),
            "n_days": (len(self.aggregate_curve) if self.aggregate_curve is not None else 0),
            "max_combined_dd_r": float(self.max_combined_dd_r),
            "max_dd_window": (
                [
                    self.max_dd_window[0].isoformat(),
                    self.max_dd_window[1].isoformat(),
                ]
                if self.max_dd_window is not None
                else None
            ),
            "correlation_matrix": (
                self.correlation_matrix.to_dict() if not self.correlation_matrix.empty else {}
            ),
            "avg_monthly_r": float(self.avg_monthly_r),
            "sharpe_proxy": (float(self.sharpe_proxy) if self.sharpe_proxy is not None else None),
            "notes": list(self.notes),
        }


# ---------- Core simulator ----------


def simulate_portfolio(
    tracks: Sequence[StrategyTrack],
    *,
    window_start: datetime | None = None,
    window_end: datetime | None = None,
) -> PortfolioSimResult:
    """Run a portfolio simulation across multiple strategies.

    Args:
        tracks: list of strategy tracks. Empty list returns a degenerate
            result with notes explaining the no-input case.
        window_start: optional clip. If None, uses the earliest entry_time
            across all tracks.
        window_end: optional clip. If None, uses the latest exit_time.

    Returns:
        PortfolioSimResult with per-strategy curves + aggregate + DD +
        correlation + monthly stats.

    The aggregate equity curve assumes all strategies trade independent
    capital allocations sized to the same R-per-trade — i.e. summing
    R-multiples is meaningful. For mixed-sizing portfolios, scale
    per-strategy `r_net` BEFORE passing to this function.
    """
    notes: list[str] = []

    if not tracks:
        notes.append("No strategy tracks provided — degenerate result.")
        return _empty_result(notes)

    # Collect non-empty tracks
    non_empty = [t for t in tracks if not t.trades.empty]
    if not non_empty:
        notes.append("All strategy tracks are empty — degenerate result.")
        return _empty_result(notes)

    # Resolve simulation window
    if window_start is None:
        window_start = min(
            pd.to_datetime(t.trades["entry_time"]).min() for t in non_empty
        ).to_pydatetime()
    if window_end is None:
        window_end = max(
            pd.to_datetime(t.trades["exit_time"]).max() for t in non_empty
        ).to_pydatetime()
    if window_start >= window_end:
        notes.append(f"Window start {window_start} >= end {window_end}; degenerate.")
        return _empty_result(notes)

    # Build daily time grid (UTC)
    if window_start.tzinfo is None:
        window_start = window_start.replace(tzinfo=UTC)
    if window_end.tzinfo is None:
        window_end = window_end.replace(tzinfo=UTC)
    date_index = pd.date_range(start=window_start.date(), end=window_end.date(), freq="D", tz=UTC)

    # Per-strategy curves: cumsum of r_net by exit_time, reindexed to grid
    per_strategy_curves: dict[str, pd.Series] = {}
    for t in non_empty:
        df = t.trades.copy()
        df["exit_time"] = pd.to_datetime(df["exit_time"], utc=True)
        df = df.sort_values("exit_time")
        # Daily r_net sum (in case multiple exits per day), then cumsum
        daily_r = df.groupby(df["exit_time"].dt.normalize())["r_net"].sum().rename(t.name)
        # Index align to grid + forward-fill to make the curve step-monotonic
        curve = daily_r.cumsum().reindex(date_index, method="ffill").fillna(0.0)
        per_strategy_curves[t.name] = curve

    # Aggregate curve = sum of per-strategy curves
    curves_df = pd.DataFrame(per_strategy_curves)
    aggregate_curve = curves_df.sum(axis=1).rename("aggregate")

    # Max combined drawdown
    max_combined_dd_r, max_dd_window = _compute_max_drawdown(aggregate_curve)

    # Correlation matrix on monthly r_net
    monthly_per_strategy = _per_strategy_monthly_r(non_empty)
    correlation_matrix = (
        monthly_per_strategy.corr()
        if monthly_per_strategy.shape[1] >= 2
        else pd.DataFrame(
            [[1.0]],
            index=[non_empty[0].name],
            columns=[non_empty[0].name],
        )
    )
    if monthly_per_strategy.shape[1] < 2:
        notes.append("Only one strategy with trades — correlation matrix is trivial.")

    # Monthly aggregate R + sharpe proxy
    monthly_aggregate = monthly_per_strategy.sum(axis=1).rename("monthly_aggregate_r")
    avg_monthly_r = float(monthly_aggregate.mean()) if not monthly_aggregate.empty else 0.0
    sharpe_proxy: float | None = None
    if len(monthly_aggregate) >= 2:
        std = float(monthly_aggregate.std(ddof=1))
        if std > 1e-9:
            sharpe_proxy = avg_monthly_r / std
        else:
            notes.append("Monthly aggregate R has zero variance — sharpe undefined.")
    elif len(monthly_aggregate) < 2:
        notes.append("Fewer than 2 monthly samples — sharpe undefined.")

    return PortfolioSimResult(
        per_strategy_curves=per_strategy_curves,
        aggregate_curve=aggregate_curve,
        max_combined_dd_r=max_combined_dd_r,
        max_dd_window=max_dd_window,
        correlation_matrix=correlation_matrix,
        monthly_r_series=monthly_aggregate,
        avg_monthly_r=avg_monthly_r,
        sharpe_proxy=sharpe_proxy,
        notes=notes,
    )


# ---------- Internals ----------


def _empty_result(notes: list[str]) -> PortfolioSimResult:
    return PortfolioSimResult(
        per_strategy_curves={},
        aggregate_curve=pd.Series(dtype="float64"),
        max_combined_dd_r=0.0,
        max_dd_window=None,
        correlation_matrix=pd.DataFrame(),
        monthly_r_series=pd.Series(dtype="float64"),
        avg_monthly_r=0.0,
        sharpe_proxy=None,
        notes=notes,
    )


def _compute_max_drawdown(
    curve: pd.Series,
) -> tuple[float, tuple[datetime, datetime] | None]:
    """Compute the worst peak-to-trough drawdown on a cumulative-R series.

    Returns (dd_magnitude_in_R, (peak_date, trough_date)). dd_magnitude is
    a non-negative number representing R units lost from peak to trough.
    """
    if curve.empty:
        return 0.0, None
    running_max = curve.cummax()
    drawdown = curve - running_max  # always <= 0
    trough_idx = drawdown.idxmin()
    if pd.isna(trough_idx):
        return 0.0, None
    dd_value = float(-drawdown.loc[trough_idx])
    if dd_value <= 0.0:
        return 0.0, None
    # Walk back from trough to find the peak
    peak_idx = curve.loc[:trough_idx].idxmax()
    return dd_value, (peak_idx.to_pydatetime(), trough_idx.to_pydatetime())


def _per_strategy_monthly_r(tracks: Iterable[StrategyTrack]) -> pd.DataFrame:
    """For each strategy, sum r_net per calendar month. Align all on a
    unified monthly grid so columns can be correlated.
    """
    parts: dict[str, pd.Series] = {}
    for t in tracks:
        df = t.trades.copy()
        df["exit_time"] = pd.to_datetime(df["exit_time"], utc=True)
        # Group by month-end
        monthly = df.set_index("exit_time")["r_net"].resample("ME").sum().rename(t.name)
        parts[t.name] = monthly
    if not parts:
        return pd.DataFrame()
    return pd.DataFrame(parts).fillna(0.0)


def hash_inputs(
    tracks: Sequence[StrategyTrack],
    *,
    window_start: datetime | None = None,
    window_end: datetime | None = None,
) -> str:
    """Stable SHA-256 hex of the simulator's inputs.

    Used as cache key for `cache.db.portfolio_sim_runs`. Two identical
    runs (same strategies, same trades, same window) produce the same
    hash and can hit the cache. Trade row counts + per-strategy R sums
    are folded in — full trade rows would be expensive to canonicalize.
    """
    summary = {
        "tracks": sorted(
            [
                {
                    "name": t.name,
                    "n_trades": int(len(t.trades)),
                    "total_r_net": float(t.trades["r_net"].sum() if not t.trades.empty else 0.0),
                }
                for t in tracks
            ],
            key=lambda d: d["name"],
        ),
        "window_start": window_start.isoformat() if window_start else None,
        "window_end": window_end.isoformat() if window_end else None,
    }
    canonical = json.dumps(summary, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


# ---------- CLI ----------


def _load_track_from_csv(spec: str) -> StrategyTrack:
    """Parse a CLI track spec `name:path[:r_col]` into a StrategyTrack."""
    parts = spec.split(":")
    if len(parts) < 2 or len(parts) > 3:
        raise ValueError(f"Track spec must be 'name:path' or 'name:path:r_col_name', got: {spec!r}")
    name = parts[0]
    csv_path = Path(parts[1])
    r_col = parts[2] if len(parts) == 3 else "r_net"
    if not csv_path.is_file():
        raise FileNotFoundError(f"Track CSV not found: {csv_path}")
    df = pd.read_csv(csv_path)
    if r_col != "r_net":
        df = df.rename(columns={r_col: "r_net"})
    # Coerce types
    df["entry_time"] = pd.to_datetime(df["entry_time"], utc=True)
    df["exit_time"] = pd.to_datetime(df["exit_time"], utc=True)
    df["r_net"] = pd.to_numeric(df["r_net"], errors="coerce")
    df = df.dropna(subset=["entry_time", "exit_time", "r_net"])
    return StrategyTrack(name=name, trades=df.reset_index(drop=True))


def _print_summary(result: PortfolioSimResult) -> None:
    print("\n=== Portfolio simulation summary ===")
    print(f"Strategies: {list(result.per_strategy_curves.keys())}")
    print(
        f"Aggregate total R: {result.aggregate_curve.iloc[-1]:+.2f}"
        if not result.aggregate_curve.empty
        else "Aggregate total R: 0.00 (empty)"
    )
    print(f"Max combined DD: {result.max_combined_dd_r:.2f}R")
    if result.max_dd_window:
        print(f"  Peak→Trough: {result.max_dd_window[0].date()} → {result.max_dd_window[1].date()}")
    print(f"Avg monthly R: {result.avg_monthly_r:+.3f}")
    if result.sharpe_proxy is not None:
        print(f"Monthly Sharpe proxy: {result.sharpe_proxy:.2f}")
        print(f"Annualized (×√12): {result.sharpe_proxy * (12**0.5):.2f}")
    print("\nCorrelation matrix:")
    if not result.correlation_matrix.empty:
        print(result.correlation_matrix.round(3).to_string())
    if result.notes:
        print("\nNotes:")
        for n in result.notes:
            print(f"  - {n}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="analytics.portfolio_simulator",
        description="Compose per-strategy trade tracks into a portfolio simulation.",
    )
    parser.add_argument(
        "--tracks",
        nargs="+",
        required=True,
        help=(
            "One or more 'name:csv_path[:r_col]' specs. The CSV must have "
            "entry_time, exit_time, r_net columns (r_col defaults to r_net)."
        ),
    )
    parser.add_argument(
        "--start", type=str, default=None, help="Window start ISO datetime (optional)."
    )
    parser.add_argument("--end", type=str, default=None, help="Window end ISO datetime (optional).")
    args = parser.parse_args(argv)

    tracks = [_load_track_from_csv(s) for s in args.tracks]
    window_start = datetime.fromisoformat(args.start).replace(tzinfo=UTC) if args.start else None
    window_end = datetime.fromisoformat(args.end).replace(tzinfo=UTC) if args.end else None
    result = simulate_portfolio(tracks, window_start=window_start, window_end=window_end)
    _print_summary(result)
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
