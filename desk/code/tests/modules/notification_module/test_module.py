"""Tests for NotificationModule + RateLimiter + channels."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from modules.notification_module.channel import (
    MockTelegramChannel,
    NotificationMessage,
    UIToastChannel,
)
from modules.notification_module.module import NotificationModule
from modules.notification_module.rate_limiter import WarnRateLimiter

# ---------- WarnRateLimiter ----------


class TestRateLimiter:
    def test_first_emission_passes(self) -> None:
        rl = WarnRateLimiter()
        d = rl.evaluate("trade_reject")
        assert d.emit is True
        assert d.aggregated_count == 0

    def test_second_emission_within_window_blocked(self) -> None:
        rl = WarnRateLimiter()
        rl.evaluate("trade_reject")
        d = rl.evaluate("trade_reject")
        assert d.emit is False
        assert d.aggregated_count == 1

    def test_aggregation_counts(self) -> None:
        rl = WarnRateLimiter()
        rl.evaluate("trade_reject")
        for _ in range(4):
            rl.evaluate("trade_reject")
        # 4 suppressed
        # nothing emitted yet — aggregator at 4
        assert rl._state["trade_reject"].aggregated_count == 4

    def test_emission_after_window_includes_aggregated_count(self) -> None:
        rl = WarnRateLimiter(window=timedelta(minutes=5))
        t0 = datetime(2026, 5, 8, 12, 0, tzinfo=UTC)
        # First emit
        rl.evaluate("X", now=t0)
        # 3 suppressed within window
        for _ in range(3):
            rl.evaluate("X", now=t0 + timedelta(minutes=1))
        # 6 minutes later — window expired, emit + carries the aggregate
        d = rl.evaluate("X", now=t0 + timedelta(minutes=6))
        assert d.emit is True
        assert d.aggregated_count == 3

    def test_different_error_types_independent(self) -> None:
        rl = WarnRateLimiter()
        d1 = rl.evaluate("type_a")
        d2 = rl.evaluate("type_b")
        assert d1.emit is True
        assert d2.emit is True


# ---------- Channels ----------


class TestMockTelegramChannel:
    @pytest.mark.asyncio
    async def test_captures_send(self) -> None:
        ch = MockTelegramChannel()
        msg = NotificationMessage(severity="info", title="t", body="b", source="x")
        await ch.send(msg)
        assert len(ch.sent) == 1
        assert ch.sent[0].title == "t"

    @pytest.mark.asyncio
    async def test_fail_next_then_succeed(self) -> None:
        from errors.taxonomy import ObservabilityError

        ch = MockTelegramChannel()
        ch.fail_next = 2
        msg = NotificationMessage(severity="warn", title="t", body="b", source="x")
        with pytest.raises(ObservabilityError):
            await ch.send(msg)
        with pytest.raises(ObservabilityError):
            await ch.send(msg)
        # Third succeeds
        await ch.send(msg)
        assert len(ch.sent) == 1


class TestUIToastChannel:
    @pytest.mark.asyncio
    async def test_queue_collects(self) -> None:
        ch = UIToastChannel()
        for i in range(3):
            await ch.send(NotificationMessage(severity="info", title=str(i), body="", source="x"))
        assert len(ch.queue) == 3

    @pytest.mark.asyncio
    async def test_max_size_drops_oldest(self) -> None:
        ch = UIToastChannel(max_size=3)
        for i in range(5):
            await ch.send(NotificationMessage(severity="info", title=str(i), body="", source="x"))
        assert len(ch.queue) == 3
        # Newest 3
        assert [m.title for m in ch.queue] == ["2", "3", "4"]


# ---------- NotificationModule routing ----------


class TestRouting:
    def _build(self):
        m = NotificationModule()
        tg = MockTelegramChannel()
        ui = UIToastChannel()
        m.register_channel(tg)
        m.register_channel(ui)
        return m, tg, ui

    @pytest.mark.asyncio
    async def test_info_only_to_ui(self) -> None:
        m, tg, ui = self._build()
        await m.deliver(NotificationMessage(severity="info", title="t", body="b", source="x"))
        assert len(ui.queue) == 1
        assert len(tg.sent) == 0

    @pytest.mark.asyncio
    async def test_critical_to_both(self) -> None:
        m, tg, ui = self._build()
        await m.deliver(NotificationMessage(severity="critical", title="t", body="b", source="x"))
        assert len(ui.queue) == 1
        assert len(tg.sent) == 1

    @pytest.mark.asyncio
    async def test_channels_override_routes_info_to_telegram(self) -> None:
        """An explicit channels override sends INFO to Telegram (trade alerts) without
        changing the severity default (other info stays ui-only)."""
        m, tg, ui = self._build()
        await m.deliver(
            NotificationMessage(
                severity="info",
                title="Trade opened",
                body="b",
                source="alert-monitor",
                channels=("ui_toast", "telegram"),
            )
        )
        assert len(tg.sent) == 1  # override reached telegram despite info severity
        assert len(ui.queue) == 1
        # A plain info (no override) still does NOT hit telegram.
        await m.deliver(NotificationMessage(severity="info", title="x", body="b", source="y"))
        assert len(tg.sent) == 1  # unchanged

    @pytest.mark.asyncio
    async def test_warn_rate_limited(self) -> None:
        m, tg, ui = self._build()
        # First WARN of error_type "x" passes
        await m.deliver(
            NotificationMessage(severity="warn", title="t", body="b", source="src"),
            error_type="trade_reject",
        )
        # Second within window suppressed on Telegram (UI also suppressed
        # via rate-limit return False)
        result = await m.deliver(
            NotificationMessage(severity="warn", title="t", body="b", source="src"),
            error_type="trade_reject",
        )
        assert result is False
        assert len(tg.sent) == 1  # only first

    @pytest.mark.asyncio
    async def test_critical_never_rate_limited(self) -> None:
        m, tg, ui = self._build()
        for _ in range(5):
            await m.deliver(
                NotificationMessage(severity="critical", title="t", body="b", source="x")
            )
        assert len(tg.sent) == 5  # all 5 emitted

    @pytest.mark.asyncio
    async def test_channel_failure_does_not_break_routing(self) -> None:
        m, tg, ui = self._build()
        tg.fail_next = 1
        # Send INFO (UI only) — telegram won't be hit but no failure expected
        result = await m.deliver(
            NotificationMessage(severity="critical", title="t", body="b", source="x")
        )
        # Result True because at least one channel was attempted
        assert result is True
        # UI got it; telegram failed silently
        assert len(ui.queue) == 1


class TestDeliveryHonesty:
    """A failed delivery must not report success; HTML must be escaped (audit H11)."""

    @pytest.mark.asyncio
    async def test_all_channels_failing_returns_false(self) -> None:
        m = NotificationModule()
        ch = MockTelegramChannel()
        ch.fail_next = 10  # every attempt in the retry window fails
        m.register_channel(ch)
        msg = NotificationMessage(severity="critical", title="Crisis", body="b", source="x")
        assert await m.deliver(msg) is False

    @pytest.mark.asyncio
    async def test_one_channel_succeeding_returns_true(self) -> None:
        m = NotificationModule()
        failing = MockTelegramChannel()
        failing.fail_next = 10
        ok = UIToastChannel()
        m.register_channel(failing)
        m.register_channel(ok)
        msg = NotificationMessage(severity="warn", title="t", body="b", source="x")
        assert await m.deliver(msg) is True

    def test_html_body_is_escaped(self) -> None:
        from modules.notification_module.channel import _format_html

        rendered = _format_html(
            NotificationMessage(severity="critical", title="a < b", body="x & y", source="s<t")
        )
        assert "a &lt; b" in rendered
        assert "x &amp; y" in rendered
        assert "s&lt;t" in rendered
