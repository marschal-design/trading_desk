"""timeframe_utils — timeframe conversion + comparison helpers.

Public API:
  - tf_to_seconds(tf)        — "M5" → 300, "H1" → 3600, etc.
  - tf_to_minutes(tf)        — "M5" → 5
  - is_higher_tf(a, b)       — "H1" higher than "M5"
  - resample_bars(bars, to_tf) — group lower-TF bars into higher-TF bars

Accepts either str ("M5", "H1") or `Timeframe` enum members. Resampling produces
new Bar objects with aggregated OHLCV and timestamp at the bucket-open time.
"""

from __future__ import annotations

__version__ = "1.0.0"

from .core import (
    is_higher_tf,
    resample_bars,
    tf_to_minutes,
    tf_to_seconds,
)

__all__ = [
    "is_higher_tf",
    "resample_bars",
    "tf_to_minutes",
    "tf_to_seconds",
]
