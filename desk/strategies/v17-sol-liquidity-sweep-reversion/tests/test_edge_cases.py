"""Edge cases: cooldown, skip hours, window expirations, missing prereqs."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from _helpers import MockAccountHandle, make_bar
from v17_strategy import V17SolLiquiditySweepReversion


class TestPipelineReset:
    """v1.1.0: FVG/BS window expiry triggers _reset_pipeline.
    Time-based windows (research mirror) — full expiry trigger needs realistic
    bar sequences; verified via reconciliation in 7k.6. Here we test the
    state-clearing invariant directly.
    """

    def test_reset_pipeline_clears_sweep_seen_state(self, tmp_path: Path) -> None:
        """Phase=sweep_seen state correctly cleared by _reset_pipeline."""
        s = V17SolLiquiditySweepReversion(instance_path=tmp_path)
        s.init()
        s.start(MockAccountHandle())

        s.state["phase"] = "sweep_seen"
        s.state["sweep_info"] = {
            "direction": "up", "swing_level": 100.0, "wick_extreme": 100.5,
            "close": 99.8, "atr_1h": 0.3,
        }
        s.state["sweep_zone"] = (100.0, 100.5)
        s.state["expected_trade_direction"] = "short"

        s._reset_pipeline()

        assert s.state["phase"] == "idle"
        assert s.state["sweep_info"] is None
        assert s.state["sweep_zone"] is None
        assert s.state["expected_trade_direction"] is None

    def test_reset_pipeline_clears_fvg_pending_state(self, tmp_path: Path) -> None:
        """Phase=fvg_pending state correctly cleared by _reset_pipeline."""
        s = V17SolLiquiditySweepReversion(instance_path=tmp_path)
        s.init()
        s.start(MockAccountHandle())

        s.state["phase"] = "fvg_pending"
        s.state["sweep_info"] = {"direction": "down"}
        s.state["fvg_info"] = {
            "zone_low": 99.0, "zone_high": 100.0, "height": 1.0,
        }
        s.state["fvg_activation_time_iso"] = "2026-01-01T00:00:00+00:00"
        s.state["expected_trade_direction"] = "long"

        s._reset_pipeline()

        assert s.state["phase"] == "idle"
        assert s.state["fvg_info"] is None
        assert s.state["fvg_activation_time_iso"] is None
        assert s.state["expected_trade_direction"] is None


class TestNoAccountSafeCalls:
    def test_on_candle_without_start_returns_safely(self, tmp_path: Path) -> None:
        """If on_candle fires before start() bound account, must not crash."""
        s = V17SolLiquiditySweepReversion(instance_path=tmp_path)
        s.init()
        # NO start() — account is None

        bar = make_bar(
            open_time=datetime(2026, 1, 1, tzinfo=UTC),
            timeframe="M5", open_p=100.0, high=100.1, low=99.9, close=100.0,
        )
        # Should return without error
        s.on_candle(bar)
        # Counter still not incremented because on_candle short-circuited
        assert s.state["candles_seen"]["M5"] == 0


class TestUnsupportedTimeframeIgnored:
    def test_m1_bar_does_not_increment_counters(self, tmp_path: Path) -> None:
        s = V17SolLiquiditySweepReversion(instance_path=tmp_path)
        s.init()
        s.start(MockAccountHandle())

        bar = make_bar(
            open_time=datetime(2026, 1, 1, tzinfo=UTC),
            timeframe="M1",  # not in V17 module.json
            open_p=100.0, high=100.1, low=99.9, close=100.0,
        )
        s.on_candle(bar)

        # None of the V17-tracked counters should advance
        assert s.state["candles_seen"]["M5"] == 0
        assert s.state["candles_seen"]["H1"] == 0
        assert s.state["candles_seen"]["H4"] == 0


class TestHeartbeatReportsCorrectPhase:
    def test_heartbeat_reflects_state_machine_phase(self, tmp_path: Path) -> None:
        s = V17SolLiquiditySweepReversion(instance_path=tmp_path)
        s.init()
        s.start(MockAccountHandle())

        # Initially idle
        assert s.heartbeat()["phase"] == "idle"

        # v1.1.0 phases: idle, sweep_seen, fvg_pending, in_position
        # (BS check is sub-step within fvg_pending, no separate phase)
        s.state["phase"] = "fvg_pending"
        assert s.heartbeat()["phase"] == "fvg_pending"

        # in_position with open_ticket should report 1 open position
        s.state["phase"] = "in_position"
        s.state["open_ticket"] = 5000
        hb = s.heartbeat()
        assert hb["phase"] == "in_position"
        assert hb["open_positions_count"] == 1
