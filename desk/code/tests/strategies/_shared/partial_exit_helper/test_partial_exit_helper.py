"""Tests for strategies._shared.partial_exit_helper."""

from __future__ import annotations

import pytest
from strategies._shared.partial_exit_helper import (
    build_partial_exit_plan,
    should_take_partial,
)

# ---------- should_take_partial ----------


class TestShouldTakePartial:
    def test_long_at_tp1_fires(self) -> None:
        assert (
            should_take_partial(
                direction="long",
                entry_price=100.0,
                current_price=110.0,
                tp1_price=110.0,
            )
            is True
        )

    def test_long_above_tp1_fires(self) -> None:
        assert (
            should_take_partial(
                direction="long",
                entry_price=100.0,
                current_price=112.0,
                tp1_price=110.0,
            )
            is True
        )

    def test_long_below_tp1_no_fire(self) -> None:
        assert (
            should_take_partial(
                direction="long",
                entry_price=100.0,
                current_price=109.0,
                tp1_price=110.0,
            )
            is False
        )

    def test_short_at_tp1_fires(self) -> None:
        assert (
            should_take_partial(
                direction="short",
                entry_price=100.0,
                current_price=90.0,
                tp1_price=90.0,
            )
            is True
        )

    def test_short_above_tp1_no_fire(self) -> None:
        assert (
            should_take_partial(
                direction="short",
                entry_price=100.0,
                current_price=92.0,
                tp1_price=90.0,
            )
            is False
        )

    def test_already_taken_blocks(self) -> None:
        assert (
            should_take_partial(
                direction="long",
                entry_price=100.0,
                current_price=120.0,
                tp1_price=110.0,
                already_taken=True,
            )
            is False
        )

    def test_invalid_tp1_long_raises(self) -> None:
        with pytest.raises(ValueError, match="tp1_price.*must be > entry"):
            should_take_partial(
                direction="long",
                entry_price=100.0,
                current_price=95.0,
                tp1_price=90.0,
            )

    def test_invalid_tp1_short_raises(self) -> None:
        with pytest.raises(ValueError, match="tp1_price.*must be < entry"):
            should_take_partial(
                direction="short",
                entry_price=100.0,
                current_price=105.0,
                tp1_price=110.0,
            )

    def test_invalid_direction_raises(self) -> None:
        with pytest.raises(ValueError, match="must be 'long' or 'short'"):
            should_take_partial(
                direction="sideways",
                entry_price=100.0,
                current_price=105.0,
                tp1_price=110.0,
            )


# ---------- build_partial_exit_plan ----------


class TestBuildPartialExitPlan:
    def test_long_basic_plan(self) -> None:
        plan = build_partial_exit_plan(
            direction="long",
            entry_price=100.0,
            fraction=0.5,
        )
        assert plan.close_fraction == 0.5
        assert plan.close_reason == "partial_tp1"
        assert plan.modify_to_be_price == 100.0  # exact BE
        assert plan.modify_reason == "be_move"

    def test_short_basic_plan(self) -> None:
        plan = build_partial_exit_plan(
            direction="short",
            entry_price=100.0,
            fraction=0.5,
        )
        assert plan.modify_to_be_price == 100.0

    def test_long_with_be_buffer(self) -> None:
        # Lock in tiny profit: SL at entry + 0.05 for long
        plan = build_partial_exit_plan(
            direction="long",
            entry_price=100.0,
            fraction=0.5,
            be_buffer_price=0.05,
        )
        assert plan.modify_to_be_price == 100.05

    def test_short_with_be_buffer(self) -> None:
        plan = build_partial_exit_plan(
            direction="short",
            entry_price=100.0,
            fraction=0.5,
            be_buffer_price=0.05,
        )
        assert plan.modify_to_be_price == 99.95

    def test_custom_reasons(self) -> None:
        plan = build_partial_exit_plan(
            direction="long",
            entry_price=100.0,
            close_reason="scale_out_50pct",
            modify_reason="lock_be",
        )
        assert plan.close_reason == "scale_out_50pct"
        assert plan.modify_reason == "lock_be"

    def test_fraction_out_of_range_raises(self) -> None:
        with pytest.raises(ValueError, match="fraction must be"):
            build_partial_exit_plan(direction="long", entry_price=100.0, fraction=0.0)
        with pytest.raises(ValueError, match="fraction must be"):
            build_partial_exit_plan(direction="long", entry_price=100.0, fraction=1.0)

    def test_negative_buffer_raises(self) -> None:
        with pytest.raises(ValueError, match="be_buffer_price must be >= 0"):
            build_partial_exit_plan(
                direction="long",
                entry_price=100.0,
                be_buffer_price=-0.05,
            )

    def test_invalid_direction_raises(self) -> None:
        with pytest.raises(ValueError, match="must be 'long' or 'short'"):
            build_partial_exit_plan(direction="sideways", entry_price=100.0)
