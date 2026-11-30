"""Timeframe conversion + comparison + resampling. Pure functions."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import timedelta

from modules.candle_importer.models import Bar, Timeframe


def _coerce_tf(tf: str | Timeframe) -> Timeframe:
    """Accept either Timeframe enum or its string value."""
    if isinstance(tf, Timeframe):
        return tf
    try:
        return Timeframe(tf)
    except ValueError as e:
        raise ValueError(f"Unknown timeframe '{tf}'") from e


def tf_to_seconds(tf: str | Timeframe) -> int:
    """Convert timeframe to bar-duration in seconds.

    Args:
        tf: 'M1', 'M5', 'M15', 'M30', 'H1', 'H4', 'D1', or Timeframe enum.

    Returns:
        Bar duration in seconds (M1 = 60, H1 = 3600, D1 = 86400).
    """
    return _coerce_tf(tf).minutes * 60


def tf_to_minutes(tf: str | Timeframe) -> int:
    """Convert timeframe to bar-duration in minutes."""
    return _coerce_tf(tf).minutes


def is_higher_tf(a: str | Timeframe, b: str | Timeframe) -> bool:
    """True if timeframe `a` is strictly higher than `b`.

    Higher = longer bar duration. E.g. is_higher_tf("H1", "M5") → True,
    is_higher_tf("M5", "M5") → False.
    """
    return _coerce_tf(a).minutes > _coerce_tf(b).minutes


def resample_bars(
    bars: Sequence[Bar],
    to_tf: str | Timeframe,
) -> list[Bar]:
    """Resample bars to a higher timeframe.

    Buckets are aligned to UTC epoch — a bar opens at any timestamp T such that
    `T.timestamp() % bucket_seconds == 0`. Incomplete buckets at the start/end
    are SKIPPED (only fully-formed buckets emitted).

    Aggregation rules:
        open   = first bar's open in the bucket
        high   = max of bars' high
        low    = min of bars' low
        close  = last bar's close in the bucket
        volume = sum of bars' volume

    Args:
        bars: sequence of Bar at a single source timeframe (chronological).
              All bars MUST share the same `timeframe` attribute; raises if not.
        to_tf: target timeframe (must be higher than source).

    Returns:
        List of new Bar objects at `to_tf`. Empty if no complete bucket forms.

    Raises:
        ValueError: if bars are mixed-tf, or to_tf is not higher than source tf,
                    or input is empty.
    """
    if not bars:
        raise ValueError("resample_bars requires at least one bar")
    target = _coerce_tf(to_tf)
    source = bars[0].timeframe
    for b in bars:
        if b.timeframe != source:
            raise ValueError(
                f"Mixed timeframes in input: bar at {b.open_time_utc} is {b.timeframe},"
                f" expected all {source}"
            )
    if target.minutes <= source.minutes:
        raise ValueError(
            f"to_tf ({target}) must be strictly higher than source ({source})"
        )
    if target.minutes % source.minutes != 0:
        raise ValueError(
            f"target tf {target} ({target.minutes}min) not a clean multiple of"
            f" source {source} ({source.minutes}min) — cannot align buckets"
        )

    bucket_seconds = target.minutes * 60
    buckets: dict[int, list[Bar]] = {}
    for b in bars:
        epoch = int(b.open_time_utc.timestamp())
        bucket_start = epoch - (epoch % bucket_seconds)
        buckets.setdefault(bucket_start, []).append(b)

    bars_per_bucket = target.minutes // source.minutes
    out: list[Bar] = []
    for bucket_start in sorted(buckets.keys()):
        group = buckets[bucket_start]
        if len(group) < bars_per_bucket:
            continue  # incomplete bucket — skip
        # group is already in time order if bars were
        new_bar = Bar(
            symbol=group[0].symbol,
            timeframe=target,
            open_time_utc=group[0].open_time_utc.replace(microsecond=0)
            - timedelta(seconds=group[0].open_time_utc.second % bucket_seconds),
            open=group[0].open,
            high=max(b.high for b in group),
            low=min(b.low for b in group),
            close=group[-1].close,
            volume=sum(b.volume for b in group),
            source=group[0].source,
        )
        out.append(new_bar)
    return out
