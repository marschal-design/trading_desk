"""ApprovedStrategyRegistry tests — CRUD + assignment lifecycle."""

from __future__ import annotations

from pathlib import Path

import pytest

from db.base import AnalyticsBase, create_engine_for_db
from modules.analytics import ApprovedStrategyRegistry


@pytest.fixture
def registry(tmp_path: Path):
    engine = create_engine_for_db(tmp_path / "analytics.db")
    AnalyticsBase.metadata.create_all(engine)
    yield ApprovedStrategyRegistry(engine)
    engine.dispose()


class TestAdd:
    def test_add_new_strategy(self, registry) -> None:
        row = registry.add(
            strategy_id="audusd-asia",
            version_hash="abc123",
            gates_passed={"backtest_folds": "13/16"},
        )
        assert row.strategy_id == "audusd-asia"
        assert row.assignment is None
        assert row.gates_passed["backtest_folds"] == "13/16"

    def test_add_then_get(self, registry) -> None:
        registry.add(strategy_id="audusd-asia", version_hash="abc")
        got = registry.get("audusd-asia")
        assert got is not None
        assert got.strategy_id == "audusd-asia"

    def test_get_unknown(self, registry) -> None:
        assert registry.get("does-not-exist") is None


class TestAssignmentTransitions:
    def test_mark_assigned(self, registry) -> None:
        registry.add(strategy_id="audusd-asia", version_hash="abc")
        ok = registry.mark_assigned(
            "audusd-asia",
            account_id="demo1",
            instance_id="audusd-asia.1000.demo1.run1",
            mode="demo",
        )
        assert ok is True
        row = registry.get("audusd-asia")
        assert row is not None
        assert row.assignment is not None
        assert row.assignment.account_id == "demo1"
        assert row.assignment.mode == "demo"

    def test_mark_assigned_unknown_returns_false(self, registry) -> None:
        assert (
            registry.mark_assigned(
                "no-such",
                account_id="demo1",
                instance_id="x",
                mode="demo",
            )
            is False
        )

    def test_mark_unassigned(self, registry) -> None:
        registry.add(strategy_id="s", version_hash="v")
        registry.mark_assigned("s", account_id="demo1", instance_id="x", mode="paper")
        ok = registry.mark_unassigned("s")
        assert ok is True
        row = registry.get("s")
        assert row is not None
        assert row.assignment is None


class TestListFilters:
    def test_list_all(self, registry) -> None:
        registry.add(strategy_id="a", version_hash="v1")
        registry.add(strategy_id="b", version_hash="v2")
        assert len(registry.list_all()) == 2

    def test_list_unassigned(self, registry) -> None:
        registry.add(strategy_id="a", version_hash="v1")
        registry.add(strategy_id="b", version_hash="v2")
        registry.mark_assigned("a", account_id="demo1", instance_id="x", mode="demo")
        unassigned = registry.list_unassigned()
        assert [r.strategy_id for r in unassigned] == ["b"]

    def test_list_by_mode_paper_only(self, registry) -> None:
        registry.add(strategy_id="a", version_hash="v1")
        registry.add(strategy_id="b", version_hash="v2")
        registry.add(strategy_id="c", version_hash="v3")
        registry.mark_assigned("a", account_id="paper", instance_id="x1", mode="paper")
        registry.mark_assigned("b", account_id="demo1", instance_id="x2", mode="demo")
        registry.mark_assigned("c", account_id="paper", instance_id="x3", mode="paper")
        paper = registry.list_by_mode("paper")
        assert {r.strategy_id for r in paper} == {"a", "c"}
