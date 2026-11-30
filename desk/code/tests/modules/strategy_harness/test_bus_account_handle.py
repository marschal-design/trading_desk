"""BusAccountHandle unit tests (Phase 6d.5).

Validates the v2 thin-client handle:
  - place_order returns PendingFill, publishes signal payload
  - close_position returns PendingFill, publishes close_request
  - Sequential orders get unique ticket_ids
  - Gate denied → RejectedSignal dispatched synchronously, no publish
  - Gate allowed → publish, no rejection
  - _apply_fill / _apply_close update local position cache
  - get_open_positions reads from cache (synchronous, no bus round-trip)
  - get_account_state returns cached AccountInfo
  - Unknown ticket on close → synth RejectedSignal
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from modules.risk import InstrumentSpecProvider, RiskGovernor
from modules.strategy_harness import (
    BusAccountHandle,
    CloseEvent,
    Direction,
    FillEvent,
    GateDecision,
    OrderRequest,
    PendingFill,
    RejectedSignal,
)


def _btc_governor() -> RiskGovernor:
    return RiskGovernor(
        InstrumentSpecProvider.from_dict(
            {
                "ic_markets": {
                    "BTCUSD": {
                        "tick_size": 0.01,
                        "tick_value": 0.01,
                        "contract_size": 1.0,
                        "volume_min": 0.01,
                        "volume_max": 10.0,
                        "volume_step": 0.01,
                    }
                }
            }
        )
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

    def _build(
        *,
        gate_check=None,
        initial_balance: float = 10000.0,  # noqa: ANN001
        risk_governor=None,
        broker="",
        risk_pct=None,
        gate_secret=None,
    ):
        return BusAccountHandle(
            account_id="paper_demo1",
            instance_id="dummy.9999.paper_demo1.run1",
            strategy_id="dummy",
            publish_signal=_publish,
            on_rejected_sync=_on_rejected,
            gate_check=gate_check,
            gate_secret=gate_secret,
            account_type="paper",
            initial_balance=initial_balance,
            risk_governor=risk_governor,
            broker=broker,
            risk_pct=risk_pct,
        )

    return _build, publishes, rejections


def _order(*, lots: float = 0.01, direction: Direction = Direction.LONG) -> OrderRequest:
    return OrderRequest(
        instrument="AUDUSD",
        direction=direction,
        lots=lots,
        stop_price=0.64900,
        target_price=0.65200,
    )


def _btc_order(
    *, lots: float = 0.01, est_entry: float | None = 65_000.0, instrument: str = "BTCUSD"
) -> OrderRequest:
    return OrderRequest(
        instrument=instrument,
        direction=Direction.LONG,
        lots=lots,
        stop_price=64_500.0,
        target_price=66_000.0,
        est_entry_price=est_entry,
    )


# ---------- Phase 10 #15: central risk-based sizing (gatekeeper) ----------


class TestRiskSizing:
    def test_no_governor_passes_strategy_lots_through(self, handle_factory) -> None:
        build, publishes, _ = handle_factory
        h = build()  # no governor = legacy
        h.place_order(_order(lots=0.5))
        topic, payload = publishes[0]
        assert topic.startswith("strategy.signal.")
        assert payload["lots"] == 0.5  # unchanged

    def test_governor_sizes_from_fixed_base_ignoring_strategy_lots(self, handle_factory) -> None:
        build, publishes, _ = handle_factory
        # risk_base defaults to 100k (fixed notional, not live equity).
        h = build(risk_governor=_btc_governor(), broker="ic_markets", risk_pct=1.0)
        h.place_order(_btc_order(lots=0.01))  # strategy lots ignored
        topic, payload = publishes[0]
        assert topic.startswith("strategy.signal.")
        # 1% of the fixed 100k base on a $500 stop → exactly 2.0 lots
        assert payload["lots"] == pytest.approx(2.0)

    def test_size_uses_fixed_base_not_live_equity(self, handle_factory) -> None:
        """Even after equity drifts to 102k, 1% still sizes off the fixed 100k base."""
        from modules.strategy_harness import AccountInfo

        build, publishes, _ = handle_factory
        h = build(risk_governor=_btc_governor(), broker="ic_markets", risk_pct=1.0)
        h._apply_account_snapshot(
            AccountInfo(
                account_id="paper_demo1",
                balance=102_000.0,
                equity=102_000.0,
                margin=0.0,
                free_margin=102_000.0,
                margin_level_pct=0.0,
                floating_pnl_usd=0.0,
                open_positions_count=0,
                snapshot_time=datetime.now(tz=UTC),
            )
        )
        h.place_order(_btc_order(lots=0.01))
        _, payload = publishes[0]
        assert payload["lots"] == pytest.approx(2.0)  # NOT 2.04 — fixed base, not equity

    def test_fail_closed_below_min_lots(self, handle_factory) -> None:
        build, publishes, rejections = handle_factory
        # 0.001% of 100k = $1 on a $500 stop → risk-implied 0.002 lots << volume_min.
        h = build(risk_governor=_btc_governor(), broker="ic_markets", risk_pct=0.001)
        h.place_order(_btc_order())
        assert not any(t.startswith("strategy.signal.") for t, _ in publishes)
        assert rejections[-1].reason == "sizing_below_min_lots"

    def test_fail_closed_unknown_instrument(self, handle_factory) -> None:
        build, publishes, rejections = handle_factory
        h = build(risk_governor=_btc_governor(), broker="ic_markets", risk_pct=1.0)
        h.place_order(_btc_order(instrument="DOGEUSD"))
        assert not any(t.startswith("strategy.signal.") for t, _ in publishes)
        assert rejections[-1].reason == "sizing_unknown_instrument"

    def test_sizing_reject_emits_alert(self, handle_factory) -> None:
        build, publishes, _ = handle_factory
        h = build(risk_governor=_btc_governor(), broker="ic_markets", risk_pct=1.0)
        h.place_order(_btc_order(instrument="DOGEUSD"))  # unknown → reject
        alerts = [p for t, p in publishes if t == "notify.send"]
        assert alerts and alerts[-1]["source"] == "risk-governor"
        assert alerts[-1]["severity"] == "warning"

    def test_fail_closed_no_reference_price(self, handle_factory) -> None:
        build, publishes, rejections = handle_factory
        h = build(risk_governor=_btc_governor(), broker="ic_markets", risk_pct=1.0)
        h.place_order(_btc_order(est_entry=None))  # no est_entry, no limit, no quote
        assert not any(t.startswith("strategy.signal.") for t, _ in publishes)
        assert rejections[-1].reason == "sizing_no_reference_price"


# ---------- Place order ----------


class TestPlaceOrder:
    def test_returns_pending_fill_with_ticket(self, handle_factory) -> None:
        build, publishes, _ = handle_factory
        h = build()
        result = h.place_order(_order())
        assert isinstance(result, PendingFill)
        assert result.ticket_id >= 1000
        assert result.instrument == "AUDUSD"
        assert result.direction is Direction.LONG
        assert result.lots == 0.01

    def test_publishes_signal_to_bus(self, handle_factory) -> None:
        build, publishes, _ = handle_factory
        h = build()
        h.place_order(_order())
        assert len(publishes) == 1
        topic, payload = publishes[0]
        assert topic == "strategy.signal.dummy.dummy.9999.paper_demo1.run1"
        assert payload["instance_id"] == "dummy.9999.paper_demo1.run1"
        assert payload["strategy_id"] == "dummy"
        assert payload["instrument"] == "AUDUSD"
        assert payload["direction"] == "long"
        assert payload["lots"] == 0.01
        assert payload["stop_price"] == 0.64900
        assert payload["target_price"] == 0.65200
        assert "ticket_id" in payload

    def test_sequential_orders_have_unique_tickets(self, handle_factory) -> None:
        build, publishes, _ = handle_factory
        h = build()
        p1 = h.place_order(_order())
        p2 = h.place_order(_order())
        p3 = h.place_order(_order())
        assert {p1.ticket_id, p2.ticket_id, p3.ticket_id} == {1000, 1001, 1002}
        assert len(publishes) == 3

    def test_no_gate_check_means_always_publish(self, handle_factory) -> None:
        build, publishes, rejections = handle_factory
        h = build(gate_check=None)
        h.place_order(_order())
        assert len(publishes) == 1
        assert len(rejections) == 0

    def test_gate_allowed_publishes_no_rejection(self, handle_factory) -> None:
        build, publishes, rejections = handle_factory
        h = build(gate_check=lambda order: GateDecision(allowed=True))
        h.place_order(_order())
        assert len(publishes) == 1
        assert len(rejections) == 0

    def test_gate_denied_dispatches_rejection_no_publish(self, handle_factory) -> None:
        build, publishes, rejections = handle_factory
        h = build(
            gate_check=lambda order: GateDecision(
                allowed=False, reason="dd_breach", detail="-4.6% daily"
            )
        )
        result = h.place_order(_order())
        # Strategy STILL gets a PendingFill — the rejection arrives via on_position_update
        assert isinstance(result, PendingFill)
        assert len(publishes) == 0  # NOT published
        assert len(rejections) == 1
        assert rejections[0].reason == "dd_breach"
        assert rejections[0].detail == "-4.6% daily"
        assert rejections[0].ticket_id == result.ticket_id
        assert rejections[0].instrument == "AUDUSD"

    def test_a_sized_order_carries_a_verifiable_gate_ticket(self, handle_factory) -> None:
        """The executor refuses what the gate never approved (audit C3)."""
        from modules.strategy_harness.gate_ticket import verify_ticket

        build, publishes, _ = handle_factory
        h = build(gate_secret="s3cret")
        h.place_order(_order())
        _, payload = publishes[0]
        check = verify_ticket("s3cret", payload["gate_ticket"], payload, account_id="paper_demo1")
        assert check.ok, check

    def test_no_secret_means_no_ticket(self, handle_factory) -> None:
        """Unconfigured handles (tests/legacy) keep working — production always sets it."""
        build, publishes, _ = handle_factory
        h = build()
        h.place_order(_order())
        assert "gate_ticket" not in publishes[0][1]

    def test_a_denied_order_never_mints_a_ticket(self, handle_factory) -> None:
        build, publishes, rejections = handle_factory
        h = build(
            gate_secret="s3cret",
            gate_check=lambda order: GateDecision(allowed=False, reason="news_window"),
        )
        h.place_order(_order())
        assert publishes == []
        assert rejections[0].reason == "news_window"


# ---------- Close position ----------


class TestClosePosition:
    def test_unknown_ticket_dispatches_rejection(self, handle_factory) -> None:
        build, publishes, rejections = handle_factory
        h = build()
        result = h.close_position(99999, reason="manual_close")
        assert isinstance(result, PendingFill)
        assert len(publishes) == 0  # nothing on bus
        assert len(rejections) == 1
        assert rejections[0].reason == "unknown_ticket"
        assert rejections[0].ticket_id == 99999

    def test_known_ticket_publishes_close_request(self, handle_factory) -> None:
        build, publishes, rejections = handle_factory
        h = build()
        # Seed an open position via _apply_fill
        h._apply_fill(
            FillEvent(
                ticket_id=1000,
                trade_id="t1",
                instrument="AUDUSD",
                direction=Direction.LONG,
                lots=0.01,
                fill_price=0.65010,
                fill_time=datetime(2026, 5, 13, 9, tzinfo=UTC),
                stop_price=0.64900,
                target_price=0.65200,
                risk_at_entry_usd=11.0,
                target_at_entry_usd=19.0,
                rr_at_entry=1.73,
                commission_usd=0.5,
                slippage_pips=0.1,
            )
        )
        result = h.close_position(1000, reason="manual_close")
        assert isinstance(result, PendingFill)
        assert result.ticket_id == 1000
        assert len(publishes) == 1
        topic, payload = publishes[0]
        assert topic == "strategy.close_request.dummy.9999.paper_demo1.run1"
        assert payload["ticket"] == 1000
        assert payload["reason"] == "manual_close"
        assert len(rejections) == 0


# ---------- Position cache ----------


class TestPositionCache:
    def test_apply_fill_adds_position(self, handle_factory) -> None:
        build, _, _ = handle_factory
        h = build()
        assert h.get_open_positions() == []
        h._apply_fill(
            FillEvent(
                ticket_id=1000,
                trade_id="t1",
                instrument="AUDUSD",
                direction=Direction.LONG,
                lots=0.01,
                fill_price=0.65010,
                fill_time=datetime(2026, 5, 13, 9, tzinfo=UTC),
                stop_price=0.64900,
                target_price=0.65200,
                risk_at_entry_usd=11.0,
                target_at_entry_usd=19.0,
                rr_at_entry=1.73,
                commission_usd=0.5,
                slippage_pips=0.1,
            )
        )
        positions = h.get_open_positions()
        assert len(positions) == 1
        p = positions[0]
        assert p.ticket == 1000
        assert p.trade_id == "t1"
        assert p.instrument == "AUDUSD"
        assert p.direction is Direction.LONG
        assert p.entry_price == 0.65010
        assert p.lots == 0.01

    def test_apply_close_removes_position(self, handle_factory) -> None:
        build, _, _ = handle_factory
        h = build()
        h._apply_fill(
            FillEvent(
                ticket_id=1000,
                trade_id="t1",
                instrument="AUDUSD",
                direction=Direction.LONG,
                lots=0.01,
                fill_price=0.65010,
                fill_time=datetime(2026, 5, 13, 9, tzinfo=UTC),
                stop_price=0.64900,
                target_price=0.65200,
                risk_at_entry_usd=11.0,
                target_at_entry_usd=19.0,
                rr_at_entry=1.73,
                commission_usd=0.5,
                slippage_pips=0.1,
            )
        )
        assert len(h.get_open_positions()) == 1
        h._apply_close(
            CloseEvent(
                ticket_id=1000,
                trade_id="t1",
                instrument="AUDUSD",
                exit_price=0.65200,
                exit_time=datetime(2026, 5, 13, 10, tzinfo=UTC),
                exit_reason="tp_hit",
                r_multiple=1.73,
                pnl_usd=18.0,
            )
        )
        assert h.get_open_positions() == []

    def test_get_open_positions_is_synchronous_no_bus_call(self, handle_factory) -> None:
        """Strategies call get_open_positions inside on_candle — must be sync."""
        build, publishes, _ = handle_factory
        h = build()
        # Seed via _apply_fill (orchestrator-side update)
        h._apply_fill(
            FillEvent(
                ticket_id=1000,
                trade_id="t1",
                instrument="AUDUSD",
                direction=Direction.LONG,
                lots=0.01,
                fill_price=0.65010,
                fill_time=datetime(2026, 5, 13, 9, tzinfo=UTC),
                stop_price=0.64900,
                target_price=0.65200,
                risk_at_entry_usd=11.0,
                target_at_entry_usd=19.0,
                rr_at_entry=1.73,
                commission_usd=0.5,
                slippage_pips=0.1,
            )
        )
        # Reading positions must NOT publish anything
        before = len(publishes)
        h.get_open_positions()
        h.get_open_positions()
        h.get_open_positions()
        assert len(publishes) == before


# ---------- Account state cache ----------


class TestAccountStateCache:
    def test_initial_account_info_seeded_from_constructor(self, handle_factory) -> None:
        build, _, _ = handle_factory
        h = build(initial_balance=12345.67)
        info = h.get_account_state()
        assert info.account_id == "paper_demo1"
        assert info.balance == 12345.67
        assert info.equity == 12345.67
        assert info.open_positions_count == 0

    def test_apply_account_snapshot_updates_cache(self, handle_factory) -> None:
        from modules.strategy_harness import AccountInfo

        build, _, _ = handle_factory
        h = build(initial_balance=10000.0)
        h._apply_account_snapshot(
            AccountInfo(
                account_id="paper_demo1",
                balance=10500.0,
                equity=10520.0,
                margin=0.0,
                free_margin=10520.0,
                margin_level_pct=0.0,
                floating_pnl_usd=20.0,
                open_positions_count=1,
                snapshot_time=datetime(2026, 5, 13, 11, tzinfo=UTC),
            )
        )
        info = h.get_account_state()
        assert info.balance == 10500.0
        assert info.equity == 10520.0
        assert info.floating_pnl_usd == 20.0
        assert info.open_positions_count == 1


# ---------- Partial close (Phase 7+ additive) ----------


def _open_position(h: BusAccountHandle, lots: float = 0.10) -> int:
    """Helper: place_order + apply synthetic fill, return ticket_id."""
    pending = h.place_order(_order(lots=lots))
    fill = FillEvent(
        ticket_id=pending.ticket_id,
        trade_id=f"t_{pending.ticket_id}",
        instrument="AUDUSD",
        direction=Direction.LONG,
        lots=lots,
        fill_price=0.65010,
        fill_time=datetime(2026, 5, 18, 10, 1, tzinfo=UTC),
        stop_price=0.64900,
        target_price=0.65200,
        risk_at_entry_usd=11.0,
        target_at_entry_usd=19.0,
        rr_at_entry=1.73,
        commission_usd=0.05,
        slippage_pips=0.5,
    )
    h._apply_fill(fill)
    return pending.ticket_id


class TestPartialClose:
    def test_fraction_published_in_payload(self, handle_factory) -> None:
        build, publishes, _ = handle_factory
        h = build()
        ticket = _open_position(h)
        publishes.clear()
        result = h.close_position(ticket, "partial_tp1", fraction=0.5)
        assert isinstance(result, PendingFill)
        assert len(publishes) == 1
        topic, payload = publishes[0]
        assert topic == "strategy.close_request.dummy.9999.paper_demo1.run1"
        assert payload["ticket"] == ticket
        assert payload["fraction"] == 0.5

    def test_full_close_omits_fraction_field(self, handle_factory) -> None:
        """Backwards-compat: full close payload should NOT have fraction key."""
        build, publishes, _ = handle_factory
        h = build()
        ticket = _open_position(h)
        publishes.clear()
        h.close_position(ticket, "tp_hit")  # default fraction=1.0
        _, payload = publishes[0]
        assert "fraction" not in payload

    def test_invalid_fraction_synthesizes_rejection(self, handle_factory) -> None:
        build, publishes, rejections = handle_factory
        h = build()
        ticket = _open_position(h)
        publishes.clear()
        rejections.clear()
        for bad in (0.0, -0.1, 1.5, 2.0):
            h.close_position(ticket, "test_bad", fraction=bad)
        # 4 invalid attempts → 4 synthesized rejections, 0 publishes
        assert len(rejections) == 4
        assert len(publishes) == 0
        assert all(r.reason == "invalid_fraction" for r in rejections)

    def test_apply_partial_close_reduces_cached_lots(self, handle_factory) -> None:
        build, _, _ = handle_factory
        h = build()
        ticket = _open_position(h, lots=0.10)
        h._apply_partial_close(ticket, remaining_lots=0.05)
        # Position still in cache with reduced lots
        positions = h.get_open_positions()
        assert len(positions) == 1
        assert positions[0].ticket == ticket
        assert positions[0].lots == pytest.approx(0.05)


# ---------- Modify position (Phase 7+ additive) ----------


class TestModifyPosition:
    def test_publishes_modify_request_with_new_sl(self, handle_factory) -> None:
        build, publishes, _ = handle_factory
        h = build()
        ticket = _open_position(h)
        publishes.clear()
        result = h.modify_position(ticket, stop_price=0.65010, reason="be_move")
        assert isinstance(result, PendingFill)
        assert len(publishes) == 1
        topic, payload = publishes[0]
        assert topic == "strategy.modify_request.dummy.9999.paper_demo1.run1"
        assert payload["ticket"] == ticket
        assert payload["stop_price"] == 0.65010
        assert "target_price" not in payload  # only SL was passed
        assert payload["reason"] == "be_move"

    def test_can_modify_both_sl_and_tp(self, handle_factory) -> None:
        build, publishes, _ = handle_factory
        h = build()
        ticket = _open_position(h)
        publishes.clear()
        h.modify_position(ticket, stop_price=0.65010, target_price=0.65400)
        _, payload = publishes[0]
        assert payload["stop_price"] == 0.65010
        assert payload["target_price"] == 0.65400

    def test_modify_with_no_change_synthesizes_rejection(self, handle_factory) -> None:
        build, publishes, rejections = handle_factory
        h = build()
        ticket = _open_position(h)
        publishes.clear()
        rejections.clear()
        h.modify_position(ticket)  # both None
        assert len(rejections) == 1
        assert rejections[0].reason == "modify_no_change"
        assert len(publishes) == 0

    def test_modify_unknown_ticket_synthesizes_rejection(self, handle_factory) -> None:
        build, _, rejections = handle_factory
        h = build()
        rejections.clear()
        h.modify_position(99999, stop_price=0.65000)
        assert len(rejections) == 1
        assert rejections[0].reason == "unknown_ticket"

    def test_apply_modify_updates_cached_sl_and_tp(self, handle_factory) -> None:
        build, _, _ = handle_factory
        h = build()
        ticket = _open_position(h)
        h._apply_modify(ticket, new_stop_price=0.65010, new_target_price=None)
        positions = h.get_open_positions()
        assert positions[0].stop_price == pytest.approx(0.65010)
        # TP unchanged
        assert positions[0].target_price == pytest.approx(0.65200)
        # Modify only TP
        h._apply_modify(ticket, new_stop_price=None, new_target_price=0.65500)
        positions = h.get_open_positions()
        assert positions[0].target_price == pytest.approx(0.65500)
        assert positions[0].stop_price == pytest.approx(0.65010)  # still moved SL
