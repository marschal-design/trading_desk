"""Partial exit + BE move pattern. Pure functions."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True)
class PartialExitPlan:
    """A plan for taking a partial profit + moving SL to break-even on the rest."""

    close_fraction: float  # what fraction to close at TP1 (e.g. 0.5)
    close_reason: str  # passed to close_position(reason=...)
    modify_to_be_price: float  # new SL = entry price (or entry + buffer for shorts)
    modify_reason: str  # passed to modify_position(reason=...)


def should_take_partial(
    *,
    direction: Literal["long", "short"],
    entry_price: float,
    current_price: float,
    tp1_price: float,
    already_taken: bool = False,
) -> bool:
    """Decide if it's time to take the partial.

    True when the trade has reached or exceeded tp1_price AND we haven't
    already taken the partial.

    Args:
        direction: "long" or "short"
        entry_price: the original fill price
        current_price: latest price (typically bar close)
        tp1_price: the partial-take target
        already_taken: strategy's `state["partial_taken"]` flag

    Returns:
        True if partial should fire now.

    Raises:
        ValueError: if tp1_price is not in the profit direction from entry.
    """
    if already_taken:
        return False
    if direction == "long":
        if tp1_price <= entry_price:
            raise ValueError(
                f"For long, tp1_price ({tp1_price}) must be > entry ({entry_price})"
            )
        return current_price >= tp1_price
    if direction == "short":
        if tp1_price >= entry_price:
            raise ValueError(
                f"For short, tp1_price ({tp1_price}) must be < entry ({entry_price})"
            )
        return current_price <= tp1_price
    raise ValueError(f"direction must be 'long' or 'short', got {direction!r}")


def build_partial_exit_plan(
    *,
    direction: Literal["long", "short"],
    entry_price: float,
    fraction: float = 0.5,
    be_buffer_price: float = 0.0,
    close_reason: str = "partial_tp1",
    modify_reason: str = "be_move",
) -> PartialExitPlan:
    """Build the close+modify plan for a partial exit + BE move.

    Args:
        direction: "long" or "short"
        entry_price: the original fill price
        fraction: how much of the position to close (0.0 < fraction < 1.0).
                  Default 0.5 = take half off.
        be_buffer_price: BE buffer in PRICE units. For longs, new SL = entry +
                         buffer. For shorts, new SL = entry - buffer. Default 0
                         (exact BE). Use small positive value to lock in a
                         tiny profit above entry costs.
        close_reason: free-text passed to close_position
        modify_reason: free-text passed to modify_position

    Returns:
        PartialExitPlan with all the params strategy needs to issue requests.

    Raises:
        ValueError: if fraction not in (0.0, 1.0) or be_buffer_price < 0.
    """
    if not (0.0 < fraction < 1.0):
        raise ValueError(f"fraction must be in (0.0, 1.0), got {fraction}")
    if be_buffer_price < 0:
        raise ValueError(f"be_buffer_price must be >= 0, got {be_buffer_price}")

    if direction == "long":
        modify_price = entry_price + be_buffer_price
    elif direction == "short":
        modify_price = entry_price - be_buffer_price
    else:
        raise ValueError(f"direction must be 'long' or 'short', got {direction!r}")

    return PartialExitPlan(
        close_fraction=fraction,
        close_reason=close_reason,
        modify_to_be_price=modify_price,
        modify_reason=modify_reason,
    )
