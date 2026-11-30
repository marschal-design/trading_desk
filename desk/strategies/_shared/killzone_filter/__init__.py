"""killzone_filter — London + NY ICT killzones (high-volume windows).

ICT defines "killzones" as the first 2 hours of London + first 2 hours of NY,
when institutional volume peaks. Strategies time-gate signals to these windows.

Public API:
  - is_in_killzone(timestamp_utc, zone="any") -> bool

Default windows (UTC, DST-naive — DST handled by caller if needed):
  - "london": 07:00 - 09:00 UTC (London open + 2h)
  - "ny":     13:00 - 15:00 UTC (NY open + 2h)
  - "any":    matches either window

Pure function. Times are STRICT inequalities at boundaries.
"""

from __future__ import annotations

__version__ = "1.0.0"

from .core import is_in_killzone

__all__ = ["is_in_killzone"]
