"""Bar manipulation primitives. Pure functions, no side effects."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime

from modules.candle_importer.models import Bar


def last_n_bars(bars: Sequence[Bar], n: int) -> list[Bar]:
    """Return the last `n` bars from a sequence. Returns fewer if sequence shorter.

    Args:
        bars: sequence of Bar (chronological, oldest first).
        n: number of trailing bars to return. Must be >= 0.

    Returns:
        List with the trailing n bars (or all bars if len < n). Empty if n == 0.

    Raises:
        ValueError: if n < 0.
    """
    if n < 0:
        raise ValueError(f"n must be >= 0, got {n}")
    if n == 0:
        return []
    return list(bars[-n:])


def highest_high(bars: Sequence[Bar]) -> float:
    """Return the highest `high` value across the bars.

    Raises:
        ValueError: if bars is empty.
    """
    if not bars:
        raise ValueError("highest_high() requires at least one bar")
    return max(b.high for b in bars)


def lowest_low(bars: Sequence[Bar]) -> float:
    """Return the lowest `low` value across the bars.

    Raises:
        ValueError: if bars is empty.
    """
    if not bars:
        raise ValueError("lowest_low() requires at least one bar")
    return min(b.low for b in bars)


def consecutive_bars_above(
    bars: Sequence[Bar],
    threshold: float,
    field: str = "close",
) -> int:
    """Count the trailing run of bars whose `field` is strictly above `threshold`.

    Walks from the END of the sequence backwards until the streak breaks.

    Args:
        bars: sequence of Bar (chronological).
        threshold: comparison value.
        field: which Bar attribute to compare ('open', 'high', 'low', 'close').

    Returns:
        Number of consecutive trailing bars where `bar.<field> > threshold`.
        0 if the last bar already fails.

    Raises:
        ValueError: if field is not a valid Bar attribute.
    """
    _validate_field(field)
    count = 0
    for b in reversed(bars):
        if getattr(b, field) > threshold:
            count += 1
        else:
            break
    return count


def consecutive_bars_below(
    bars: Sequence[Bar],
    threshold: float,
    field: str = "close",
) -> int:
    """Count the trailing run of bars whose `field` is strictly below `threshold`.

    See `consecutive_bars_above` for semantics — mirror image.
    """
    _validate_field(field)
    count = 0
    for b in reversed(bars):
        if getattr(b, field) < threshold:
            count += 1
        else:
            break
    return count


def find_bar_at_or_before(bars: Sequence[Bar], timestamp: datetime) -> Bar | None:
    """Find the most recent bar whose `open_time_utc` is at or before `timestamp`.

    Assumes bars are sorted chronologically (oldest first). Uses linear scan
    from end of sequence — adequate for typical strategy use (last few hundred
    bars). For very large arrays, callers should slice first.

    Returns:
        Most recent matching Bar, or None if all bars are after `timestamp`.
    """
    for b in reversed(bars):
        if b.open_time_utc <= timestamp:
            return b
    return None


_VALID_FIELDS = frozenset({"open", "high", "low", "close"})


def _validate_field(field: str) -> None:
    if field not in _VALID_FIELDS:
        raise ValueError(
            f"field must be one of {sorted(_VALID_FIELDS)}, got '{field}'"
        )
