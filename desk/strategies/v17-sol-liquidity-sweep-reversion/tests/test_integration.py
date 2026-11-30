"""Integration tests — V17 attach to AccountHandle + full Fill/Close cycle.

Stijn's flag from 7k.3 kickoff: "test voor attach to account / bus data
output klinkt ook belangrijk". These tests verify the strategy's outgoing
behavior through its AccountHandle interface — equivalent to verifying
"what would be published on the bus in production".

Full bus + paper-trader subprocess e2e is at desk/code/tests/integration/.
Template tests stay in-process with mock handle for speed + isolation.
"""

from __future__ import annotations

from datetime import UTC, datetime  # noqa: F401  (UTC kept for clarity in tests)
from pathlib import Path

from _helpers import (
    MockAccountHandle,
    make_bar,
    make_close_event,
    make_fill_event,
    make_reject_event,
)
from v17_strategy import V17SolLiquiditySweepReversion


class TestAttachToAccountHandle:
    def test_strategy_binds_handle_on_start(self, tmp_path: Path) -> None:
        s = V17SolLiquiditySweepReversion(instance_path=tmp_path)
        s.init()
        handle = MockAccountHandle()
        assert s.start(handle) is True
        assert s.account is handle

    def test_no_account_calls_in_clean_idle(self, tmp_path: Path) -> None:
        """With no setup conditions met, no orders should be placed."""
        s = V17SolLiquiditySweepReversion(instance_path=tmp_path)
        s.init()
        handle = MockAccountHandle()
        s.start(handle)

        # Feed only a few flat bars — definitely below all signal thresholds
        for i in range(5):
            bar = make_bar(
                open_time=datetime(2026, 1, 1, i, tzinfo=UTC),
                timeframe="M5", open_p=100.0, high=100.1, low=99.9, close=100.0,
            )
            s.on_candle(bar)

        assert handle.orders == []
        assert handle.closes == []
        assert handle.modifies == []


class TestFillEventLifecycle:
    """Verify the strategy's response to bus-delivered Fill/Close events."""

    def _setup_with_pending(self, tmp_path: Path):
        """Build strategy with a pending order staged (simulates submit phase)."""
        s = V17SolLiquiditySweepReversion(instance_path=tmp_path)
        s.init()
        handle = MockAccountHandle()
        s.start(handle)

        # Simulate _submit_entry having just placed an order
        s.state["pending"] = True
        s.state["pending_ticket"] = 1234
        s.state["staged_entry"] = {
            "stop_price": 99.0,
            "tp1_price": 102.0,
            "tp2_price": 105.0,
            "lots": 0.1,
            "direction": "LONG",
        }
        return s, handle

    def test_fill_event_promotes_pending_to_open(self, tmp_path: Path) -> None:
        s, _handle = self._setup_with_pending(tmp_path)

        s.on_position_update(make_fill_event(
            ticket_id=1234, fill_price=100.5,
            stop_price=99.0, target_price=105.0,
        ))

        assert s.state["phase"] == "in_position"
        assert s.state["open_ticket"] == 1234
        assert s.state["open_entry_price"] == 100.5
        assert s.state["open_initial_sl"] == 99.0
        assert s.state["open_tp1_price"] == 102.0
        assert s.state["open_tp2_price"] == 105.0
        assert s.state["pending"] is False
        assert s.state["pending_ticket"] is None
        assert s.state["staged_entry"] is None

    def test_close_event_resets_to_idle_with_win(self, tmp_path: Path) -> None:
        s, _handle = self._setup_with_pending(tmp_path)
        s.on_position_update(make_fill_event(
            ticket_id=1234, fill_price=100.0,
            stop_price=99.0, target_price=105.0,
        ))
        # Position closes at 103 → win (+3R)
        s.on_position_update(make_close_event(
            ticket_id=1234, exit_price=103.0, exit_reason="tp_hit",
            r_multiple=3.0,
        ))

        assert s.state["phase"] == "idle"
        assert s.state["open_ticket"] is None
        assert s.state["trades_total"] == 1
        assert s.state["wins"] == 1
        assert s.state["losses"] == 0
        # v1.1.0 literal port: cooldown anchor set on EVERY close (research
        # behavior), not just losses. Verifies last_exit_bar_5m_idx is recorded.
        assert s.state["last_exit_bar_5m_idx"] is not None

    def test_close_event_loss_starts_cooldown(self, tmp_path: Path) -> None:
        s, _handle = self._setup_with_pending(tmp_path)
        s.on_position_update(make_fill_event(
            ticket_id=1234, fill_price=100.0,
            stop_price=99.0, target_price=105.0,
        ))
        # Position stops out at 99 → loss (-1R)
        s.on_position_update(make_close_event(
            ticket_id=1234, exit_price=99.0, exit_reason="sl_hit",
            r_multiple=-1.0,
        ))

        assert s.state["phase"] == "idle"
        assert s.state["trades_total"] == 1
        assert s.state["losses"] == 1
        # v1.1.0: cooldown via last_exit_bar_5m_idx anchor (research model).
        # Subsequent _step_check_bs checks (m5_bar_idx - last_exit) >= COOLDOWN_BARS_5M.
        assert s.state["last_exit_bar_5m_idx"] is not None

    def test_reject_clears_pending(self, tmp_path: Path) -> None:
        s, _handle = self._setup_with_pending(tmp_path)

        s.on_position_update(make_reject_event(
            ticket_id=1234, reason="market_closed",
        ))

        assert s.state["pending"] is False
        assert s.state["pending_ticket"] is None
        assert s.state["staged_entry"] is None
        assert s.state["phase"] == "idle"
        assert s.state["last_action"].startswith("rejected_")


