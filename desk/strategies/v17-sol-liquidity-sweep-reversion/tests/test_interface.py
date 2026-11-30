"""StrategyBase v2 ABC conformance for V17 SOL Liquidity Sweep Reversion."""

from __future__ import annotations

from pathlib import Path

from v17_strategy import V17SolLiquiditySweepReversion


class TestStrategyBaseConformance:
    def test_inherits_from_strategy_base(self) -> None:
        from modules.strategy_harness import StrategyBase
        assert issubclass(V17SolLiquiditySweepReversion, StrategyBase)

    def test_class_attributes(self) -> None:
        assert V17SolLiquiditySweepReversion.name == "v17-sol-liquidity-sweep-reversion"
        assert V17SolLiquiditySweepReversion.magic_base == 17001  # magic → magic_base (Phase 9.B)
        assert V17SolLiquiditySweepReversion.template_version == "1.1.0"

    def test_required_abstract_methods_implemented(self) -> None:
        """All ABC abstract methods must be concrete on V17."""
        required = {
            "init", "start", "stop", "kill",
            "heartbeat", "get_state", "update_config",
            "on_position_update", "on_candle",
        }
        for method_name in required:
            assert hasattr(V17SolLiquiditySweepReversion, method_name), (
                f"missing required method: {method_name}"
            )
            method = getattr(V17SolLiquiditySweepReversion, method_name)
            assert callable(method)

    def test_init_returns_true(self, tmp_path: Path) -> None:
        strat = V17SolLiquiditySweepReversion(instance_path=tmp_path)
        assert strat.init() is True

    def test_start_binds_account(self, tmp_path: Path) -> None:
        from _helpers import MockAccountHandle
        strat = V17SolLiquiditySweepReversion(instance_path=tmp_path)
        strat.init()
        handle = MockAccountHandle()
        assert strat.start(handle) is True
        assert strat.account is handle

    def test_heartbeat_returns_required_keys(self, tmp_path: Path) -> None:
        strat = V17SolLiquiditySweepReversion(instance_path=tmp_path)
        strat.init()
        hb = strat.heartbeat()
        # ABC requires status + last_action; V17 adds phase, candles_seen_*,
        # trades_total, cooldown_remaining_m5, etc.
        for key in ("status", "last_action", "phase", "open_positions_count"):
            assert key in hb, f"heartbeat missing key: {key}"
        assert hb["status"] == "running"

    def test_get_state_is_json_serializable(self, tmp_path: Path) -> None:
        import json
        strat = V17SolLiquiditySweepReversion(instance_path=tmp_path)
        strat.init()
        state = strat.get_state()
        # Round-trip via JSON must work — state is the recovery format
        serialized = json.dumps(state)
        restored = json.loads(serialized)
        assert restored["phase"] == "idle"

    def test_kill_when_idle_does_not_crash(self, tmp_path: Path) -> None:
        from _helpers import MockAccountHandle
        strat = V17SolLiquiditySweepReversion(instance_path=tmp_path)
        strat.init()
        strat.start(MockAccountHandle())
        assert strat.kill() is True
        assert strat.state["phase"] == "idle"
