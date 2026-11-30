"""pyramid_mechanics — sizing curves + add triggers for pyramiding strats.

Pyramiding = adding to a winning position at predefined favorable points.
Critical mechanics: size curve (initial larger, adds smaller to avoid
top-heavy avg), trigger thresholds (typically in R-multiples from entry),
position-keeping (track which legs added).

Public API:
  - PyramidPlan dataclass (sizing_curve, add_triggers_r, max_legs)
  - should_add_leg(*, plan, leg_count, current_r) -> bool
  - leg_size_for(*, plan, leg_count, total_lots) -> float
  - cumulative_size_through(*, plan, leg_count, total_lots) -> float

Pure functions. Strategy keeps own state of which legs added (via
pending_set / open_tickets pattern from STRATEGY_TEMPLATE_GUIDE §4.3).
"""

from __future__ import annotations

__version__ = "1.0.0"

from .core import PyramidPlan, cumulative_size_through, leg_size_for, should_add_leg

__all__ = ["PyramidPlan", "cumulative_size_through", "leg_size_for", "should_add_leg"]
