"""Test StrategyBase ABC contract + dummy strategy fixture (interface v2)."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from modules.candle_importer.models import Bar, Timeframe
from modules.strategy_harness import (
    AccountHandle,
    AccountInfo,
    CloseEvent,
    Direction,
    FillEvent,
    OrderRequest,
    PendingFill,
    PositionInfo,
    StrategyBase,
)
from modules.strategy_harness.account_handle import ModifyAckEvent, PartialCloseEvent

FIXTURE_ROOT = Path(__file__).resolve().parents[2] / "fixtures" / "dummy_strategy"


# ---------- Mock account handle for unit tests (v2 contract, Phase 6d.3+) ----------


class MockAccountHandle:
    """Minimal v2 AccountHandle for StrategyBase contract tests.

    Returns PendingFill from place_order (interface v2). The caller (test)
    is responsible for driving FillEvent / CloseEvent / RejectedSignal
    through `strategy.on_position_update` to advance the dummy strategy's
    state from "pending" → "open" → "closed".

    Use `auto_fill_on_place()` if you want the mock to synthesize the
    FillEvent automatically — most fixture tests use this.
    """

    def __init__(self, account_id: str = "test_acc", auto_fill: bool = True) -> None:
        self._account_id = account_id
        self._next_ticket = 100
        self.positions: dict[int, PositionInfo] = {}
        self.placed_orders: list[OrderRequest] = []
        self.closed_tickets: list[tuple[int, str]] = []
        self._auto_fill = auto_fill
        # When attached to a strategy, the mock fires on_position_update events
        # automatically to mimic what PaperTraderWinglet would do over the bus.
        self._strategy: StrategyBase | None = None

    def attach_strategy(self, strategy: StrategyBase) -> None:
        """Wire the mock to deliver FillEvent/CloseEvent back to the strategy
        in the same way PaperTraderWinglet + OrchestratorWinglet would over
        the bus. Lets us write the dummy fixture tests synchronously.
        """
        self._strategy = strategy

    @property
    def account_id(self) -> str:
        return self._account_id

    @property
    def account_type(self) -> str:
        return "paper"

    def place_order(self, order: OrderRequest) -> PendingFill:
        self.placed_orders.append(order)
        ticket = self._next_ticket
        self._next_ticket += 1
        pending = PendingFill(
            ticket_id=ticket,
            instrument=order.instrument,
            direction=order.direction,
            lots=order.lots,
        )
        # Track as an "open" position from the mock's perspective
        now = datetime.now(tz=UTC)
        self.positions[ticket] = PositionInfo(
            ticket=ticket,
            trade_id=f"t_{ticket}",
            instrument=order.instrument,
            direction=order.direction,
            lots=order.lots,
            entry_price=1.0,
            current_price=1.0,
            stop_price=order.stop_price,
            target_price=order.target_price,
            unrealized_pnl_usd=0.0,
            opened_at=now,
        )
        # Auto-deliver FillEvent so strategy state advances pending → open
        if self._auto_fill and self._strategy is not None:
            risk = order.risk_at_entry_usd or 10.0
            target = order.target_at_entry_usd or 20.0
            self._strategy.on_position_update(
                FillEvent(
                    ticket_id=ticket,
                    trade_id=f"t_{ticket}",
                    instrument=order.instrument,
                    direction=order.direction,
                    lots=order.lots,
                    fill_price=1.0,
                    fill_time=now,
                    stop_price=order.stop_price,
                    target_price=order.target_price,
                    risk_at_entry_usd=risk,
                    target_at_entry_usd=target,
                    rr_at_entry=target / risk if risk else 0.0,
                    commission_usd=0.07,
                    slippage_pips=0.5,
                )
            )
        return pending

    def close_position(self, ticket: int, reason: str, fraction: float = 1.0) -> PendingFill:
        self.closed_tickets.append((ticket, reason))
        if not (0.0 < fraction <= 1.0):
            return PendingFill(ticket_id=ticket, instrument="", direction=Direction.LONG, lots=0.0)
        pos = self.positions.pop(ticket, None) if fraction >= 1.0 else self.positions.get(ticket)
        if pos is None:
            return PendingFill(ticket_id=ticket, instrument="", direction=Direction.LONG, lots=0.0)
        if fraction >= 1.0:
            # Full close — auto-deliver CloseEvent
            if self._auto_fill and self._strategy is not None:
                self._strategy.on_position_update(
                    CloseEvent(
                        ticket_id=ticket,
                        trade_id=pos.trade_id or f"t_{ticket}",
                        instrument=pos.instrument,
                        exit_price=pos.current_price,
                        exit_time=datetime.now(tz=UTC),
                        exit_reason=reason,
                        r_multiple=0.0,
                        pnl_usd=0.0,
                    )
                )
        else:
            # Partial close — reduce lots in mock cache, deliver PartialCloseEvent
            closed_lots = pos.lots * fraction
            remaining_lots = pos.lots - closed_lots
            self.positions[ticket] = PositionInfo(
                ticket=pos.ticket,
                trade_id=pos.trade_id,
                instrument=pos.instrument,
                direction=pos.direction,
                lots=remaining_lots,
                entry_price=pos.entry_price,
                current_price=pos.current_price,
                stop_price=pos.stop_price,
                target_price=pos.target_price,
                unrealized_pnl_usd=pos.unrealized_pnl_usd,
                opened_at=pos.opened_at,
            )
            if self._auto_fill and self._strategy is not None:
                self._strategy.on_position_update(
                    PartialCloseEvent(
                        ticket_id=ticket,
                        trade_id=pos.trade_id or f"t_{ticket}",
                        instrument=pos.instrument,
                        fraction_closed=fraction,
                        closed_lots=closed_lots,
                        remaining_lots=remaining_lots,
                        exit_price=pos.current_price,
                        exit_time=datetime.now(tz=UTC),
                        reason=reason,
                        partial_pnl_usd=0.0,
                        partial_r_multiple=0.0,
                    )
                )
        return PendingFill(
            ticket_id=ticket,
            instrument=pos.instrument,
            direction=pos.direction,
            lots=pos.lots * fraction,
        )

    def modify_position(
        self,
        ticket: int,
        stop_price: float | None = None,
        target_price: float | None = None,
        reason: str = "",
    ) -> PendingFill:
        pos = self.positions.get(ticket)
        if pos is None or (stop_price is None and target_price is None):
            return PendingFill(ticket_id=ticket, instrument="", direction=Direction.LONG, lots=0.0)
        # Mutate mock cache
        self.positions[ticket] = PositionInfo(
            ticket=pos.ticket,
            trade_id=pos.trade_id,
            instrument=pos.instrument,
            direction=pos.direction,
            lots=pos.lots,
            entry_price=pos.entry_price,
            current_price=pos.current_price,
            stop_price=stop_price if stop_price is not None else pos.stop_price,
            target_price=target_price if target_price is not None else pos.target_price,
            unrealized_pnl_usd=pos.unrealized_pnl_usd,
            opened_at=pos.opened_at,
        )
        if self._auto_fill and self._strategy is not None:
            self._strategy.on_position_update(
                ModifyAckEvent(
                    ticket_id=ticket,
                    trade_id=pos.trade_id or f"t_{ticket}",
                    instrument=pos.instrument,
                    new_stop_price=stop_price,
                    new_target_price=target_price,
                    modified_at=datetime.now(tz=UTC),
                    reason=reason,
                )
            )
        return PendingFill(
            ticket_id=ticket,
            instrument=pos.instrument,
            direction=pos.direction,
            lots=pos.lots,
        )

    def cancel_order(self, ticket: int, reason: str = "") -> PendingFill:
        """Phase 7+ sub-7h: minimal mock impl. Tests covering cancel_order
        semantics live in test_bus_account_handle / test_order_mgmt — this
        stub keeps the Protocol satisfied for strategy-base fixture tests.
        """
        _ = reason
        return PendingFill(ticket_id=ticket, instrument="", direction=Direction.LONG, lots=0.0)

    def modify_order(
        self,
        ticket: int,
        limit_price: float | None = None,
        stop_trigger_price: float | None = None,
        stop_price: float | None = None,
        target_price: float | None = None,
        expires_after_bars: int | None = None,
        reason: str = "",
    ) -> PendingFill:
        """Phase 7+ sub-7h: minimal mock impl — see cancel_order docstring."""
        _ = (
            limit_price,
            stop_trigger_price,
            stop_price,
            target_price,
            expires_after_bars,
            reason,
        )
        return PendingFill(ticket_id=ticket, instrument="", direction=Direction.LONG, lots=0.0)

    def get_open_positions(self) -> list[PositionInfo]:
        return list(self.positions.values())

    def get_account_state(self) -> AccountInfo:
        return AccountInfo(
            account_id=self._account_id,
            balance=10000.0,
            equity=10000.0,
            margin=0.0,
            free_margin=10000.0,
            margin_level_pct=0.0,
            floating_pnl_usd=0.0,
            open_positions_count=len(self.positions),
            snapshot_time=datetime.now(tz=UTC),
        )


def _make_bar(ts: datetime, close: float = 0.65) -> Bar:
    return Bar(
        symbol="AUDUSD",
        timeframe=Timeframe.M1,
        open_time_utc=ts,
        open=close - 0.0001,
        high=close + 0.0001,
        low=close - 0.0002,
        close=close,
        volume=100.0,
        source="test",
    )


# ---------- ABC contract tests ----------


class TestStrategyBaseABC:
    def test_cannot_instantiate_directly(self) -> None:
        with pytest.raises(TypeError, match="abstract"):
            StrategyBase("/tmp")  # type: ignore[abstract]

    def test_missing_method_blocks_subclass_instantiation(self) -> None:
        class Incomplete(StrategyBase):
            name = "incomplete"
            magic_base = 1
            template_version = "0.0.1"

            def init(self) -> bool:
                return True

            # Missing start, stop, kill, heartbeat, get_state, update_config

        with pytest.raises(TypeError, match="abstract"):
            Incomplete("/tmp")  # type: ignore[abstract]


# ---------- AccountHandle Protocol tests ----------


class TestAccountHandleProtocol:
    def test_mock_satisfies_protocol(self) -> None:
        h = MockAccountHandle()
        assert isinstance(h, AccountHandle)

    def test_place_order_returns_pending_fill(self) -> None:
        h = MockAccountHandle()
        order = OrderRequest(
            instrument="AUDUSD",
            direction=Direction.LONG,
            lots=0.01,
            stop_price=0.649,
            target_price=0.654,
        )
        result = h.place_order(order)
        # v2: place_order returns PendingFill, not Fill. Actual fill arrives
        # via on_position_update.
        assert isinstance(result, PendingFill)
        assert result.instrument == "AUDUSD"
        assert result.lots == 0.01
        assert result.ticket_id >= 100


# ---------- Dummy strategy fixture tests ----------


class TestDummyStrategyFixture:
    def test_dummy_strategy_loads_and_inits(self) -> None:
        # Load directly from fixture path
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "dummy_strategy_module", FIXTURE_ROOT / "strategy.py"
        )
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        strat = mod.DummyStrategy(instance_path=str(FIXTURE_ROOT))
        assert strat.init() is True
        assert strat.config["bucket_a_locked"]["signal_every_n_candles"] == 5

    def test_dummy_strategy_fires_signal_after_n_candles(self) -> None:
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "dummy_strategy_module2", FIXTURE_ROOT / "strategy.py"
        )
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        strat = mod.DummyStrategy(instance_path=str(FIXTURE_ROOT))
        strat.init()
        handle = MockAccountHandle()
        handle.attach_strategy(strat)
        strat.start(handle)

        # Feed 5 candles → signal fires on the 5th
        base_ts = datetime(2026, 5, 11, 9, 0, tzinfo=UTC)
        for i in range(5):
            strat.on_candle(_make_bar(base_ts.replace(minute=i)))

        assert len(handle.placed_orders) == 1
        assert strat.state["open_ticket"] is not None
        # v2: last_action is overwritten by the post-place_order line in
        # on_candle when the mock delivers FillEvent synchronously inside
        # place_order. The OPEN state (open_ticket set) is the real signal.
        assert strat.state["last_action"].startswith(("submitted_ticket_", "filled_ticket_"))

    def test_dummy_strategy_closes_after_exit_n_candles(self) -> None:
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "dummy_strategy_module3", FIXTURE_ROOT / "strategy.py"
        )
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        strat = mod.DummyStrategy(instance_path=str(FIXTURE_ROOT))
        strat.init()
        handle = MockAccountHandle()
        handle.attach_strategy(strat)
        strat.start(handle)

        # Drive 5 candles to open, then 3 more to trigger time-based exit
        base_ts = datetime(2026, 5, 11, 9, 0, tzinfo=UTC)
        for i in range(8):
            strat.on_candle(_make_bar(base_ts.replace(minute=i)))

        assert strat.state["open_ticket"] is None
        assert len(handle.closed_tickets) == 1
        assert handle.closed_tickets[0][1] == "timeout"

    def test_kill_closes_open_position(self) -> None:
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "dummy_strategy_module4", FIXTURE_ROOT / "strategy.py"
        )
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        strat = mod.DummyStrategy(instance_path=str(FIXTURE_ROOT))
        strat.init()
        handle = MockAccountHandle()
        handle.attach_strategy(strat)
        strat.start(handle)
        base_ts = datetime(2026, 5, 11, 9, 0, tzinfo=UTC)
        for i in range(5):
            strat.on_candle(_make_bar(base_ts.replace(minute=i)))
        assert strat.state["open_ticket"] is not None

        strat.kill()
        assert strat.state["open_ticket"] is None
        assert handle.closed_tickets[-1][1] == "crisis_kill"

    def test_update_config_rejects_bucket_a(self) -> None:
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "dummy_strategy_module5", FIXTURE_ROOT / "strategy.py"
        )
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        strat = mod.DummyStrategy(instance_path=str(FIXTURE_ROOT))
        strat.init()

        # Bucket A override → reject
        assert strat.update_config({"signal_every_n_candles": 1}) is False
        # Bucket B override → accept
        assert strat.update_config({"risk_per_trade_pct": 0.25}) is True
        assert strat.config["bucket_b_overrideable"]["risk_per_trade_pct"] == 0.25

    def test_on_crisis_kill_all_calls_kill(self) -> None:
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "dummy_strategy_module6", FIXTURE_ROOT / "strategy.py"
        )
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        strat = mod.DummyStrategy(instance_path=str(FIXTURE_ROOT))
        strat.init()
        handle = MockAccountHandle()
        handle.attach_strategy(strat)
        strat.start(handle)
        base_ts = datetime(2026, 5, 11, 9, 0, tzinfo=UTC)
        for i in range(5):
            strat.on_candle(_make_bar(base_ts.replace(minute=i)))

        strat.on_crisis("kill_all")
        assert strat.state["open_ticket"] is None
        assert strat.state["last_action"] == "killed"

    def test_on_crisis_other_modes_are_noop(self) -> None:
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "dummy_strategy_module7", FIXTURE_ROOT / "strategy.py"
        )
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        strat = mod.DummyStrategy(instance_path=str(FIXTURE_ROOT))
        strat.init()
        handle = MockAccountHandle()
        handle.attach_strategy(strat)
        strat.start(handle)
        base_ts = datetime(2026, 5, 11, 9, 0, tzinfo=UTC)
        for i in range(5):
            strat.on_candle(_make_bar(base_ts.replace(minute=i)))
        ticket = strat.state["open_ticket"]
        assert ticket is not None

        strat.on_crisis("kick_credentials")
        # Position still open — kick_credentials does not call kill()
        assert strat.state["open_ticket"] == ticket