class TestPositionManagementCalls:
    """Verify partial TP + BE move + time stop issue correct account calls."""

    def _setup_open(self, tmp_path: Path):
        """Strategy with an open LONG position at 100, SL 99, TP1 102, TP2 105."""
        s = V17SolLiquiditySweepReversion(instance_path=tmp_path)
        s.init()
        handle = MockAccountHandle()
        s.start(handle)

        s.state["pending"] = True
        s.state["staged_entry"] = {
            "stop_price": 99.0, "tp1_price": 102.0, "tp2_price": 105.0,
            "lots": 0.1, "direction": "LONG",
        }
        s.on_position_update(make_fill_event(
            ticket_id=7777, fill_price=100.0,
            stop_price=99.0, target_price=105.0,
        ))
        return s, handle

    def test_partial_at_tp1_calls_close_50pct_and_modify_be(self, tmp_path: Path) -> None:
        s, handle = self._setup_open(tmp_path)

        # M5 bar above TP1 (102) should trigger partial
        bar = make_bar(
            open_time=datetime(2026, 1, 1, 0, 5, tzinfo=UTC),
            timeframe="M5", open_p=101.5, high=102.5, low=101.5, close=102.5,
        )
        s.on_candle(bar)

        # close_position called with fraction=0.5, reason="partial_tp1"
        assert len(handle.closes) == 1
        assert handle.closes[0].ticket_id == 7777
        assert handle.closes[0].fraction == 0.5
        assert handle.closes[0].reason == "partial_tp1"
        # modify_position called with BE stop = entry price
        assert len(handle.modifies) == 1
        assert handle.modifies[0].ticket_id == 7777
        assert handle.modifies[0].stop_price == 100.0
        assert handle.modifies[0].reason == "be_move"
        assert s.state["partial_taken"] is True

    def test_time_stop_closes_full_position(self, tmp_path: Path) -> None:
        s, handle = self._setup_open(tmp_path)
        # Default cooldown_bars_5m=24 = time stop threshold

        # Simulate 24 M5 bars passing without TP1 hit
        for _i in range(24):
            bar = make_bar(
                open_time=datetime(2026, 1, 1, 0, 5, tzinfo=UTC),
                timeframe="M5",
                open_p=100.5, high=100.6, low=100.4, close=100.5,
            )
            s.on_candle(bar)

        # 24th bar should trigger time stop
        assert any(c.reason == "time_stop" for c in handle.closes), (
            f"expected time_stop close, got: {[c.reason for c in handle.closes]}"
        )
