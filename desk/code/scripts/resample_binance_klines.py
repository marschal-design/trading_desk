"""Resample Binance klines M1 yearly CSVs -> M5/H1/H4 platform-ready DataFrames.

Input format (from binance_klines archive download):
  open_time_ms, open, high, low, close, volume, close_time_ms,
  quote_asset_volume, num_trades, taker_buy_base, taker_buy_quote

NOTE on time unit: 2021-2024 yearly files use 13-digit milliseconds;
2025+ uses 16-digit microseconds. Auto-detected per file.

Output format (matches replay_strategy.py expectations + platform Bar shape):
  open_time_utc (ISO 8601 with TZ), open, high, low, close, volume

Usage:
  python -m scripts.resample_binance_klines \\
      --input research/_data/binance_klines/SOLUSDT/M1 \\
      --output research/_data/resampled/SOLUSDT \\
      --tfs M5 H1 H4

Produces:
  <output>/SOLUSDT_M5.csv
  <output>/SOLUSDT_H1.csv
  <output>/SOLUSDT_H4.csv
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

import pandas as pd

_log = logging.getLogger(__name__)

# pandas resample rule per timeframe
TF_RULES: dict[str, str] = {
    "M1": "1min",
    "M5": "5min",
    "M15": "15min",
    "H1": "1h",
    "H4": "4h",
    "D1": "1D",
}


def _detect_time_unit(sample_value: int) -> str:
    """Auto-detect ms vs us based on magnitude.
    13-digit (~1e12) = milliseconds, 16-digit (~1e15) = microseconds.
    """
    if sample_value > 10**14:
        return "us"
    return "ms"


def load_m1_year(csv_path: Path) -> pd.DataFrame:
    """Load one yearly Binance klines M1 CSV -> DataFrame with UTC datetime index."""
    df = pd.read_csv(csv_path)
    if "open_time_ms" not in df.columns:
        raise ValueError(f"{csv_path} missing 'open_time_ms' column")
    sample = int(df["open_time_ms"].iloc[0])
    unit = _detect_time_unit(sample)
    df["open_time_utc"] = pd.to_datetime(df["open_time_ms"], unit=unit, utc=True)
    df = df.set_index("open_time_utc")
    # Keep only OHLCV; drop the broker-specific extras
    return df[["open", "high", "low", "close", "volume"]].sort_index()


def resample_ohlcv(m1_df: pd.DataFrame, rule: str) -> pd.DataFrame:
    """Standard OHLCV resample: open=first, high=max, low=min, close=last, vol=sum."""
    out = m1_df.resample(rule, label="left", closed="left").agg(
        {
            "open": "first",
            "high": "max",
            "low": "min",
            "close": "last",
            "volume": "sum",
        }
    )
    # Drop empty bars (no trades in that window — happens during exchange downtime)
    return out.dropna(subset=["open"])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="scripts.resample_binance_klines",
        description="Resample Binance M1 yearly CSVs to M5/H1/H4 for replay_strategy.py",
    )
    parser.add_argument(
        "--input",
        type=Path,
        required=True,
        help="Directory containing <year>.csv files (e.g. 2021.csv, 2022.csv, ...)",
    )
    parser.add_argument(
        "--output",
        type=Path,
        required=True,
        help="Output directory + filename prefix (e.g. research/_data/resampled/SOLUSDT)",
    )
    parser.add_argument(
        "--tfs",
        type=str,
        nargs="+",
        default=["M5", "H1", "H4"],
        help="Timeframes to produce (default: M5 H1 H4)",
    )
    parser.add_argument(
        "--years",
        type=int,
        nargs="*",
        help="Restrict to specific years (default: all <year>.csv files in --input)",
    )
    args = parser.parse_args(argv)

    if not args.input.is_dir():
        print(f"ERROR: --input not a directory: {args.input}", file=sys.stderr)
        return 1

    # Discover yearly files
    yearly_files = sorted(args.input.glob("[0-9][0-9][0-9][0-9].csv"))
    if args.years:
        wanted = {f"{y}.csv" for y in args.years}
        yearly_files = [p for p in yearly_files if p.name in wanted]
    if not yearly_files:
        print(f"ERROR: no yearly CSV files matched in {args.input}", file=sys.stderr)
        return 1

    print(f"Loading {len(yearly_files)} yearly file(s) from {args.input}")
    frames = []
    for p in yearly_files:
        df = load_m1_year(p)
        print(f"  {p.name}: {len(df):,} M1 bars  ({df.index.min()} -> {df.index.max()})")
        frames.append(df)

    combined = pd.concat(frames).sort_index()
    # De-dupe in case of year-boundary overlap (last bar of yr-N == first of yr-N+1)
    combined = combined[~combined.index.duplicated(keep="last")]
    print(
        f"\nCombined M1: {len(combined):,} bars  ({combined.index.min()} -> {combined.index.max()})"
    )

    args.output.parent.mkdir(parents=True, exist_ok=True)

    for tf in args.tfs:
        if tf not in TF_RULES:
            print(f"  WARNING: unknown timeframe {tf!r}, skipping", file=sys.stderr)
            continue
        rule = TF_RULES[tf]
        resampled = combined if tf == "M1" else resample_ohlcv(combined, rule)
        out_path = args.output.parent / f"{args.output.name}_{tf}.csv"
        # Reset index -> column so replay_strategy.py can read open_time_utc as column
        out_df = resampled.reset_index()
        out_df.to_csv(out_path, index=False)
        print(f"  {tf}: {len(out_df):,} bars -> {out_path}")

    print("\n[OK] Done.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
