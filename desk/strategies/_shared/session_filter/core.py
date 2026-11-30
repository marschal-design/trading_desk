"""Asia/London/NY session filter."""

from __future__ import annotations

from datetime import datetime, time
from typing import Literal

# Major FX session windows in UTC. NB: Asia wraps midnight (23:00-08:00)
# so it's expressed as two ranges internally.
SESSION_WINDOWS: dict[str, tuple[time, time]] = {
    "sydney": (time(21, 0), time(6, 0)),   # wraps midnight
    "asia": (time(0, 0), time(8, 0)),       # Tokyo dominant
    "london": (time(7, 0), time(16, 0)),
    "ny": (time(13, 0), time(22, 0)),
}

SessionName = Literal["sydney", "asia", "london", "ny"]


def is_in_session(
    timestamp_utc: datetime, session: SessionName
) -> bool:
    """True if timestamp falls within the session window.

    Args:
        timestamp_utc: UTC datetime, must be timezone-aware
        session: one of "sydney", "asia", "london", "ny"

    Returns:
        True iff the time-of-day is within the session's window.
        Handles sessions that wrap midnight (sydney).

    Raises:
        ValueError: if no tzinfo or unknown session.
    """
    if timestamp_utc.tzinfo is None:
        raise ValueError("timestamp_utc must be timezone-aware")
    if session not in SESSION_WINDOWS:
        raise ValueError(f"Unknown session {session!r}")
    tod = timestamp_utc.timetz().replace(tzinfo=None)
    start, end = SESSION_WINDOWS[session]
    if start <= end:
        return start <= tod < end
    # Wraps midnight (e.g. 21:00 → 06:00) — split into two halves
    return tod >= start or tod < end


def current_session(timestamp_utc: datetime) -> str | None:
    """Return the dominant active session at the timestamp, or None if none.

    Dominant priority (overlap resolution): ny > london > asia > sydney.
    This matches institutional convention — when London + NY overlap,
    NY-dominant pairs (USD) drive flow.

    Returns:
        "ny" / "london" / "asia" / "sydney" / None (between sessions —
        rare, mostly between 22:00 and 23:00 UTC weekdays).
    """
    for sess in ("ny", "london", "asia", "sydney"):
        if is_in_session(timestamp_utc, sess):  # type: ignore[arg-type]
            return sess
    return None
