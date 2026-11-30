"""trailing_stop — ATR / fixed-pip / chandelier trailing-stop calculators.

Pure compute helpers. Strategy receives a new SL price; if it differs
from current SL, strategy calls `account.modify_position(stop_price=new_sl)`.

Trailing rules NEVER move SL backwards (against position). They only
tighten — caller's responsibility to monitor.

Public API:
  - compute_atr_trail(*, direction, current_price, current_sl, atr, multiplier=3.0) -> float
  - compute_fixed_pip_trail(*, direction, current_price, current_sl, pip_size, pip_distance) -> float
  - compute_chandelier_trail(*, direction, highest_high, lowest_low, atr, multiplier=3.0, current_sl) -> float

Each returns the NEW stop price. Callers compare to current and modify
only if changed.
"""

from __future__ import annotations

__version__ = "1.0.0"

from .core import (
    compute_atr_trail,
    compute_chandelier_trail,
    compute_fixed_pip_trail,
)

__all__ = [
    "compute_atr_trail",
    "compute_chandelier_trail",
    "compute_fixed_pip_trail",
]
