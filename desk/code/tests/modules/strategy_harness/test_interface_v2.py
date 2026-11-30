"""Interface version 2 contract tests (Phase 6d.3).

Validates the BREAKING change from v1 → v2:
  - `place_order` returns `PendingFill` (no synchronous Fill)
  - Fills / closes / rejects arrive via `on_position_update(event)`
  - `on_position_update` is a required ABC method (TypeError on omission)
  - TemplateLoader rejects `interface_version: 1` with a migration hint
  - dummy_strategy fixture is on v2 and runs end-to-end with a fake v2 handle

These tests do NOT depend on PaperAccountHandle (that still returns Fill;
gets rewritten in 6d.5). They use a FakeV2Handle that implements the v2
Protocol directly.
"""

from __future__ import annotations

import importlib.util
import json
import shutil
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path

import pytest

from modules.strategy_harness import (
    AccountHandle,
    AccountInfo,
    CloseEvent,
    Direction,
    FillEvent,
    OrderRequest,
    PendingFill,
    PositionInfo,
    RejectedSignal,
    StrategyBase,
    TemplateLoader,
    TemplateLoaderError,
    load_state_with_fallback,
    save_state_atomic,
)
from modules.strategy_harness.account_handle import (
    PositionUpdateEvent,
)

FIXTURE_ROOT = Path(__file__).resolve().parents[2] / "fixtures" / "dummy_strategy"


# ---------- Fake v2 AccountHandle for tests ----------


class FakeV2Handle:
    """Test double that speaks v2: place_order returns PendingFill, owner
    can fire FillEvent / CloseEvent / RejectedSignal at the strategy.
    """

    def __init__(self, account_id: str = "demo1") -> None:
        self._account_id = account_id
        self._next_ticket = 100
        self.placed_orders: list[OrderRequest] = []
        self.close_requests: list[tuple[int, str]] = []

    @property
    def account_id(self) -> str:
        return self._account_id

    @property
    def account_type(self) -> str:
        return "paper"

    def place_order(self, order: OrderRequest) -> PendingFill:
        self.placed_orders.append(order)
        ticket_id = self._next_ticket
        self._next_ticket += 1
        return PendingFill(
            ticket_id=ticket_id,
            instrument=order.instrument,
            direction=order.direction,
            lots=order.lots,
        )

    def close_position(self, ticket: int, reason: str) -> PendingFill:
        self.close_requests.append((ticket, reason))
        # v2: close_position is async too — returns PendingFill, CloseEvent
        # arrives via on_position_update later (test fires it manually).
        return PendingFill(
            ticket_id=ticket,
            instrument="AUDUSD",
            direction=Direction.LONG,
            lots=0.01,
        )

    def get_open_positions(self) -> list[PositionInfo]:
        return []

    def get_account_state(self) -> AccountInfo:
        return AccountInfo(
            account_id=self._account_id,
            balance=10000.0,
            equity=10000.0,
            margin=0.0,
            free_margin=10000.0,
            margin_level_pct=0.0,
            floating_pnl_usd=0.0,
            open_positions_count=0,
            snapshot_time=datetime(2026, 5, 13, tzinfo=UTC),
        )


# ---------- Tests ----------


