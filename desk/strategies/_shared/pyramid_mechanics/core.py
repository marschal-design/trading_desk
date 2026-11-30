"""Pyramid sizing curves + add-trigger checks."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class PyramidPlan:
    """Configuration for a pyramiding strategy.

    sizing_curve: fractions of TOTAL position size per leg, summing to 1.0.
                  E.g. [0.5, 0.3, 0.2] = first leg 50%, second 30%, third 20%.
    add_triggers_r: R-multiples (from entry) at which each subsequent leg
                    adds. len = len(sizing_curve) - 1 (no trigger for leg 1
                    — that's the initial entry). E.g. [0.5, 1.0] = add leg 2
                    at +0.5R, leg 3 at +1.0R.

    Validation in __post_init__: sizing_curve sums to ~1.0, lengths match,
    triggers monotonically increasing.
    """

    sizing_curve: tuple[float, ...]
    add_triggers_r: tuple[float, ...]

    def __post_init__(self) -> None:
        if not self.sizing_curve:
            raise ValueError("sizing_curve must be non-empty")
        if abs(sum(self.sizing_curve) - 1.0) > 1e-6:
            raise ValueError(
                f"sizing_curve must sum to 1.0; got {sum(self.sizing_curve)}"
            )
        if any(s <= 0 for s in self.sizing_curve):
            raise ValueError("all sizing_curve fractions must be > 0")
        if len(self.add_triggers_r) != len(self.sizing_curve) - 1:
            raise ValueError(
                f"add_triggers_r len ({len(self.add_triggers_r)}) must equal"
                f" len(sizing_curve)-1 ({len(self.sizing_curve) - 1})"
            )
        # Triggers must be monotonically increasing
        for i in range(1, len(self.add_triggers_r)):
            if self.add_triggers_r[i] <= self.add_triggers_r[i - 1]:
                raise ValueError(
                    f"add_triggers_r must be monotonically increasing; "
                    f"got {self.add_triggers_r}"
                )

    @property
    def max_legs(self) -> int:
        return len(self.sizing_curve)


def should_add_leg(
    *,
    plan: PyramidPlan,
    leg_count: int,
    current_r: float,
) -> bool:
    """True if a new pyramid leg should be added.

    Args:
        plan: pyramid configuration
        leg_count: current number of opened legs (initial entry counted as 1)
        current_r: position's current R-multiple (from entry)

    Returns:
        True iff leg_count < max_legs AND current_r >= plan.add_triggers_r[leg_count - 1].

    Raises:
        ValueError: leg_count < 1 (initial entry is leg 1).
    """
    if leg_count < 1:
        raise ValueError(f"leg_count must be >= 1 (initial = 1), got {leg_count}")
    if leg_count >= plan.max_legs:
        return False
    trigger = plan.add_triggers_r[leg_count - 1]
    return current_r >= trigger


def leg_size_for(
    *,
    plan: PyramidPlan,
    leg_count: int,
    total_lots: float,
) -> float:
    """Lot size for a specific leg number.

    Args:
        plan: pyramid configuration
        leg_count: 1-indexed (1 = initial entry, 2 = first add, etc.)
        total_lots: total position size budget across all legs

    Returns:
        Lots for this specific leg (total_lots × sizing_curve fraction).

    Raises:
        ValueError: leg_count out of range or total_lots <= 0.
    """
    if leg_count < 1 or leg_count > plan.max_legs:
        raise ValueError(
            f"leg_count {leg_count} out of range [1, {plan.max_legs}]"
        )
    if total_lots <= 0:
        raise ValueError(f"total_lots must be > 0, got {total_lots}")
    return total_lots * plan.sizing_curve[leg_count - 1]


def cumulative_size_through(
    plan: PyramidPlan,
    leg_count: int,
    total_lots: float,
) -> float:
    """Convenience: cumulative lots accumulated through `leg_count` legs."""
    if leg_count < 1 or leg_count > plan.max_legs:
        raise ValueError(
            f"leg_count {leg_count} out of range [1, {plan.max_legs}]"
        )
    if total_lots <= 0:
        raise ValueError(f"total_lots must be > 0, got {total_lots}")
    return total_lots * sum(plan.sizing_curve[:leg_count])
