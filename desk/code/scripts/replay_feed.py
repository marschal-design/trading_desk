"""replay_feed — publish OHLC candles from a CSV onto the bus (Phase 9.F).

Deterministic candle source for the validation path: reads a CSV of bars and publishes
each as `candles.<instrument>.<timeframe>` on the bus, in order. Lets us drive the whole
in-process pipeline (orchestrator → strategy → paper-trader / broker-bridge) without a
live MT5 feed, reproducibly.

CSV columns (header row): open_time(_utc), open, high, low, close, volume. Extra columns
are ignored. open_time is parsed as ISO-8601 (tz-aware or naive → UTC).

  python -m scripts.replay_feed --csv bars.csv --instrument BTCUSD --timeframe H1 \
         [--bus-url ws://127.0.0.1:7777] [--limit N] [--delay-ms 0]

`--delay-ms` paces publishes (0 = as fast as possible). Use a small delay if downstream
needs time to settle between bars. NOT for production — a validation/dev tool.

`--rebase-to <price>` DETRENDS the series onto a target price (e.g. the live broker
price): it subtracts a trailing rolling-mean baseline and re-centres on the target, so
every bar sits near the target ± its LOCAL structure. This keeps the strategy's absolute
SL/TP valid against the live market when the bridge sends a real order (a market order
fills at the live price, so a signal computed at a far-away historical level would
otherwise place a stop on the wrong side). Local swing/OB geometry is preserved within a
lookback; only the slow trend is removed. Use for M15 (the entry timeframe); D1 needs no
rebase (the day classifier reads shift-invariant body/range ratios). PnL is real-but-not-
research — see PHASE9 docs.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import sys
from datetime import UTC, datetime
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_CODE_ROOT = _HERE.parent
sys.path.insert(0, str(_CODE_ROOT))
sys.path.insert(0, str(_CODE_ROOT.parent))

# ruff: noqa: E402
from bus.client import BusClient

_TIME_COLS = ("open_time_utc", "open_time", "time", "timestamp", "date")


def _parse_time(raw: str) -> datetime:
    dt = datetime.fromisoformat(raw.strip())
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def load_bars(csv_path: Path, *, limit: int | None = None) -> list[dict]:
    """Read bars from CSV into candle payload dicts (sans symbol/timeframe)."""
    rows: list[dict] = []
    with csv_path.open(encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        cols = {c.lower(): c for c in (reader.fieldnames or [])}
        time_col = next((cols[c] for c in _TIME_COLS if c in cols), None)
        if time_col is None:
            raise ValueError(f"CSV has no recognised time column (one of {_TIME_COLS})")
        for r in reader:
            rows.append(
                {
                    "open_time_utc": _parse_time(r[time_col]).isoformat(),
                    "open": float(r[cols["open"]]),
                    "high": float(r[cols["high"]]),
                    "low": float(r[cols["low"]]),
                    "close": float(r[cols["close"]]),
                    "volume": float(r.get(cols.get("volume", ""), 0.0) or 0.0),
                    "source": "replay",
                }
            )
            if limit is not None and len(rows) >= limit:
                break
    return rows


def rebase_to(bars: list[dict], target: float, *, window: int = 96) -> list[dict]:
    """Detrend OHLC onto `target`: subtract a trailing rolling-mean baseline of close
    and re-centre on target. Each bar shifts by a single offset (additive, so the bar's
    own O/H/L/C shape is preserved exactly); the offset drifts slowly across the series,
    removing the trend while keeping local structure. Returns NEW bar dicts.
    """
    if not bars:
        return bars
    closes = [b["close"] for b in bars]
    out: list[dict] = []
    run_sum = 0.0
    for i, b in enumerate(bars):
        run_sum += closes[i]
        if i >= window:
            run_sum -= closes[i - window]  # drop the bar that left the trailing window
        baseline = run_sum / min(i + 1, window)
        offset = target - baseline
        out.append(
            {
                **b,
                "open": b["open"] + offset,
                "high": b["high"] + offset,
                "low": b["low"] + offset,
                "close": b["close"] + offset,
            }
        )
    return out


async def feed(
    *,
    csv_path: Path,
    instrument: str,
    timeframe: str,
    bus_url: str,
    limit: int | None = None,
    delay_ms: int = 0,
    rebase: float | None = None,
    rebase_window: int = 96,
) -> int:
    bars = load_bars(csv_path, limit=limit)
    if rebase is not None:
        bars = rebase_to(bars, rebase, window=rebase_window)
    topic = f"candles.{instrument}.{timeframe}"
    client = BusClient(name="replay-feed", url=bus_url)
    await client.connect()
    try:
        for bar in bars:
            payload = {"symbol": instrument, "timeframe": timeframe, **bar}
            await client.publish(topic, payload)
            if delay_ms > 0:
                await asyncio.sleep(delay_ms / 1000.0)
    finally:
        await client.close()
    print(f"[OK] published {len(bars)} bars to {topic}")
    return len(bars)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="replay_feed", description=__doc__)
    p.add_argument("--csv", type=Path, required=True)
    p.add_argument("--instrument", required=True)
    p.add_argument("--timeframe", required=True, help="e.g. M1 / M15 / H1 / H4 / D1")
    p.add_argument("--bus-url", default="ws://127.0.0.1:7777")
    p.add_argument("--limit", type=int, default=None)
    p.add_argument("--delay-ms", type=int, default=0)
    p.add_argument(
        "--rebase-to",
        type=float,
        default=None,
        help="Detrend the series onto this price (e.g. the live broker price)",
    )
    p.add_argument(
        "--rebase-window",
        type=int,
        default=96,
        help="Trailing rolling-mean window in bars for the detrend baseline",
    )
    args = p.parse_args(argv)
    if not args.csv.is_file():
        print(f"ERROR: CSV not found: {args.csv}", file=sys.stderr)
        return 2
    asyncio.run(
        feed(
            csv_path=args.csv,
            instrument=args.instrument,
            timeframe=args.timeframe,
            bus_url=args.bus_url,
            limit=args.limit,
            delay_ms=args.delay_ms,
            rebase=args.rebase_to,
            rebase_window=args.rebase_window,
        )
    )
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