class TestV2Dataclasses:
    def test_pending_fill_shape(self) -> None:
        p = PendingFill(ticket_id=42, instrument="AUDUSD", direction=Direction.LONG, lots=0.1)
        assert p.ticket_id == 42
        assert p.instrument == "AUDUSD"
        assert p.direction is Direction.LONG
        assert p.lots == 0.1

    def test_fill_event_shape(self) -> None:
        f = FillEvent(
            ticket_id=42,
            trade_id="t42",
            instrument="AUDUSD",
            direction=Direction.LONG,
            lots=0.1,
            fill_price=0.6500,
            fill_time=datetime(2026, 5, 13, 9, tzinfo=UTC),
            stop_price=0.6495,
            target_price=0.6510,
            risk_at_entry_usd=50.0,
            target_at_entry_usd=100.0,
            rr_at_entry=2.0,
            commission_usd=0.5,
            slippage_pips=0.1,
        )
        assert f.ticket_id == 42
        assert f.rr_at_entry == 2.0

    def test_close_event_shape(self) -> None:
        c = CloseEvent(
            ticket_id=42,
            trade_id="t42",
            instrument="AUDUSD",
            exit_price=0.6510,
            exit_time=datetime(2026, 5, 13, 11, tzinfo=UTC),
            exit_reason="tp_hit",
            r_multiple=2.0,
            pnl_usd=100.0,
        )
        assert c.exit_reason == "tp_hit"
        assert c.pnl_usd == 100.0

    def test_rejected_signal_shape(self) -> None:
        r = RejectedSignal(
            ticket_id=42, instrument="AUDUSD", reason="gate_failed", detail="dd_breach"
        )
        assert r.reason == "gate_failed"
        assert r.detail == "dd_breach"

    def test_position_update_event_union(self) -> None:
        # PositionUpdateEvent is a discriminated union; isinstance dispatch
        # is the documented mechanism for strategies.
        events: list[PositionUpdateEvent] = [
            FillEvent(
                ticket_id=1,
                trade_id="t1",
                instrument="AUDUSD",
                direction=Direction.LONG,
                lots=0.1,
                fill_price=0.65,
                fill_time=datetime(2026, 5, 13, tzinfo=UTC),
                stop_price=0.649,
                target_price=0.652,
                risk_at_entry_usd=10.0,
                target_at_entry_usd=20.0,
                rr_at_entry=2.0,
                commission_usd=0.1,
                slippage_pips=0.0,
            ),
            CloseEvent(
                ticket_id=1,
                trade_id="t1",
                instrument="AUDUSD",
                exit_price=0.652,
                exit_time=datetime(2026, 5, 13, tzinfo=UTC),
                exit_reason="tp_hit",
                r_multiple=2.0,
                pnl_usd=20.0,
            ),
            RejectedSignal(ticket_id=2, instrument="AUDUSD", reason="dd_breach"),
        ]
        # Pattern-match via isinstance — what strategies actually do
        seen: list[str] = []
        for e in events:
            if isinstance(e, FillEvent):
                seen.append("fill")
            elif isinstance(e, CloseEvent):
                seen.append("close")
            elif isinstance(e, RejectedSignal):
                seen.append("reject")
        assert seen == ["fill", "close", "reject"]


class TestStrategyBaseV2Contract:
    """on_position_update is abstract in v2 — subclasses MUST implement it."""

    def test_missing_on_position_update_raises_typeerror(self) -> None:
        # Define a strategy that omits on_position_update
        class IncompleteStrategy(StrategyBase):
            name = "incomplete"
            magic_base = 1
            template_version = "0.1.0"

            def init(self) -> bool:
                return True

            def start(self, account_handle: AccountHandle) -> bool:
                return True

            def stop(self) -> bool:
                return True

            def kill(self) -> bool:
                return True

            def heartbeat(self) -> dict:
                return {}

            def get_state(self) -> dict:
                return {}

            def update_config(self, diff: dict) -> bool:
                return True

            # ← deliberately NO on_position_update

        with pytest.raises(TypeError, match="on_position_update"):
            IncompleteStrategy(instance_path=Path("/tmp/x"))


class TestTemplateLoaderV2:
    """Loader accepts v2, rejects v1 with migration hint."""

    def test_v2_loads(self, tmp_path: Path) -> None:
        dest = tmp_path / "dummy"
        shutil.copytree(FIXTURE_ROOT, dest, ignore=shutil.ignore_patterns("tests", "__pycache__"))
        # Remove __init__.py if present
        init_py = dest / "__init__.py"
        if init_py.exists():
            init_py.unlink()

        loaded = TemplateLoader().load(dest)
        assert loaded.module_json.interface_version == 2
        assert loaded.module_json.name == "dummy"
        assert loaded.module_json.template_version == "0.2.0"

    def test_v1_rejected_with_migration_hint(self, tmp_path: Path) -> None:
        dest = tmp_path / "old_dummy"
        shutil.copytree(FIXTURE_ROOT, dest, ignore=shutil.ignore_patterns("tests", "__pycache__"))
        init_py = dest / "__init__.py"
        if init_py.exists():
            init_py.unlink()

        # Force module.json back to interface_version: 1
        mj_path = dest / "module.json"
        mj = json.loads(mj_path.read_text(encoding="utf-8"))
        mj["interface_version"] = 1
        mj_path.write_text(json.dumps(mj), encoding="utf-8")

        with pytest.raises(TemplateLoaderError) as exc_info:
            TemplateLoader().load(dest)

        msg = str(exc_info.value)
        assert "interface_version 1 not supported" in msg
        assert "Migrate" in msg
        assert "on_position_update" in msg
        assert "PendingFill" in msg


