"""StrategyOrchestrator tests — start/stop/dispatch/state persistence."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from db.base import PlatformBase, create_engine_for_db
from db.models import Account, Strategy
from modules.candle_importer.models import Bar, Timeframe
from modules.strategy_harness import (
    OrchestratorError,
    StrategyOrchestrator,
    TemplateLoader,
    save_state_atomic,
    spawn_instance,
)

# Reuse the MockAccountHandle from test_strategy_base
from .test_strategy_base import MockAccountHandle

FIXTURE_ROOT = Path(__file__).resolve().parents[2] / "fixtures" / "dummy_strategy"


@pytest.fixture
def platform_engine(tmp_path: Path):
    engine = create_engine_for_db(tmp_path / "platform.db")
    PlatformBase.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(
            Strategy(
                strategy_id="dummy",
                name="dummy",
                magic_base=9999,
                template_path=str(FIXTURE_ROOT),
                template_version="0.2.0",
                interface_version=2,
                status="ready",
                enabled=True,
            )
        )
        session.add(
            Account(
                account_id="demo1",
                broker="ic_markets",
                account_type="demo",
                daily_dd_budget_pct=5.0,
            )
        )
        session.add(
            Account(
                account_id="demo2",
                broker="ic_markets",
                account_type="demo",
                daily_dd_budget_pct=5.0,
            )
        )
        session.commit()
    yield engine
    engine.dispose()


def _bar(close: float = 0.65, minute: int = 0) -> Bar:
    ts = datetime(2026, 5, 11, 9, minute, tzinfo=UTC)
    return Bar(
        symbol="AUDUSD",
        timeframe=Timeframe.M1,
        open_time_utc=ts,
        open=close - 0.0001,
        high=close + 0.0001,
        low=close - 0.0002,
        close=close,
        volume=100.0,
        source="test",
    )


def _load_and_spawn(tmp_path: Path, engine, *, account_id="demo1", run_tag="run1"):
    """Helper: load template + spawn instance + load the spawned strategy class."""
    loaded = TemplateLoader().load(FIXTURE_ROOT)
    result = spawn_instance(
        loaded_template=loaded,
        instance_root=tmp_path / "instances",
        account_id=account_id,
        run_tag=run_tag,
        engine=engine,
    )
    # Load the COPIED strategy.py from instance_path (not the template) so
    # state.json reads/writes are co-located.
    import importlib.util
    import sys

    unique = f"_inst_{result.instance_id.replace('.', '_')}"
    spec = importlib.util.spec_from_file_location(unique, result.instance_path / "strategy.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[unique] = mod
    spec.loader.exec_module(mod)
    strategy = mod.DummyStrategy(instance_path=result.instance_path)
    return result, strategy


# ---------- Lifecycle ----------


class TestLifecycle:
    def test_start_then_stop(self, tmp_path: Path, platform_engine) -> None:
        orch = StrategyOrchestrator()
        spawned, strat = _load_and_spawn(tmp_path, platform_engine)
        handle = MockAccountHandle("demo1")
        live = orch.start_instance(
            instance_id=spawned.instance_id,
            strategy=strat,
            account_handle=handle,
            state_path=spawned.instance_path / "state.json",
        )
        assert live.started_at is not None
        assert orch.has(spawned.instance_id)

        orch.stop_instance(spawned.instance_id)
        assert not orch.has(spawned.instance_id)

    def test_double_start_raises(self, tmp_path: Path, platform_engine) -> None:
        orch = StrategyOrchestrator()
        spawned, strat = _load_and_spawn(tmp_path, platform_engine)
        handle = MockAccountHandle("demo1")
        orch.start_instance(
            instance_id=spawned.instance_id,
            strategy=strat,
            account_handle=handle,
            state_path=spawned.instance_path / "state.json",
        )
        with pytest.raises(OrchestratorError, match="already running"):
            orch.start_instance(
                instance_id=spawned.instance_id,
                strategy=strat,
                account_handle=handle,
                state_path=spawned.instance_path / "state.json",
            )

    def test_dispatch_to_unknown_raises(self, tmp_path: Path, platform_engine) -> None:
        orch = StrategyOrchestrator()
        with pytest.raises(OrchestratorError, match="Unknown"):
            orch.dispatch_candle("never.spawned", _bar())


# ---------- Event dispatch ----------


class TestDispatch:
    def test_candle_dispatch_fires_signal(self, tmp_path: Path, platform_engine) -> None:
        orch = StrategyOrchestrator()
        spawned, strat = _load_and_spawn(tmp_path, platform_engine)
        handle = MockAccountHandle("demo1")
        orch.start_instance(
            instance_id=spawned.instance_id,
            strategy=strat,
            account_handle=handle,
            state_path=spawned.instance_path / "state.json",
        )
        # 5 candles → dummy fires signal on the 5th
        for i in range(5):
            orch.dispatch_candle(spawned.instance_id, _bar(minute=i))
        assert len(handle.placed_orders) == 1

    def test_crisis_kill_all_propagates(self, tmp_path: Path, platform_engine) -> None:
        orch = StrategyOrchestrator()
        spawned1, strat1 = _load_and_spawn(tmp_path, platform_engine, run_tag="run1")
        spawned2, strat2 = _load_and_spawn(
            tmp_path, platform_engine, account_id="demo2", run_tag="run1"
        )
        h1 = MockAccountHandle("demo1")
        h2 = MockAccountHandle("demo2")
        # v2: attach strategy so mock delivers FillEvent → promotes pending → open
        h1.attach_strategy(strat1)
        h2.attach_strategy(strat2)
        orch.start_instance(
            instance_id=spawned1.instance_id,
            strategy=strat1,
            account_handle=h1,
            state_path=spawned1.instance_path / "state.json",
        )
        orch.start_instance(
            instance_id=spawned2.instance_id,
            strategy=strat2,
            account_handle=h2,
            state_path=spawned2.instance_path / "state.json",
        )
        # Open positions on both
        for i in range(5):
            orch.dispatch_candle(spawned1.instance_id, _bar(minute=i))
            orch.dispatch_candle(spawned2.instance_id, _bar(minute=i))
        assert strat1.state["open_ticket"] is not None
        assert strat2.state["open_ticket"] is not None

        orch.dispatch_crisis("kill_all")
        assert strat1.state["open_ticket"] is None
        assert strat2.state["open_ticket"] is None
        # Both broker handles should have received a close
        assert any(t[1] == "crisis_kill" for t in h1.closed_tickets)
        assert any(t[1] == "crisis_kill" for t in h2.closed_tickets)

    def test_config_update_bucket_b_accepted(self, tmp_path: Path, platform_engine) -> None:
        orch = StrategyOrchestrator()
        spawned, strat = _load_and_spawn(tmp_path, platform_engine)
        handle = MockAccountHandle("demo1")
        orch.start_instance(
            instance_id=spawned.instance_id,
            strategy=strat,
            account_handle=handle,
            state_path=spawned.instance_path / "state.json",
        )
        assert orch.dispatch_config_update(spawned.instance_id, {"risk_per_trade_pct": 0.1})

    def test_config_update_bucket_a_rejected(self, tmp_path: Path, platform_engine) -> None:
        orch = StrategyOrchestrator()
        spawned, strat = _load_and_spawn(tmp_path, platform_engine)
        handle = MockAccountHandle("demo1")
        orch.start_instance(
            instance_id=spawned.instance_id,
            strategy=strat,
            account_handle=handle,
            state_path=spawned.instance_path / "state.json",
        )
        assert not orch.dispatch_config_update(spawned.instance_id, {"signal_every_n_candles": 1})


# ---------- State persistence + recovery ----------


class TestStatePersistence:
    def test_tick_heartbeats_writes_state(self, tmp_path: Path, platform_engine) -> None:
        orch = StrategyOrchestrator()
        spawned, strat = _load_and_spawn(tmp_path, platform_engine)
        handle = MockAccountHandle("demo1")
        orch.start_instance(
            instance_id=spawned.instance_id,
            strategy=strat,
            account_handle=handle,
            state_path=spawned.instance_path / "state.json",
        )
        for i in range(3):
            orch.dispatch_candle(spawned.instance_id, _bar(minute=i))
        out = orch.tick_heartbeats()
        assert spawned.instance_id in out
        sp = spawned.instance_path / "state.json"
        assert sp.is_file()
        data = json.loads(sp.read_text())
        assert data["candles_seen"] == 3
        assert "_meta" in data
        assert data["_meta"]["instance_id"] == spawned.instance_id

    def test_stop_persists_final_state(self, tmp_path: Path, platform_engine) -> None:
        orch = StrategyOrchestrator()
        spawned, strat = _load_and_spawn(tmp_path, platform_engine)
        handle = MockAccountHandle("demo1")
        orch.start_instance(
            instance_id=spawned.instance_id,
            strategy=strat,
            account_handle=handle,
            state_path=spawned.instance_path / "state.json",
        )
        for i in range(3):
            orch.dispatch_candle(spawned.instance_id, _bar(minute=i))
        orch.stop_instance(spawned.instance_id)

        sp = spawned.instance_path / "state.json"
        assert sp.is_file()
        data = json.loads(sp.read_text())
        assert data["last_action"] == "stopped"

    def test_restore_state_on_restart(self, tmp_path: Path, platform_engine) -> None:
        # First boot: run 3 candles, stop
        orch = StrategyOrchestrator()
        spawned, strat = _load_and_spawn(tmp_path, platform_engine)
        handle = MockAccountHandle("demo1")
        orch.start_instance(
            instance_id=spawned.instance_id,
            strategy=strat,
            account_handle=handle,
            state_path=spawned.instance_path / "state.json",
        )
        for i in range(3):
            orch.dispatch_candle(spawned.instance_id, _bar(minute=i))
        orch.stop_instance(spawned.instance_id)

        # Second boot: same instance folder, fresh orchestrator + fresh strategy
        import importlib.util
        import sys

        unique = "_inst_dummy_9999_demo1_run1_v2"
        spec = importlib.util.spec_from_file_location(unique, spawned.instance_path / "strategy.py")
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        sys.modules[unique] = mod
        spec.loader.exec_module(mod)
        strat2 = mod.DummyStrategy(instance_path=spawned.instance_path)

        orch2 = StrategyOrchestrator()
        handle2 = MockAccountHandle("demo1")
        live = orch2.start_instance(
            instance_id=spawned.instance_id,
            strategy=strat2,
            account_handle=handle2,
            state_path=spawned.instance_path / "state.json",
        )
        # State restored from disk
        assert strat2.state["candles_seen"] == 3
        assert live.needs_reconcile is False  # no open positions on stop

    def test_corrupt_state_falls_to_prev(self, tmp_path: Path, platform_engine) -> None:
        # Boot, save state, save again (creates prev), then corrupt main
        spawned, strat = _load_and_spawn(tmp_path, platform_engine)
        sp = spawned.instance_path / "state.json"
        save_state_atomic({"candles_seen": 7, "last_action": "v1"}, sp)
        save_state_atomic({"candles_seen": 8, "last_action": "v2"}, sp)
        sp.write_text("{not json", encoding="utf-8")

        orch = StrategyOrchestrator()
        handle = MockAccountHandle("demo1")
        orch.start_instance(
            instance_id=spawned.instance_id,
            strategy=strat,
            account_handle=handle,
            state_path=sp,
        )
        # state.prev.json had v1 (candles_seen=7)
        assert strat.state["candles_seen"] == 7

    def test_open_positions_sets_needs_reconcile(self, tmp_path: Path, platform_engine) -> None:
        spawned, strat = _load_and_spawn(tmp_path, platform_engine)
        sp = spawned.instance_path / "state.json"
        save_state_atomic({"open_ticket": 100, "open_positions_count": 1, "candles_seen": 5}, sp)
        orch = StrategyOrchestrator()
        handle = MockAccountHandle("demo1")
        live = orch.start_instance(
            instance_id=spawned.instance_id,
            strategy=strat,
            account_handle=handle,
            state_path=sp,
        )
        assert live.needs_reconcile is True


# ---------- Multi-instance isolation ----------


class TestMultiInstance:
    def test_two_instances_isolated_state(self, tmp_path: Path, platform_engine) -> None:
        orch = StrategyOrchestrator()
        s1, st1 = _load_and_spawn(tmp_path, platform_engine, run_tag="run1")
        s2, st2 = _load_and_spawn(tmp_path, platform_engine, account_id="demo2", run_tag="run1")
        h1 = MockAccountHandle("demo1")
        h2 = MockAccountHandle("demo2")
        orch.start_instance(
            instance_id=s1.instance_id,
            strategy=st1,
            account_handle=h1,
            state_path=s1.instance_path / "state.json",
        )
        orch.start_instance(
            instance_id=s2.instance_id,
            strategy=st2,
            account_handle=h2,
            state_path=s2.instance_path / "state.json",
        )

        # Drive different candle counts
        for i in range(5):
            orch.dispatch_candle(s1.instance_id, _bar(minute=i))
        for i in range(7):
            orch.dispatch_candle(s2.instance_id, _bar(minute=i))

        assert st1.state["candles_seen"] == 5
        assert st2.state["candles_seen"] == 7
        # Each handle saw only its own orders
        assert len(h1.placed_orders) == 1
        assert len(h2.placed_orders) == 1

        orch.tick_heartbeats()
        # Separate state.json files
        d1 = json.loads((s1.instance_path / "state.json").read_text())
        d2 = json.loads((s2.instance_path / "state.json").read_text())
        assert d1["candles_seen"] == 5
        assert d2["candles_seen"] == 7
