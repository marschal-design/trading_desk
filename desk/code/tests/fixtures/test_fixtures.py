"""Smoke tests for the test fixtures themselves.

These verify the fixtures behave as documented so that downstream
module tests can rely on them.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from errors.taxonomy import PersistentError

from .fake_calendar import FakeCalendar, FakeNewsEvent
from .frozen_clock import frozen_at, utc
from .mock_claude import MockClaudeClient, MockClaudeResponse
from .mock_mt5 import MockMT5

# ---------- MockMT5 ----------


class TestMockMT5:
    def test_initialize(self) -> None:
        mt5 = MockMT5()
        assert mt5.initialize(login=12345, password="x") is True

    def test_disconnect_blocks_initialize(self) -> None:
        mt5 = MockMT5()
        mt5.simulate_disconnect()
        assert mt5.initialize() is False

    def test_place_order_assigns_ticket(self) -> None:
        mt5 = MockMT5()
        ticket = mt5.place_order(
            symbol="AUDUSD",
            volume=0.1,
            order_type="buy",
            price=0.6500,
            sl=0.6450,
            tp=0.6600,
        )
        assert isinstance(ticket, int)
        order = mt5.get_order(ticket)
        assert order is not None
        assert order.symbol == "AUDUSD"
        assert order.volume == 0.1
        assert order.state == "open"

    def test_place_order_when_disconnected_raises(self) -> None:
        mt5 = MockMT5()
        mt5.simulate_disconnect()
        with pytest.raises(PersistentError):
            mt5.place_order(symbol="AUDUSD", volume=0.1, order_type="buy", price=0.65)

    def test_close_order_marks_closed(self) -> None:
        mt5 = MockMT5()
        ticket = mt5.place_order(symbol="X", volume=0.1, order_type="buy", price=1.0)
        assert mt5.close_order(ticket) is True
        assert mt5.get_order(ticket).state == "closed"  # type: ignore[union-attr]

    def test_get_positions_returns_only_open(self) -> None:
        mt5 = MockMT5()
        t1 = mt5.place_order(symbol="X", volume=0.1, order_type="buy", price=1.0)
        t2 = mt5.place_order(symbol="Y", volume=0.1, order_type="buy", price=2.0)
        mt5.close_order(t1)
        positions = mt5.get_positions()
        assert len(positions) == 1
        assert positions[0].ticket == t2

    def test_set_and_read_tick(self) -> None:
        mt5 = MockMT5()
        mt5.set_tick("AUDUSD", bid=0.6500, ask=0.6502)
        tick = mt5.symbol_info_tick("AUDUSD")
        assert tick is not None
        assert tick.bid == 0.6500
        assert tick.ask == 0.6502


# ---------- MockClaudeClient ----------


class TestMockClaudeClient:
    def test_query_yields_response(self) -> None:
        responses = [MockClaudeResponse(text='{"recommendation": "hold"}')]
        client = MockClaudeClient(responses)
        result = client.query_sync("test prompt")
        assert "hold" in result.text
        assert client.call_count == 1
        assert client.calls[0]["prompt"] == "test prompt"

    def test_multiple_responses_consumed_in_order(self) -> None:
        client = MockClaudeClient(
            [MockClaudeResponse(text="first"), MockClaudeResponse(text="second")]
        )
        r1 = client.query_sync("p1")
        r2 = client.query_sync("p2")
        assert r1.text == "first"
        assert r2.text == "second"
        assert client.call_count == 2

    def test_exception_in_queue_raised(self) -> None:
        client = MockClaudeClient([RuntimeError("boom")])
        with pytest.raises(RuntimeError, match="boom"):
            client.query_sync("p")

    def test_running_out_of_responses_raises(self) -> None:
        client = MockClaudeClient([MockClaudeResponse(text="only")])
        client.query_sync("p1")
        with pytest.raises(IndexError):
            client.query_sync("p2")

    def test_reset_clears_call_state(self) -> None:
        client = MockClaudeClient([MockClaudeResponse(text="x")])
        client.query_sync("p")
        client.reset()
        assert client.call_count == 0
        assert client.calls == []


# ---------- FakeCalendar ----------


class TestFakeCalendar:
    def test_next_event_for_finds_next(self) -> None:
        cal = FakeCalendar()
        cal.add_event(
            FakeNewsEvent(
                name="FOMC",
                instrument="USD",
                ts_utc=utc(2026, 5, 8, 18, 0),
            )
        )
        nxt = cal.next_event_for("USD", now=utc(2026, 5, 8, 17, 0))
        assert nxt is not None
        assert nxt.name == "FOMC"

    def test_next_event_returns_none_after_all_events(self) -> None:
        cal = FakeCalendar()
        cal.add_event(FakeNewsEvent(name="X", instrument="USD", ts_utc=utc(2026, 5, 1, 10, 0)))
        assert cal.next_event_for("USD", now=utc(2026, 5, 8, 0, 0)) is None

    def test_all_instrument_event_matches_any(self) -> None:
        cal = FakeCalendar()
        cal.add_event(
            FakeNewsEvent(name="GLOBAL_EVENT", instrument="ALL", ts_utc=utc(2026, 5, 8, 18, 0))
        )
        for inst in ("USD", "AUD", "JPY"):
            assert cal.next_event_for(inst, now=utc(2026, 5, 8, 17, 0)) is not None

    def test_is_restricted_at_inside_window(self) -> None:
        cal = FakeCalendar()
        cal.add_event(
            FakeNewsEvent(
                name="FOMC",
                instrument="USD",
                ts_utc=utc(2026, 5, 8, 18, 0),
                is_restricted=True,
            )
        )
        # 60 min before — within 70-min default window
        assert cal.is_restricted_at("USD", now=utc(2026, 5, 8, 17, 0)) is True
        # 100 min before — outside
        assert cal.is_restricted_at("USD", now=utc(2026, 5, 8, 16, 20)) is False
        # 20 min after — within 30-min after window
        assert cal.is_restricted_at("USD", now=utc(2026, 5, 8, 18, 20)) is True
        # 45 min after — outside
        assert cal.is_restricted_at("USD", now=utc(2026, 5, 8, 18, 45)) is False

    def test_non_restricted_event_does_not_block(self) -> None:
        cal = FakeCalendar()
        cal.add_event(
            FakeNewsEvent(
                name="LOW",
                instrument="USD",
                ts_utc=utc(2026, 5, 8, 18, 0),
                is_restricted=False,
            )
        )
        assert cal.is_restricted_at("USD", now=utc(2026, 5, 8, 17, 0)) is False


# ---------- FrozenClock ----------


class TestFrozenClock:
    def test_freeze_at_specific_instant(self) -> None:
        target = utc(2026, 5, 8, 12, 0)
        with frozen_at(target):
            now = datetime.now(tz=UTC)
            assert now == target

    def test_freeze_isolates_blocks(self) -> None:
        with frozen_at(utc(2026, 1, 1, 0, 0)):
            inside_a = datetime.now(tz=UTC)

        with frozen_at(utc(2026, 12, 31, 23, 59)):
            inside_b = datetime.now(tz=UTC)

        assert inside_a.year == 2026 and inside_a.month == 1
        assert inside_b.year == 2026 and inside_b.month == 12

    def test_utc_helper(self) -> None:
        d = utc(2026, 5, 8, 14, 30)
        assert d.tzinfo is not None
        assert d.year == 2026 and d.month == 5 and d.day == 8
        assert d.hour == 14 and d.minute == 30