class TestDummyStrategyV2EndToEnd:
    """Drive the v2 dummy strategy through a full submit → fill → close cycle
    using a FakeV2Handle that returns PendingFill + lets the test fire
    FillEvent / CloseEvent at the strategy.
    """

    def _load_dummy(self, tmp_path: Path):
        """Copy fixture + dynamic-import the DummyStrategy class."""
        dest = tmp_path / "dummy_inst"
        shutil.copytree(FIXTURE_ROOT, dest, ignore=shutil.ignore_patterns("tests", "__pycache__"))
        init_py = dest / "__init__.py"
        if init_py.exists():
            init_py.unlink()

        # Also write a config.json so the strategy doesn't read the default
        config = {
            "bucket_a_locked": {
                "signal_every_n_candles": 3,
                "exit_after_n_candles": 2,
                "stop_pips": 10,
                "target_pips": 20,
            },
            "bucket_b_overrideable": {},
        }
        (dest / "config.json").write_text(json.dumps(config), encoding="utf-8")

        unique = f"_dummy_v2_{uuid.uuid4().hex[:8]}"
        spec = importlib.util.spec_from_file_location(unique, dest / "strategy.py")
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        sys.modules[unique] = mod
        spec.loader.exec_module(mod)
        return mod.DummyStrategy(instance_path=dest)

    def _bar(self, close: float = 0.65000, minute: int = 0):
        from modules.candle_importer.models import Bar

        return Bar(
            symbol="AUDUSD",
            timeframe="M1",
            open_time_utc=datetime(2026, 5, 13, 9, minute, tzinfo=UTC),
            open=close - 0.00005,
            high=close + 0.00010,
            low=close - 0.00010,
            close=close,
            volume=100.0,
            source="test",
        )

    def test_signal_returns_pending_fill_and_strategy_stores_ticket(self, tmp_path: Path) -> None:
        s = self._load_dummy(tmp_path)
        h = FakeV2Handle()
        assert s.init() is True
        assert s.start(h) is True

        # Drive 3 candles — signal fires on the 3rd
        for i in range(3):
            s.on_candle(self._bar(minute=i))
        assert len(h.placed_orders) == 1
        assert s.state["pending_ticket"] is not None
        assert s.state["open_ticket"] is None
        assert s.state["last_action"].startswith("submitted_ticket_")

    def test_fill_event_promotes_pending_to_open(self, tmp_path: Path) -> None:
        s = self._load_dummy(tmp_path)
        h = FakeV2Handle()
        s.init()
        s.start(h)

        for i in range(3):
            s.on_candle(self._bar(minute=i))
        pending_ticket = s.state["pending_ticket"]
        assert pending_ticket is not None

        # Simulate the FillEvent that PaperTraderWinglet would publish
        s.on_position_update(
            FillEvent(
                ticket_id=pending_ticket,
                trade_id=f"t{pending_ticket}",
                instrument="AUDUSD",
                direction=Direction.LONG,
                lots=0.01,
                fill_price=0.65010,
                fill_time=datetime(2026, 5, 13, 9, 3, tzinfo=UTC),
                stop_price=0.65000,
                target_price=0.65020,
                risk_at_entry_usd=10.0,
                target_at_entry_usd=20.0,
                rr_at_entry=2.0,
                commission_usd=0.1,
                slippage_pips=0.0,
            )
        )
        assert s.state["open_ticket"] == pending_ticket
        assert s.state["pending_ticket"] is None
        assert s.state["last_action"] == f"filled_ticket_{pending_ticket}"

    def test_rejected_signal_clears_pending(self, tmp_path: Path) -> None:
        s = self._load_dummy(tmp_path)
        h = FakeV2Handle()
        s.init()
        s.start(h)

        for i in range(3):
            s.on_candle(self._bar(minute=i))
        pending_ticket = s.state["pending_ticket"]
        assert pending_ticket is not None

        s.on_position_update(
            RejectedSignal(ticket_id=pending_ticket, instrument="AUDUSD", reason="dd_breach")
        )
        assert s.state["pending_ticket"] is None
        assert s.state["open_ticket"] is None
        assert s.state["last_action"] == "rejected_dd_breach"

    def test_close_event_clears_open_ticket(self, tmp_path: Path) -> None:
        s = self._load_dummy(tmp_path)
        h = FakeV2Handle()
        s.init()
        s.start(h)

        # Open
        for i in range(3):
            s.on_candle(self._bar(minute=i))
        ticket = s.state["pending_ticket"]
        s.on_position_update(
            FillEvent(
                ticket_id=ticket,
                trade_id=f"t{ticket}",
                instrument="AUDUSD",
                direction=Direction.LONG,
                lots=0.01,
                fill_price=0.65010,
                fill_time=datetime(2026, 5, 13, 9, 3, tzinfo=UTC),
                stop_price=0.65000,
                target_price=0.65020,
                risk_at_entry_usd=10.0,
                target_at_entry_usd=20.0,
                rr_at_entry=2.0,
                commission_usd=0.1,
                slippage_pips=0.0,
            )
        )
        assert s.state["open_ticket"] == ticket

        # TP hit
        s.on_position_update(
            CloseEvent(
                ticket_id=ticket,
                trade_id=f"t{ticket}",
                instrument="AUDUSD",
                exit_price=0.65020,
                exit_time=datetime(2026, 5, 13, 9, 5, tzinfo=UTC),
                exit_reason="tp_hit",
                r_multiple=2.0,
                pnl_usd=20.0,
            )
        )
        assert s.state["open_ticket"] is None
        assert s.state["last_action"] == "closed_tp_hit"


