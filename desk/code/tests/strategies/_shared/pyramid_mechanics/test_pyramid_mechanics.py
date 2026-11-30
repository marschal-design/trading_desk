"""Tests for strategies._shared.pyramid_mechanics."""

from __future__ import annotations

import pytest
from strategies._shared.pyramid_mechanics import (
    PyramidPlan,
    cumulative_size_through,
    leg_size_for,
    should_add_leg,
)


class TestPyramidPlan:
    def test_basic_plan(self) -> None:
        plan = PyramidPlan(
            sizing_curve=(0.5, 0.3, 0.2),
            add_triggers_r=(0.5, 1.0),
        )
        assert plan.max_legs == 3

    def test_sizing_curve_must_sum_to_one(self) -> None:
        with pytest.raises(ValueError, match="sum to 1"):
            PyramidPlan(sizing_curve=(0.5, 0.3), add_triggers_r=(0.5,))

    def test_trigger_length_mismatch(self) -> None:
        with pytest.raises(ValueError, match="add_triggers_r len"):
            PyramidPlan(
                sizing_curve=(0.5, 0.3, 0.2),
                add_triggers_r=(0.5,),  # should be 2 entries
            )

    def test_triggers_must_be_monotonic(self) -> None:
        with pytest.raises(ValueError, match="monotonically"):
            PyramidPlan(
                sizing_curve=(0.5, 0.3, 0.2),
                add_triggers_r=(1.0, 0.5),  # decreasing
            )


class TestShouldAddLeg:
    def test_below_trigger_no(self) -> None:
        plan = PyramidPlan((0.5, 0.5), (0.5,))
        assert should_add_leg(plan=plan, leg_count=1, current_r=0.3) is False

    def test_at_trigger_yes(self) -> None:
        plan = PyramidPlan((0.5, 0.5), (0.5,))
        assert should_add_leg(plan=plan, leg_count=1, current_r=0.5) is True

    def test_max_legs_reached_no(self) -> None:
        plan = PyramidPlan((0.5, 0.5), (0.5,))
        assert should_add_leg(plan=plan, leg_count=2, current_r=10.0) is False

    def test_leg_count_zero_raises(self) -> None:
        plan = PyramidPlan((1.0,), ())
        with pytest.raises(ValueError, match=">= 1"):
            should_add_leg(plan=plan, leg_count=0, current_r=0.5)


class TestLegSizeFor:
    def test_returns_fraction_of_total(self) -> None:
        plan = PyramidPlan((0.5, 0.3, 0.2), (0.5, 1.0))
        assert leg_size_for(plan=plan, leg_count=1, total_lots=10.0) == 5.0
        assert leg_size_for(plan=plan, leg_count=2, total_lots=10.0) == 3.0
        assert leg_size_for(plan=plan, leg_count=3, total_lots=10.0) == 2.0

    def test_out_of_range_raises(self) -> None:
        plan = PyramidPlan((1.0,), ())
        with pytest.raises(ValueError, match="out of range"):
            leg_size_for(plan=plan, leg_count=2, total_lots=10.0)


class TestCumulativeSizeThrough:
    def test_cumulative(self) -> None:
        plan = PyramidPlan((0.5, 0.3, 0.2), (0.5, 1.0))
        assert cumulative_size_through(plan, 1, 10.0) == 5.0
        assert cumulative_size_through(plan, 2, 10.0) == 8.0
        assert cumulative_size_through(plan, 3, 10.0) == 10.0
