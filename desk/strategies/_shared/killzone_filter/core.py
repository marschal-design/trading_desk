"""ICT London/NY killzone filter."""

from __future__ import annotations

from datetime import datetime, time
from typing import Literal

# Default killzone windows in UTC
_KILLZONES: dict[str, tuple[time, time]] = {
    "london": (time(7, 0), time(9, 0)),
    "ny": (time(13, 0), time(15, 0)),
}


def is_in_killzone(
    timestamp_utc: datetime,
    zone: Literal["london", "ny", "any"] = "any",
) -> bool:
    """True if timestamp falls within the specified killzone window.

    Args:
        timestamp_utc: UTC datetime (timezone-aware required)
        zone: "london" / "ny" / "any" (matches either)

    Returns:
        True iff the time component (HH:MM:SS) falls within the window.
        Equivalent to: start <= time-of-day < end (half-open interval —
        end is exclusive so consecutive killzones don't overlap).

    Raises:
        ValueError: if timestamp_utc has no tzinfo or unknown zone.
    """
    if timestamp_utc.tzinfo is None:
        raise ValueError("timestamp_utc must be timezone-aware")
    tod = timestamp_utc.timetz().replace(tzinfo=None)
    if zone == "any":
        return any(_within(tod, *w) for w in _KILLZONES.values())
    if zone not in _KILLZONES:
        raise ValueError(f"Unknown zone {zone!r}; expected london/ny/any")
    start, end = _KILLZONES[zone]
    return _within(tod, start, end)


def _within(t: time, start: time, end: time) -> bool:
    return start <= t < end
