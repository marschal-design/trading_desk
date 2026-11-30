"""BusAccountHandle pending-order management tests (Phase 7h.2).

Covers cancel_order + modify_order + _pending_orders cache lifecycle
(populated on place_order non-MARKET, mutated on OrderModifyAckEvent via
_apply_order_modify, dropped on FillEvent/RejectedSignal via
_apply_pending_resolved).
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from modules.strategy_harness import (
    BusAccountHandle,
    Direction,
    FillEvent,
    OrderModifyAckEvent,
    OrderRequest,
    OrderType,
    PendingFill,
    RejectedSignal,
)


@pytest.fixture
def handle_factory():
    """Returns (build_handle, captured_publishes, captured_rejections)."""

    publishes: list[tuple[str, dict]] = []
    rejections: list[RejectedSignal] = []

    def _publish(topic: str, payload: dict) -> None:
        publishes.append((topic, payload))

    def _on_rejected(event: RejectedSignal) -> None:
        rejections.append(event)

    def _build():
        return BusAccountHandle(
            account_id="paper_demo1",
            instance_id="dummy.9999.paper_demo1.run1",
            strategy_id="dummy",
            publish_signal=_publish,
            on_rejected_sync=_on_rejected,
            account_type="paper",
            initial_balance=10000.0,
        )

    return _build, publishes, rejections


def _buy_limit(*, limit_price: float = 0.64500) -> OrderRequest:
    return OrderRequest(
        instrument="AUDUSD",
        direction=Direction.LONG,
        lots=0.01,
        stop_price=0.64300,
        target_price=0.65100,
        order_type=OrderType.BUY_LIMIT,
        limit_price=limit_price,
        expires_after_bars=12,
    )


def _sell_stop(*, trigger: float = 0.64200) -> OrderRequest:
    return OrderRequest(
        instrument="AUDUSD",
        direction=Direction.SHORT,
        lots=0.02,
        stop_price=0.64500,
        target_price=0.63800,
        order_type=OrderType.SELL_STOP,
        stop_trigger_price=trigger,
        expires_after_bars=20,
    )


# ---------- _pending_orders cache lifecycle ----------


class TestPendingCacheLifecycle:
    def test_market_order_not_cached(self, handle_factory) -> None:
        build, _, _ = handle_factory
        h = build()
        h.place_order(
            OrderRequest(
                instrument="AUDUSD",
                direction=Direction.LONG,
                lots=0.01,
                stop_price=0.64900,
                target_price=0.65200,
            )
        )
        assert h._pending_orders == {}

    def test_limit_order_cached_after_publish(self, handle_factory) -> None:
        build, _, _ = handle_factory
        h = build()
        pf = h.place_order(_buy_limit(limit_price=0.64500))
        assert pf.ticket_id in h._pending_orders
        cached = h._pending_orders[pf.ticket_id]
        assert cached.order_type == OrderType.BUY_LIMIT.value
        assert cached.limit_price == 0.64500
        assert cached.stop_trigger_price is None
        assert cached.expires_after_bars == 12

    def test_stop_order_cached_after_publish(self, handle_factory) -> None:
        build, _, _ = handle_factory
        h = build()
        pf = h.place_order(_sell_stop(trigger=0.64200))
        cached = h._pending_orders[pf.ticket_id]
        assert cached.order_type == OrderType.SELL_STOP.value
        assert cached.stop_trigger_price == 0.64200
        assert cached.limit_price is None

    def test_payload_carries_order_type_fields_for_non_market(self, handle_factory) -> None:
        build, publishes, _ = handle_factory
        h = build()
        h.place_order(_buy_limit(limit_price=0.64500))
        topic, payload = publishes[-1]
        assert topic.startswith("strategy.signal.")
        assert payload["order_type"] == "buy_limit"
        assert payload["limit_price"] == 0.64500
        assert payload["expires_after_bars"] == 12
        assert "stop_trigger_price" not in payload

    def test_publish_failure_does_not_cache(self, handle_factory) -> None:
        """If publish raises, the pending order should NOT remain cached —
        the rejection synthesized by the handle is the strategy's signal
        that this ticket never got out the door."""
        build, _, rejections = handle_factory
        h = build()

        def failing_publish(_topic: str, _payload: dict) -> None:
            raise RuntimeError("bus broken")

        # Swap publisher inline
        h._publish_signal = failing_publish
        pf = h.place_order(_buy_limit())
        assert pf.ticket_id not in h._pending_orders
        assert len(rejections) == 1
        assert rejections[0].reason == "publish_failed"

    def test_fill_drops_pending_cache(self, handle_factory) -> None:
        build, _, _ = handle_factory
        h = build()
        pf = h.place_order(_buy_limit())
        assert pf.ticket_id in h._pending_orders

        # Simulate FillEvent → use the orchestrator-facing _apply_pending_resolved
        h._apply_pending_resolved(pf.ticket_id)
        assert pf.ticket_id not in h._pending_orders

    def test_apply_pending_resolved_is_idempotent(self, handle_factory) -> None:
        build, _, _ = handle_factory
        h = build()
        # Never placed; just call _apply_pending_resolved on a random ticket
        h._apply_pending_resolved(99999)  # no-op, no exception


# ---------- cancel_order ----------


class TestCancelOrder:
    def test_publishes_correct_topic(self, handle_factory) -> None:
        build, publishes, _ = handle_factory
        h = build()
        pf = h.place_order(_buy_limit())
        publishes.clear()

        h.cancel_order(pf.ticket_id, reason="risk_review_aborted")
        assert len(publishes) == 1
        topic, payload = publishes[0]
        assert topic == "strategy.cancel_order_request.dummy.9999.paper_demo1.run1"
        assert payload["ticket"] == pf.ticket_id
        assert payload["reason"] == "risk_review_aborted"

    def test_returns_pending_fill(self, handle_factory) -> None:
        build, _, _ = handle_factory
        h = build()
        pf = h.place_order(_buy_limit())
        result = h.cancel_order(pf.ticket_id)
        assert isinstance(result, PendingFill)
        assert result.ticket_id == pf.ticket_id
        assert result.instrument == "AUDUSD"

    def test_unknown_ticket_synthesizes_rejection(self, handle_factory) -> None:
        build, publishes, rejections = handle_factory
        h = build()
        h.cancel_order(99999, reason="oops")
        # No publish — synthesized rejection only
        assert publishes == []
        assert len(rejections) == 1
        assert rejections[0].ticket_id == 99999
        assert rejections[0].reason == "unknown_ticket"

    def test_pending_remains_cached_until_paper_trader_acks(self, handle_factory) -> None:
        """cancel_order publishes the request; the actual drop happens on
        the RejectedSignal that paper-trader emits. So directly after
        cancel_order the cache MUST still contain the pending order."""
        build, _, _ = handle_factory
        h = build()
        pf = h.place_order(_buy_limit())
        h.cancel_order(pf.ticket_id)
        assert pf.ticket_id in h._pending_orders


# ---------- modify_order ----------


class TestModifyOrderHappyPath:
    def test_modify_limit_price_publishes_correctly(self, handle_factory) -> None:
        build, publishes, _ = handle_factory
        h = build()
        pf = h.place_order(_buy_limit(limit_price=0.64500))
        publishes.clear()

        h.modify_order(pf.ticket_id, limit_price=0.64400, reason="rebracket")
        assert len(publishes) == 1
        topic, payload = publishes[0]
        assert topic == "strategy.modify_order_request.dummy.9999.paper_demo1.run1"
        assert payload["ticket"] == pf.ticket_id
        assert payload["limit_price"] == 0.64400
        assert payload["reason"] == "rebracket"
        assert "stop_trigger_price" not in payload

    def test_modify_stop_trigger_publishes_correctly(self, handle_factory) -> None:
        build, publishes, _ = handle_factory
        h = build()
        pf = h.place_order(_sell_stop(trigger=0.64200))
        publishes.clear()

        h.modify_order(pf.ticket_id, stop_trigger_price=0.64100)
        assert len(publishes) == 1
        _topic, payload = publishes[0]
        assert payload["stop_trigger_price"] == 0.64100
        assert "limit_price" not in payload

    def test_modify_multiple_fields(self, handle_factory) -> None:
        build, publishes, _ = handle_factory
        h = build()
        pf = h.place_order(_buy_limit())
        publishes.clear()

        h.modify_order(
            pf.ticket_id,
            limit_price=0.64400,
            stop_price=0.64200,
            target_price=0.65200,
            expires_after_bars=8,
        )
        _topic, payload = publishes[0]
        assert payload["limit_price"] == 0.64400
        assert payload["stop_price"] == 0.64200
        assert payload["target_price"] == 0.65200
        assert payload["expires_after_bars"] == 8


class TestModifyOrderRejection:
    def test_unknown_ticket(self, handle_factory) -> None:
        build, publishes, rejections = handle_factory
        h = build()
        h.modify_order(77777, limit_price=0.64500)
        assert publishes == []
        assert len(rejections) == 1
        assert rejections[0].reason == "unknown_ticket"

    def test_all_none_fields(self, handle_factory) -> None:
        build, publishes, rejections = handle_factory
        h = build()
        pf = h.place_order(_buy_limit())
        publishes.clear()

        h.modify_order(pf.ticket_id)  # all fields default None
        assert publishes == []
        assert len(rejections) == 1
        assert rejections[0].reason == "modify_no_change"

    def test_limit_with_stop_trigger_modify_rejected(self, handle_factory) -> None:
        """LIMIT order cannot have stop_trigger_price modified — invalid."""
        build, publishes, rejections = handle_factory
        h = build()
        pf = h.place_order(_buy_limit())
        publishes.clear()

        h.modify_order(pf.ticket_id, stop_trigger_price=0.64200)
        assert publishes == []
        assert len(rejections) == 1
        assert rejections[0].reason == "invalid_modify"
        assert "buy_limit" in rejections[0].detail

    def test_stop_with_limit_price_modify_rejected(self, handle_factory) -> None:
        build, publishes, rejections = handle_factory
        h = build()
        pf = h.place_order(_sell_stop())
        publishes.clear()

        h.modify_order(pf.ticket_id, limit_price=0.64500)
        assert publishes == []
        assert len(rejections) == 1
        assert rejections[0].reason == "invalid_modify"
        assert "sell_stop" in rejections[0].detail


# ---------- _apply_order_modify cache mutation ----------


class TestApplyOrderModify:
    def test_updates_limit_price(self, handle_factory) -> None:
        build, _, _ = handle_factory
        h = build()
        pf = h.place_order(_buy_limit(limit_price=0.64500))

        ack = OrderModifyAckEvent(
            ticket_id=pf.ticket_id,
            instrument="AUDUSD",
            new_limit_price=0.64400,
            new_stop_trigger_price=None,
            new_stop_price=None,
            new_target_price=None,
            new_expires_after_bars=None,
            modified_at=datetime.now(tz=UTC),
            reason="rebracket",
        )
        h._apply_order_modify(ack)
        assert h._pending_orders[pf.ticket_id].limit_price == 0.64400

    def test_partial_update_leaves_other_fields_unchanged(self, handle_factory) -> None:
        build, _, _ = handle_factory
        h = build()
        pf = h.place_order(_buy_limit(limit_price=0.64500))
        original = h._pending_orders[pf.ticket_id]
        original_stop = original.stop_price
        original_target = original.target_price

        ack = OrderModifyAckEvent(
            ticket_id=pf.ticket_id,
            instrument="AUDUSD",
            new_limit_price=0.64300,
            new_stop_trigger_price=None,
            new_stop_price=None,
            new_target_price=None,
            new_expires_after_bars=None,
            modified_at=datetime.now(tz=UTC),
            reason="",
        )
        h._apply_order_modify(ack)
        cached = h._pending_orders[pf.ticket_id]
        assert cached.limit_price == 0.64300
        assert cached.stop_price == original_stop
        assert cached.target_price == original_target

    def test_unknown_ticket_no_op(self, handle_factory) -> None:
        build, _, _ = handle_factory
        h = build()
        ack = OrderModifyAckEvent(
            ticket_id=999999,
            instrument="AUDUSD",
            new_limit_price=0.5,
            new_stop_trigger_price=None,
            new_stop_price=None,
            new_target_price=None,
            new_expires_after_bars=None,
            modified_at=datetime.now(tz=UTC),
            reason="",
        )
        h._apply_order_modify(ack)  # no exception, no state change
        assert h._pending_orders == {}


# ---------- FillEvent drops pending entry (via _apply_pending_resolved) ----------


class TestFillDropsPending:
    def test_fill_event_drops_pending_then_adds_open(self, handle_factory) -> None:
        """Simulates orchestrator's _handle_trade_opened: first call
        _apply_pending_resolved (drops pending), then _apply_fill (adds open).
        """
        build, _, _ = handle_factory
        h = build()
        pf = h.place_order(_buy_limit(limit_price=0.64500))
        assert pf.ticket_id in h._pending_orders

        fill = FillEvent(
            ticket_id=pf.ticket_id,
            trade_id=f"t_{pf.ticket_id}",
            instrument="AUDUSD",
            direction=Direction.LONG,
            lots=0.01,
            fill_price=0.64500,
            fill_time=datetime.now(tz=UTC),
            stop_price=0.64300,
            target_price=0.65100,
            risk_at_entry_usd=20.0,
            target_at_entry_usd=60.0,
            rr_at_entry=3.0,
            commission_usd=0.07,
            slippage_pips=0.0,
        )
        # Orchestrator's order: drop pending first, then add open
        h._apply_pending_resolved(fill.ticket_id)
        h._apply_fill(fill)

        assert pf.ticket_id not in h._pending_orders
        assert pf.ticket_id in h._open_positions
