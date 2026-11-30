"""session_filter — Asia/London/NY session windows + current-session lookup.

Generalized session filter (broader than killzone_filter which is specifically
the first 2h of each major session). Used by session-based strategies that
need to know "are we in Asia right now?" or restrict trades to a specific
session entirely.

Public API:
  - is_in_session(timestamp_utc, session) -> bool
  - current_session(timestamp_utc) -> str | None
  - SESSION_WINDOWS dict (asia, london, ny, sydney) → (start_utc, end_utc)

Pure functions. Times in UTC. Sessions can overlap (London + NY overlap
13:00-16:00 UTC) — `current_session` returns the dominant session by
typical institutional convention.
"""

from __future__ import annotations

__version__ = "1.0.0"

from .core import SESSION_WINDOWS, current_session, is_in_session

__all__ = ["SESSION_WINDOWS", "current_session", "is_in_session"]
