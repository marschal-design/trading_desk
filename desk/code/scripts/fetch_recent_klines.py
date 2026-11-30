"""fetch_recent_klines — pull recent Binance klines into replay-feed CSVs (Phase 9.H).

Fetches recent OHLCV for one symbol across several timeframes from the public Binance
REST API (no key needed) and writes one CSV per timeframe in the exact shape
`scripts/replay_feed.py` reads (open_time_utc, open, high, low, close, volume).

Used to drive the 9.H acceptance run: recent candles (close to the LIVE broker price)
so the strategy's absolute SL/TP levels are valid when the bridge sends a market order
to the real MT5 terminal. The order PATH is identical to live; only the fill price is the
live market (a market order), so PnL is real-but-not-research — see PHASE9 docs.

Symbol note: Binance trades BTCUSDT; the platform/strategy use the canonical BTCUSD.
`--out-symbol` renames the output so replay_feed publishes `candles.BTCUSD.<tf>`.

  python -m scripts.fetch_recent_klines --symbol BTCUSDT --out-symbol BTCUSD \
         --timeframes M15 H1 D1 --days 90 --out-dir desk/deployment/replay_data

Produces:
  <out-dir>/BTCUSD_M15.csv  BTCUSD_H1.csv  BTCUSD_D1.csv
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
import time
import urllib.request
from datetime import UTC, datetime
from pathlib import Path

_BASE = "https://api.binance.com/api/v3/klines"

# platform timeframe -> (binance interval, interval milliseconds)
_TF: dict[str, tuple[str, int]] = {
    "M1": ("1m", 60_000),
    "M5": ("5m", 300_000),
    "M15": ("15m", 900_000),
    "M30": ("30m", 1_800_000),
    "H1": ("1h", 3_600_000),
    "H4": ("4h", 14_400_000),
    "D1": ("1d", 86_400_000),
}
_LIMIT = 1000  # Binance max rows per call


def _get(symbol: str, interval: str, start_ms: int, end_ms: int) -> list[list]:
    url = (
        f"{_BASE}?symbol={symbol}&interval={interval}"
        f"&startTime={start_ms}&endTime={end_ms}&limit={_LIMIT}"
    )
    with urllib.request.urlopen(url, timeout=30) as resp:  # noqa: S310 — fixed https host
        return json.loads(resp.read())


def fetch_klines(
    symbol: str, interval: str, interval_ms: int, *, start_ms: int, end_ms: int
) -> list[list]:
    """Paginate the klines endpoint forward from start_ms to end_ms."""
    rows: list[list] = []
    cursor = start_ms
    while cursor < end_ms:
        batch = _get(symbol, interval, cursor, end_ms)
        if not batch:
            break
        rows.extend(batch)
        last_open = batch[-1][0]
        nxt = last_open + interval_ms
        if nxt <= cursor:  # no progress — guard against an infinite loop
            break
        cursor = nxt
        if len(batch) < _LIMIT:  # reached the tail
            break
        time.sleep(0.25)  # be polite to the public API
    return rows


def write_csv(out_path: Path, rows: list[list]) -> int:
    """Write klines as replay_feed-compatible OHLCV (de-duped, sorted)."""
    seen: dict[int, list] = {}
    for r in rows:
        seen[int(r[0])] = r  # keyed by open_time_ms → de-dupe page overlaps
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["open_time_utc", "open", "high", "low", "close", "volume"])
        for ts_ms in sorted(seen):
            r = seen[ts_ms]
            dt = datetime.fromtimestamp(ts_ms / 1000.0, tz=UTC)
            w.writerow([dt.isoformat(), r[1], r[2], r[3], r[4], r[5]])
    return len(seen)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="fetch_recent_klines", description=__doc__)
    p.add_argument("--symbol", default="BTCUSDT", help="Binance symbol (e.g. BTCUSDT)")
    p.add_argument(
        "--out-symbol", default=None, help="Canonical name for output files (default: --symbol)"
    )
    p.add_argument("--timeframes", nargs="+", default=["M15", "H1", "D1"])
    p.add_argument("--days", type=int, default=90, help="How many days back to fetch")
    p.add_argument("--out-dir", type=Path, required=True)
    args = p.parse_args(argv)

    out_symbol = args.out_symbol or args.symbol
    unknown = [tf for tf in args.timeframes if tf not in _TF]
    if unknown:
        print(f"ERROR: unknown timeframe(s): {unknown}", file=sys.stderr)
        return 2

    end_ms = int(time.time() * 1000)
    start_ms = end_ms - args.days * 86_400_000
    print(f"Fetching {args.symbol} ({args.days}d) -> {out_symbol} into {args.out_dir}")
    for tf in args.timeframes:
        interval, interval_ms = _TF[tf]
        rows = fetch_klines(args.symbol, interval, interval_ms, start_ms=start_ms, end_ms=end_ms)
        out_path = args.out_dir / f"{out_symbol}_{tf}.csv"
        n = write_csv(out_path, rows)
        if n:
            first = datetime.fromtimestamp(int(min(r[0] for r in rows)) / 1000.0, tz=UTC)
            last = datetime.fromtimestamp(int(max(r[0] for r in rows)) / 1000.0, tz=UTC)
            lo = min(float(r[3]) for r in rows)
            hi = max(float(r[2]) for r in rows)
            print(
                f"  {tf}: {n} bars  {first.date()} -> {last.date()}  "
                f"price range {lo:.0f}-{hi:.0f} -> {out_path.name}"
            )
        else:
            print(f"  {tf}: NO DATA", file=sys.stderr)
    print("[OK] done")
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