class TestV2StateRoundTrip:
    """A5 (6e.2): state.json round-trip preserves v2 strategy contract.

    The orchestrator does `strategy.state.update(load_state_with_fallback(...))`
    on instance start (see orchestrator.py:108-112). If serialization mangles
    or load-time normalization drops v2 fields (`pending`, `pending_ticket`,
    `open_ticket`), recovery from crash mid-fill breaks silently — the
    strategy would either double-submit (lost pending) or refuse to act
    (stuck pending_ticket).
    """

    def _load_dummy(self, tmp_path: Path):
        """Mirror TestDummyStrategyV2EndToEnd._load_dummy."""
        dest = tmp_path / f"dummy_inst_{uuid.uuid4().hex[:6]}"
        shutil.copytree(FIXTURE_ROOT, dest, ignore=shutil.ignore_patterns("tests", "__pycache__"))
        init_py = dest / "__init__.py"
        if init_py.exists():
            init_py.unlink()
        config = {
            "bucket_a_locked": {
                "signal_every_n_candles": 3,
                "exit_after_n_candles": 2,
                "stop_pips": 10,
                "target_pips": 20,
            },
            "bucket_b_overrideable": {},
        }
        (dest / "config.json").write_text(json.dumps(config), encoding="utf-8")
        unique = f"_dummy_v2_state_{uuid.uuid4().hex[:8]}"
        spec = importlib.util.spec_from_file_location(unique, dest / "strategy.py")
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        sys.modules[unique] = mod
        spec.loader.exec_module(mod)
        return mod.DummyStrategy(instance_path=dest), mod.DummyStrategy, dest

    def _bar(self, minute: int = 0):
        from modules.candle_importer.models import Bar

        return Bar(
            symbol="AUDUSD",
            timeframe="M1",
            open_time_utc=datetime(2026, 5, 13, 9, minute, tzinfo=UTC),
            open=0.64995,
            high=0.65010,
            low=0.64990,
            close=0.65000,
            volume=100.0,
            source="test",
        )

    def test_pending_state_survives_round_trip_and_suppresses_resubmit(
        self, tmp_path: Path
    ) -> None:
        s, Dummy, inst_path = self._load_dummy(tmp_path)
        h = FakeV2Handle()
        s.init()
        s.start(h)

        # Drive 3 candles → signal fires, strategy enters pending state
        for i in range(3):
            s.on_candle(self._bar(minute=i))
        assert s.state["pending"] is True
        assert s.state["pending_ticket"] is not None
        pending_ticket = s.state["pending_ticket"]

        # Snapshot v2 state — must contain all expected keys (catches dict-shape drift)
        snapshot = s.get_state()
        for k in (
            "candles_seen",
            "candles_since_entry",
            "pending",
            "pending_ticket",
            "open_ticket",
            "last_action",
        ):
            assert k in snapshot, f"v2 state missing key {k}"

        # Save → Load round-trip via the orchestrator's IO helpers
        state_path = inst_path / "state.json"
        save_state_atomic(snapshot, state_path)
        loaded = load_state_with_fallback(state_path)
        assert loaded is not None
        assert loaded == snapshot, "round-trip mutated state dict"
        assert loaded["pending"] is True
        assert loaded["pending_ticket"] == pending_ticket

        # Hydrate a fresh strategy instance (simulates crash recovery: orchestrator
        # calls init() then state.update(loaded))
        s2 = Dummy(instance_path=inst_path)
        s2.init()
        s2.state.update(loaded)
        s2.start(FakeV2Handle())
        assert s2.state["pending"] is True
        assert s2.state["pending_ticket"] == pending_ticket

        # Behavior assertion: pending=True must suppress a new signal even when
        # candles_seen lines up with the signal_every_n_candles cadence. Without
        # the pending guard surviving the round-trip, this drives a duplicate
        # order on the next signal-aligned bar.
        h2 = s2.account
        placed_before = len(h2.placed_orders)
        # Advance to the next signal-aligned bar (candles_seen=3 already, so the
        # 6th candle would normally fire). Issue three more to cross the cadence.
        for i in range(3, 6):
            s2.on_candle(self._bar(minute=i))
        assert len(h2.placed_orders) == placed_before, (
            "pending=True did not survive round-trip — duplicate order submitted"
        )

    def test_open_position_state_survives_round_trip(self, tmp_path: Path) -> None:
        s, Dummy, inst_path = self._load_dummy(tmp_path)
        h = FakeV2Handle()
        s.init()
        s.start(h)

        # Drive to pending then fire FillEvent → open_ticket set
        for i in range(3):
            s.on_candle(self._bar(minute=i))
        ticket = s.state["pending_ticket"]
        s.on_position_update(
            FillEvent(
                ticket_id=ticket,
                trade_id=f"t{ticket}",
                instrument="AUDUSD",
                direction=Direction.LONG,
                lots=0.01,
                fill_price=0.65010,
                fill_time=datetime(2026, 5, 13, 9, 3, tzinfo=UTC),
                stop_price=0.65000,
                target_price=0.65020,
                risk_at_entry_usd=10.0,
                target_at_entry_usd=20.0,
                rr_at_entry=2.0,
                commission_usd=0.1,
                slippage_pips=0.0,
            )
        )
        assert s.state["open_ticket"] == ticket
        assert s.state["pending"] is False

        # Round-trip
        snapshot = s.get_state()
        state_path = inst_path / "state.json"
        save_state_atomic(snapshot, state_path)
        loaded = load_state_with_fallback(state_path)
        assert loaded == snapshot
        assert loaded["open_ticket"] == ticket

        # Hydrate fresh strategy → confirms the open_ticket trigger that
        # orchestrator.py:115 uses for the needs_reconcile flag
        s2 = Dummy(instance_path=inst_path)
        s2.init()
        s2.state.update(loaded)
        assert s2.state["open_ticket"] == ticket  # reconcile flag would fire
