"""State serialization round-trip: save → restore → identical resumption.

Critical for recovery: strategy state.json gets written every position event,
re-hydrated on winglet restart. INT1 fix in 7L preserves ticket_id; this
test suite verifies the WIDER state shape survives JSON round-trip.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

from _helpers import MockAccountHandle, make_flat_series
from v17_strategy import V17SolLiquiditySweepReversion


class TestRoundTrip:
    def test_clean_init_round_trips(self, tmp_path: Path) -> None:
        s1 = V17SolLiquiditySweepReversion(instance_path=tmp_path)
        s1.init()
        s1.start(MockAccountHandle())

        # Serialize via the recovery format
        state_json = json.dumps(s1.get_state())

        # Restore into a fresh strategy
        s2 = V17SolLiquiditySweepReversion(instance_path=tmp_path)
        s2.init()
        s2.state = json.loads(state_json)
        s2.start(MockAccountHandle())

        assert s2.state["phase"] == "idle"
        assert s2.state["candles_seen"]["M5"] == 0

    def test_after_some_bars_state_survives(self, tmp_path: Path) -> None:
        """Buffer state (m5/h1/h4 bars) round-trips correctly."""
        s1 = V17SolLiquiditySweepReversion(instance_path=tmp_path)
        s1.init()
        s1.start(MockAccountHandle())

        # Feed some bars
        for bar in make_flat_series(n=10, timeframe="M5"):
            s1.on_candle(bar)
        for bar in make_flat_series(
            n=5, timeframe="H1",
            start=datetime(2026, 1, 1, tzinfo=UTC), step_minutes=60,
        ):
            s1.on_candle(bar)

        assert s1.state["candles_seen"]["M5"] == 10
        assert s1.state["candles_seen"]["H1"] == 5
        assert len(s1.state["m5_bars"]) == 10
        assert len(s1.state["h1_bars"]) == 5

        state_json = json.dumps(s1.get_state())

        s2 = V17SolLiquiditySweepReversion(instance_path=tmp_path)
        s2.init()
        s2.state = json.loads(state_json)
        s2.start(MockAccountHandle())

        assert s2.state["candles_seen"]["M5"] == 10
        assert len(s2.state["m5_bars"]) == 10
        # First M5 bar should be reconstructible via _df_m5 (v1.1.0 method)
        df = s2._df_m5()
        assert len(df) == 10
        # Bar dicts in state list preserve symbol field
        assert s2.state["m5_bars"][0]["symbol"] == "SOLUSD"

    def test_position_state_survives(self, tmp_path: Path) -> None:
        """Simulated in_position state (INT1 ticket_id preserved)."""
        s1 = V17SolLiquiditySweepReversion(instance_path=tmp_path)
        s1.init()
        s1.start(MockAccountHandle())

        # Manually inject an open-position state (would happen via _on_fill normally)
        s1.state.update({
            "phase": "in_position",
            "open_ticket": 5432,
            "open_direction": "LONG",
            "open_entry_price": 100.5,
            "open_initial_sl": 99.5,
            "open_tp1_price": 102.0,
            "open_tp2_price": 105.0,
            "open_lots": 0.1,
            "open_bars_in_trade_m5": 7,
            "partial_taken": False,
        })

        state_json = json.dumps(s1.get_state())

        s2 = V17SolLiquiditySweepReversion(instance_path=tmp_path)
        s2.init()
        s2.state = json.loads(state_json)
        s2.start(MockAccountHandle())

        assert s2.state["phase"] == "in_position"
        assert s2.state["open_ticket"] == 5432
        assert s2.state["open_direction"] == "LONG"
        assert s2.state["open_entry_price"] == 100.5
        assert s2.state["open_bars_in_trade_m5"] == 7

    def test_buffer_cap_enforced(self, tmp_path: Path) -> None:
        """m5_bars should cap at 200 even after feeding more."""
        from v17_strategy import M5_BUFFER_BARS
        s = V17SolLiquiditySweepReversion(instance_path=tmp_path)
        s.init()
        s.start(MockAccountHandle())

        # Feed 250 M5 bars
        for bar in make_flat_series(n=250, timeframe="M5"):
            s.on_candle(bar)

        assert len(s.state["m5_bars"]) == M5_BUFFER_BARS  # capped
        assert s.state["candles_seen"]["M5"] == 250  # counter still increments
