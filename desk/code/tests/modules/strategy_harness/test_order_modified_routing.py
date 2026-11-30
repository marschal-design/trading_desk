"""OrchestratorWinglet order_modified routing tests (Phase 7h.4).

Validates that strategy.order_modified.<id> bus events are:
  1. Parsed correctly into OrderModifyAckEvent
  2. Routed to the BusAccountHandle._apply_order_modify (cache mutation)
  3. Dispatched to strategy.on_position_update

Uses _handle_order_modified directly (no async bus) so the test stays
focused on the routing logic. The bus-loop end-to-end is covered by the
existing winglet integration tests.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from modules.strategy_harness import (
    Direction,
    OrderModifyAckEvent,
    OrderRequest,
    OrderType,
)
from modules.strategy_harness.winglet import (
    OrchestratorWinglet,
    _order_modify_ack_event_from_payload,
)

# ---------- Payload parser ----------


class TestOrderModifyAckPayloadParser:
    def test_parses_full_payload(self) -> None:
        payload = {
            "instance_id": "x.1.acc.r",
            "ticket_id": 1000,
            "instrument": "AUDUSD",
            "new_limit_price": 0.64400,
            "new_stop_trigger_price": None,
            "new_stop_price": 0.64200,
            "new_target_price": 0.65100,
            "new_expires_after_bars": 8,
            "modified_at": datetime(2026, 5, 13, 10, tzinfo=UTC).isoformat(),
            "reason": "rebracket",
        }
        ev = _order_modify_ack_event_from_payload(payload)
        assert ev is not None
        assert ev.ticket_id == 1000
        assert ev.new_limit_price == 0.64400
        assert ev.new_stop_trigger_price is None
        assert ev.new_stop_price == 0.64200
        assert ev.new_target_price == 0.65100
        assert ev.new_expires_after_bars == 8
        assert ev.reason == "rebracket"

    def test_returns_none_on_malformed(self) -> None:
        # Missing required field
        payload = {"ticket_id": 1000}
        assert _order_modify_ack_event_from_payload(payload) is None


# ---------- _handle_order_modified ----------


def _build_orchestrator(tmp_path: Path):
    """Build an OrchestratorWinglet with publishes captured + a BusAccountHandle
    registered for one instance — enough to exercise the routing path."""
    wg = OrchestratorWinglet(bus_url="ws://127.0.0.1:0")

    # Stub the publish queue to a list capture
    publishes: list[tuple[str, dict]] = []
    wg._enqueue_publish = lambda topic, payload: publishes.append((topic, payload))

    # Build a handle + register a no-op strategy via the orchestrator
    # so _dispatch_position_event_sync has somewhere to route.
    instance_id = "v17.9999.paper_demo1.run1"

    captured_position_events: list = []

    class _NoopStrat:
        name = "v17"
        magic_base = 9999
        template_version = "0.0.1"

        def init(self):
            return True

        def start(self, _h):
            return True

        def stop(self):
            return True

        def kill(self):
            return True

        def heartbeat(self):
            return {"status": "running", "last_action": "", "open_positions_count": 0}

        def get_state(self):
            return {}

        def update_config(self, _diff):
            return True

        def on_position_update(self, event):
            captured_position_events.append(event)

    strat = _NoopStrat()
    handle = wg.build_account_handle(
        instance_id=instance_id,
        account_id="paper_demo1",
        strategy_id="v17",
    )
    # Manually register with the orchestrator
    wg.register_instance(
        instance_id=instance_id,
        strategy=strat,
        account_handle=handle,
        state_path=tmp_path / "state.json",
        instruments=["AUDUSD"],
        timeframes=None,
    )
    # Pre-seed a pending order in the handle so _apply_order_modify finds it
    handle.place_order(
        OrderRequest(
            instrument="AUDUSD",
            direction=Direction.LONG,
            lots=0.01,
            stop_price=0.64300,
            target_price=0.65100,
            order_type=OrderType.BUY_LIMIT,
            limit_price=0.64500,
            expires_after_bars=12,
        )
    )
    return wg, handle, captured_position_events, instance_id


class TestHandleOrderModified:
    def test_routes_to_handle_cache_and_strategy(self, tmp_path: Path) -> None:
        wg, handle, events, instance_id = _build_orchestrator(tmp_path)
        # Pull the just-placed ticket
        ticket = next(iter(handle._pending_orders.keys()))

        payload = {
            "instance_id": instance_id,
            "ticket_id": ticket,
            "instrument": "AUDUSD",
            "new_limit_price": 0.64400,
            "new_stop_trigger_price": None,
            "new_stop_price": None,
            "new_target_price": None,
            "new_expires_after_bars": None,
            "modified_at": datetime(2026, 5, 13, 11, tzinfo=UTC).isoformat(),
            "reason": "rebracket",
        }
        wg._handle_order_modified(payload)

        # Cache mutated
        assert handle._pending_orders[ticket].limit_price == 0.64400
        # Strategy received the event
        assert len(events) >= 1
        ack_events = [e for e in events if isinstance(e, OrderModifyAckEvent)]
        assert len(ack_events) == 1
        assert ack_events[0].new_limit_price == 0.64400

    def test_missing_instance_id_is_dropped(self, tmp_path: Path) -> None:
        wg, *_ = _build_orchestrator(tmp_path)
        # No exception expected
        wg._handle_order_modified({"ticket_id": 1, "instrument": "AUDUSD"})

    def test_malformed_payload_is_dropped(self, tmp_path: Path) -> None:
        wg, _h, events, _instance_id = _build_orchestrator(tmp_path)
        before = len(events)
        wg._handle_order_modified({"instance_id": "x"})  # missing required fields
        assert len(events) == before
