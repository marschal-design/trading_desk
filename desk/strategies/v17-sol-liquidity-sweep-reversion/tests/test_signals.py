"""Signal pipeline tests — phase transitions + sub-step behavior.

End-to-end signal generation against real research data is in 7k.6
(reconciliation via replay_strategy.py). These tests exercise the
state machine transitions in isolation.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from _helpers import MockAccountHandle, make_bar, make_flat_series
from v17_strategy import V17SolLiquiditySweepReversion


class TestNoSignalOnInsufficientHistory:
    def test_h1_idle_with_few_bars_no_transition(self, tmp_path: Path) -> None:
        s = V17SolLiquiditySweepReversion(instance_path=tmp_path)
        s.init()
        s.start(MockAccountHandle())

        # Only 5 H1 bars — way below sweep_lookback_bars_1h (30)
        for bar in make_flat_series(
            n=5, timeframe="H1",
            start=datetime(2026, 1, 1, tzinfo=UTC), step_minutes=60,
        ):
            s.on_candle(bar)

        assert s.state["phase"] == "idle"

    def test_m5_buffer_warmup_no_crash(self, tmp_path: Path) -> None:
        """Feed lots of M5 bars in idle phase — should buffer + count, no error."""
        s = V17SolLiquiditySweepReversion(instance_path=tmp_path)
        s.init()
        s.start(MockAccountHandle())

        for bar in make_flat_series(n=50, timeframe="M5"):
            s.on_candle(bar)

        assert s.state["phase"] == "idle"
        assert s.state["candles_seen"]["M5"] == 50


class TestHtfBiasLazyConstruction:
    """v1.1.0 literal port: HtfBiasFilter is constructed lazily on first
    sweep detection that needs HTF context (not pre-computed on H4 events
    like v1.0.0). This test verifies the lazy construction invariant —
    full pipeline behavior is covered by reconciliation tests in 7k.6.
    """

    def test_bias_filter_unconstructed_until_sweep_attempt(self, tmp_path: Path) -> None:
        s = V17SolLiquiditySweepReversion(instance_path=tmp_path)
        s.init()
        s.start(MockAccountHandle())

        # Feed H4 bars only — _bias should stay None (no sweep detection yet)
        for bar in make_flat_series(
            n=60, timeframe="H4",
            start=datetime(2026, 1, 1, tzinfo=UTC), step_minutes=240,
        ):
            s.on_candle(bar)
        # Lazy: _bias not constructed without a sweep trigger
        assert s._bias is None

    def test_bias_invalidated_on_new_h4_bar(self, tmp_path: Path) -> None:
        """When new H4 closes, cached _bias is invalidated for fresh recompute."""
        s = V17SolLiquiditySweepReversion(instance_path=tmp_path)
        s.init()
        s.start(MockAccountHandle())
        # Simulate prior construction
        s._bias = object()  # placeholder non-None sentinel
        # New H4 bar arrives → cache invalidated
        bar = make_bar(
            open_time=datetime(2026, 1, 1, tzinfo=UTC),
            timeframe="H4", open_p=100.0, high=100.1, low=99.9, close=100.0,
        )
        s.on_candle(bar)
        assert s._bias is None


class TestStateMachineResets:
    def test_kill_clears_position(self, tmp_path: Path) -> None:
        s = V17SolLiquiditySweepReversion(instance_path=tmp_path)
        s.init()
        handle = MockAccountHandle()
        s.start(handle)

        # Manually inject in_position state
        s.state.update({
            "phase": "in_position",
            "open_ticket": 9999,
            "open_direction": "LONG",
            "open_entry_price": 100.0,
        })

        s.kill()

        assert s.state["phase"] == "idle"
        assert s.state["open_ticket"] is None
        # kill() should issue a close_position
        assert len(handle.closes) == 1
        assert handle.closes[0].ticket_id == 9999
        assert handle.closes[0].reason == "crisis_kill"

    def test_reset_pipeline_clears_sweep_fvg(self, tmp_path: Path) -> None:
        """v1.1.0: _reset_pipeline() consolidates phase/sweep/fvg cleanup.
        State field names changed: sweep_info, fvg_info, expected_trade_direction.
        """
        s = V17SolLiquiditySweepReversion(instance_path=tmp_path)
        s.init()
        s.start(MockAccountHandle())

        # Inject mid-pipeline state using v1.1.0 field names
        s.state["phase"] = "fvg_pending"
        s.state["sweep_info"] = {"direction": "up", "swing_level": 100.0}
        s.state["fvg_info"] = {"direction": "bearish", "zone_low": 99.0, "zone_high": 100.0}
        s.state["sweep_zone"] = (99.0, 101.0)
        s.state["expected_trade_direction"] = "short"
        s.state["fvg_activation_time_iso"] = "2026-01-01T00:00:00+00:00"

        s._reset_pipeline()

        assert s.state["phase"] == "idle"
        assert s.state["sweep_info"] is None
        assert s.state["fvg_info"] is None
        assert s.state["sweep_zone"] is None
        assert s.state["expected_trade_direction"] is None
        assert s.state["fvg_activation_time_iso"] is None


class TestCooldownAnchor:
    """v1.1.0: cooldown uses last_exit_bar_5m_idx anchor + bar-index delta
    instead of a countdown counter. Verifies the close event sets the anchor.
    """

    def test_close_event_sets_last_exit_bar_idx(self, tmp_path: Path) -> None:
        from _helpers import make_close_event, make_fill_event
        s = V17SolLiquiditySweepReversion(instance_path=tmp_path)
        s.init()
        s.start(MockAccountHandle())

        # Bring M5 counter to known value via flat bars
        for bar in make_flat_series(n=10, timeframe="M5"):
            s.on_candle(bar)
        assert s.state["candles_seen"]["M5"] == 10
        assert s.state["last_exit_bar_5m_idx"] is None  # no close yet

        # Stage a position, fire fill + close
        s.state["pending"] = True
        s.state["staged_entry"] = {
            "stop_price": 99.0, "tp1_price": 102.0, "tp2_price": 105.0,
            "lots": 0.1, "direction": "LONG",
        }
        s.on_position_update(make_fill_event(
            ticket_id=1234, fill_price=100.0, stop_price=99.0, target_price=105.0,
        ))
        s.on_position_update(make_close_event(
            ticket_id=1234, exit_price=103.0, exit_reason="tp_hit", r_multiple=3.0,
        ))

        # Cooldown anchor set to M5 counter at close - 1
        assert s.state["last_exit_bar_5m_idx"] == 9
