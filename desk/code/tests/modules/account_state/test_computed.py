"""Pure-function tests for derived metric helpers."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from modules.account_state.computed import (
    ReferenceState,
    apply_snapshot_to_reference,
    compute_dd_pct,
    compute_pct_to_sl,
    compute_pct_to_tp,
    compute_position_r,
)


class TestComputeDDPct:
    def test_no_drawdown(self) -> None:
        assert compute_dd_pct(10000.0, 10000.0) == 0.0
        assert compute_dd_pct(10000.0, 10500.0) == 0.0

    def test_drawdown_basic(self) -> None:
        # peak=10000, current=9500 → 5% DD
        assert compute_dd_pct(10000.0, 9500.0) == 5.0

    def test_drawdown_5_percent_ftmo_threshold(self) -> None:
        # FTMO daily DD: 5% of 100k = 5000 → equity 95000
        dd = compute_dd_pct(100000.0, 95000.0)
        assert dd == 5.0

    def test_zero_peak_safe(self) -> None:
        # Fresh account, peak not yet established
        assert compute_dd_pct(0.0, 0.0) == 0.0


class TestComputePositionR:
    def test_breakeven(self) -> None:
        r = compute_position_r(
            direction="long",
            entry_price=1.0,
            current_price=1.0,
            risk_at_entry_usd=10.0,
            unrealized_pnl_usd=0.0,
        )
        assert r == 0.0

    def test_one_r_profit(self) -> None:
        r = compute_position_r(
            direction="long",
            entry_price=1.0,
            current_price=1.01,
            risk_at_entry_usd=10.0,
            unrealized_pnl_usd=10.0,
        )
        assert r == 1.0

    def test_negative_r_loss(self) -> None:
        r = compute_position_r(
            direction="long",
            entry_price=1.0,
            current_price=0.995,
            risk_at_entry_usd=10.0,
            unrealized_pnl_usd=-5.0,
        )
        assert r == -0.5

    def test_zero_risk_safe(self) -> None:
        # Degenerate; should not divide by zero
        r = compute_position_r(
            direction="long",
            entry_price=1.0,
            current_price=1.0,
            risk_at_entry_usd=0.0,
            unrealized_pnl_usd=5.0,
        )
        assert r == 0.0


class TestComputePctToTP:
    def test_long_at_entry(self) -> None:
        # entry 1.00, target 1.02, current 1.00 → 0%
        assert (
            compute_pct_to_tp(
                direction="long", entry_price=1.0, current_price=1.0, target_price=1.02
            )
            == 0.0
        )

    def test_long_halfway(self) -> None:
        assert (
            compute_pct_to_tp(
                direction="long", entry_price=1.0, current_price=1.01, target_price=1.02
            )
            == 0.5
        )

    def test_long_at_target(self) -> None:
        assert (
            compute_pct_to_tp(
                direction="long", entry_price=1.0, current_price=1.02, target_price=1.02
            )
            == 1.0
        )

    def test_short_halfway(self) -> None:
        # short entry 1.02, target 1.00, current 1.01 → 0.5
        assert (
            compute_pct_to_tp(
                direction="short", entry_price=1.02, current_price=1.01, target_price=1.00
            )
            == 0.5
        )


class TestComputePctToSL:
    def test_long_at_entry(self) -> None:
        assert (
            compute_pct_to_sl(direction="long", entry_price=1.0, current_price=1.0, stop_price=0.99)
            == 0.0
        )

    def test_long_at_sl(self) -> None:
        assert (
            compute_pct_to_sl(
                direction="long", entry_price=1.0, current_price=0.99, stop_price=0.99
            )
            == 1.0
        )

    def test_long_profit_negative(self) -> None:
        # On profit side, pct_to_sl should be negative
        pct = compute_pct_to_sl(
            direction="long", entry_price=1.0, current_price=1.01, stop_price=0.99
        )
        assert pct < 0


class TestApplySnapshotToReference:
    def _base_ref(self, when: datetime) -> ReferenceState:
        return ReferenceState(
            account_id="demo1",
            current_utc_date=when.astimezone(UTC).date(),
            day_start_balance=10000.0,
            day_start_equity=10000.0,
            peak_equity_today=10000.0,
            peak_equity_all_time=10000.0,
        )

    def test_no_rollover_same_day_higher_equity(self) -> None:
        when = datetime(2026, 5, 11, 12, tzinfo=UTC)
        ref = self._base_ref(when)
        new_ref, rolled = apply_snapshot_to_reference(
            ref, balance=10000.0, equity=10500.0, ts_utc=when + timedelta(hours=1)
        )
        assert rolled is False
        assert new_ref.peak_equity_today == 10500.0
        assert new_ref.peak_equity_all_time == 10500.0
        assert new_ref.day_start_balance == 10000.0  # unchanged

    def test_no_rollover_lower_equity_keeps_peak(self) -> None:
        when = datetime(2026, 5, 11, 12, tzinfo=UTC)
        ref = self._base_ref(when)
        # First push peak up
        ref, _ = apply_snapshot_to_reference(
            ref, balance=10000.0, equity=10800.0, ts_utc=when + timedelta(hours=1)
        )
        # Then equity drops
        new_ref, rolled = apply_snapshot_to_reference(
            ref, balance=10000.0, equity=10200.0, ts_utc=when + timedelta(hours=2)
        )
        assert rolled is False
        assert new_ref.peak_equity_today == 10800.0  # peak preserved
        assert new_ref.peak_equity_all_time == 10800.0

    def test_rollover_resets_day_state_keeps_alltime_peak(self) -> None:
        when = datetime(2026, 5, 11, 23, 59, tzinfo=UTC)
        ref = self._base_ref(when)
        ref, _ = apply_snapshot_to_reference(ref, balance=10000.0, equity=10800.0, ts_utc=when)
        # Next day
        next_day = when + timedelta(hours=1)  # 2026-05-12 00:59
        new_ref, rolled = apply_snapshot_to_reference(
            ref, balance=10800.0, equity=10800.0, ts_utc=next_day
        )
        assert rolled is True
        assert new_ref.current_utc_date == next_day.date()
        assert new_ref.day_start_balance == 10800.0  # reset to today's open
        assert new_ref.day_start_equity == 10800.0
        assert new_ref.peak_equity_today == 10800.0  # fresh day peak
        assert new_ref.peak_equity_all_time == 10800.0  # carries

    def test_rollover_with_lower_equity_alltime_peak_preserved(self) -> None:
        when = datetime(2026, 5, 11, 12, tzinfo=UTC)
        ref = self._base_ref(when)
        # Push all-time peak to 11000
        ref, _ = apply_snapshot_to_reference(ref, balance=10000.0, equity=11000.0, ts_utc=when)
        # Next day, equity is 9000 (loss)
        next_day = datetime(2026, 5, 12, 1, tzinfo=UTC)
        new_ref, rolled = apply_snapshot_to_reference(
            ref, balance=9000.0, equity=9000.0, ts_utc=next_day
        )
        assert rolled is True
        assert new_ref.peak_equity_today == 9000.0  # today's peak = today's start
        assert new_ref.peak_equity_all_time == 11000.0  # preserved
