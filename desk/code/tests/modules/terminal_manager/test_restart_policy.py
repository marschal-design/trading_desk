"""Tests for RestartPolicy + RestartTracker — pure logic, no subprocess."""

from __future__ import annotations

from datetime import UTC, datetime

from modules.terminal_manager.restart_policy import (
    Action,
    RestartPolicy,
    RestartTracker,
)


class TestDefaults:
    def test_default_policy(self) -> None:
        p = RestartPolicy()
        assert p.max_retries == 3
        assert p.retry_delay_s == 5.0
        assert p.window_reset_s == 3600.0


class TestCrashSequence:
    def test_first_crash_restarts(self) -> None:
        t = RestartTracker()
        t.record_spawn(datetime(2026, 5, 9, 12, 0, tzinfo=UTC))
        d = t.record_crash(datetime(2026, 5, 9, 12, 0, 30, tzinfo=UTC))
        assert d.action == Action.RESTART_AFTER_DELAY
        assert d.retry_count == 1

    def test_three_crashes_restart(self) -> None:
        t = RestartTracker()
        t.record_spawn(datetime(2026, 5, 9, 12, 0, tzinfo=UTC))
        for i in range(3):
            d = t.record_crash(datetime(2026, 5, 9, 12, i, 30, tzinfo=UTC))
            assert d.action == Action.RESTART_AFTER_DELAY
            assert d.retry_count == i + 1

    def test_fourth_crash_stops(self) -> None:
        t = RestartTracker()
        t.record_spawn(datetime(2026, 5, 9, 12, 0, tzinfo=UTC))
        for i in range(3):
            t.record_crash(datetime(2026, 5, 9, 12, i, 30, tzinfo=UTC))
        d = t.record_crash(datetime(2026, 5, 9, 12, 4, 0, tzinfo=UTC))
        assert d.action == Action.STOP
        assert d.retry_count == 4


class TestStableUptimeReset:
    def test_long_uptime_resets_counter(self) -> None:
        """If MT5 ran stable for > window_reset_s, the next crash starts
        a fresh retry budget."""
        t = RestartTracker()
        # Spawn at noon
        t.record_spawn(datetime(2026, 5, 9, 12, 0, tzinfo=UTC))
        # Crash 30 sec later → restart
        d1 = t.record_crash(datetime(2026, 5, 9, 12, 0, 30, tzinfo=UTC))
        assert d1.retry_count == 1

        # Spawn again
        t.record_spawn(datetime(2026, 5, 9, 12, 1, tzinfo=UTC))
        # MT5 runs stable for 2 hours then crashes
        d2 = t.record_crash(datetime(2026, 5, 9, 14, 30, tzinfo=UTC))
        # Counter should reset because uptime > window_reset_s (3600s = 1h)
        assert d2.action == Action.RESTART_AFTER_DELAY
        assert d2.retry_count == 1  # NOT 2

    def test_short_uptime_does_not_reset(self) -> None:
        """If MT5 only ran briefly before crashing, counter accumulates."""
        t = RestartTracker()
        t.record_spawn(datetime(2026, 5, 9, 12, 0, tzinfo=UTC))
        t.record_crash(datetime(2026, 5, 9, 12, 0, 30, tzinfo=UTC))

        t.record_spawn(datetime(2026, 5, 9, 12, 1, tzinfo=UTC))
        # Crash 5 min later (< 1h uptime)
        d = t.record_crash(datetime(2026, 5, 9, 12, 6, tzinfo=UTC))
        assert d.retry_count == 2  # accumulated


class TestManualReset:
    def test_reset_clears_counter(self) -> None:
        t = RestartTracker()
        t.record_spawn(datetime(2026, 5, 9, 12, 0, tzinfo=UTC))
        for i in range(2):
            t.record_crash(datetime(2026, 5, 9, 12, i, 30, tzinfo=UTC))
        assert t.consecutive_crashes == 2
        t.reset()
        assert t.consecutive_crashes == 0


class TestCustomPolicy:
    def test_zero_retries_immediately_stops(self) -> None:
        t = RestartTracker(policy=RestartPolicy(max_retries=0))
        t.record_spawn(datetime(2026, 5, 9, 12, 0, tzinfo=UTC))
        d = t.record_crash(datetime(2026, 5, 9, 12, 0, 30, tzinfo=UTC))
        assert d.action == Action.STOP

    def test_short_window_reset(self) -> None:
        """window_reset_s = 60 → 2 min uptime resets counter."""
        t = RestartTracker(policy=RestartPolicy(window_reset_s=60.0))
        t.record_spawn(datetime(2026, 5, 9, 12, 0, tzinfo=UTC))
        t.record_crash(datetime(2026, 5, 9, 12, 0, 5, tzinfo=UTC))
        t.record_spawn(datetime(2026, 5, 9, 12, 0, 10, tzinfo=UTC))
        d = t.record_crash(datetime(2026, 5, 9, 12, 2, 0, tzinfo=UTC))
        assert d.retry_count == 1  # reset after 2min uptime > 60s
