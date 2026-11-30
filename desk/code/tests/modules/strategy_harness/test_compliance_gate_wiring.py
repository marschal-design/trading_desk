"""Tests for SEC1 audit fix — FTMO compliance gate wired into spawn flow.

Validates that `OrchestratorWinglet._build_compliance_gate_check` correctly
adapts an OrderRequest into a TradeActionRequest, calls
`PropDemoManager.is_action_allowed`, and translates the AllowedDecision
back into a GateDecision for BusAccountHandle.

Without this wire, spawned strategies operate WITHOUT weekend/news/DD/
crisis enforcement — see PHASE7_AUDIT_FINDINGS.md SEC1.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from modules.account_state.models import AccountSnapshot
from modules.paper_trader import load_default_costs
from modules.prop_demo_manager.manager import PropDemoManager
from modules.prop_demo_manager.rules import ComplianceRules
from modules.strategy_harness import Direction, OrderRequest, TemplateLoader
from modules.strategy_harness.bus_account_handle import GateDecision
from modules.strategy_harness.winglet import OrchestratorWinglet, SpawnConfig

REPO_ROOT = Path(__file__).resolve().parents[5]
DEFAULT_COSTS_PATH = REPO_ROOT / "desk" / "paper" / "default_costs.json"


def _healthy_snapshot(account_id: str = "paper_demo1") -> AccountSnapshot:
    """A snapshot that passes all DD/balance checks."""
    return AccountSnapshot(
        account_id=account_id,
        ts_utc=datetime.now(tz=UTC),
        balance=100_000.0,
        equity=100_000.0,
        margin=0.0,
        free_margin=100_000.0,
        margin_level_pct=0.0,
        floating_pnl_usd=0.0,
        open_positions=[],
        day_start_balance=100_000.0,
        day_start_equity=100_000.0,
        peak_equity_today=100_000.0,
        peak_equity_all_time=100_000.0,
        dd_today_pct=0.0,
        dd_total_pct=0.0,
    )


def _build_manager(
    *,
    snapshot: AccountSnapshot | None = None,
    crisis_active: bool = False,
    weekend_close_required: bool = False,
) -> PropDemoManager:
    rules = ComplianceRules(
        name="ftmo_test",
        max_daily_dd_pct=5.0,
        max_total_dd_pct=10.0,
        safety_margin_daily_dd_pct=4.5,
        safety_margin_total_dd_pct=9.0,
        weekend_close_required=weekend_close_required,
        weekend_close_weekdays=[5, 6],
        min_account_balance_usd=1_000.0,
    )
    snap = snapshot or _healthy_snapshot()
    return PropDemoManager(
        rules=rules,
        restriction_checker=None,  # no news restriction in these tests
        state_lookup=lambda acct_id: snap if acct_id == snap.account_id else None,
        crisis_check=lambda: crisis_active,
    )


def _spawn_config(manager: PropDemoManager | None) -> SpawnConfig:
    """Minimal SpawnConfig — we only exercise the gate-wire path."""
    return SpawnConfig(
        template_loader=TemplateLoader(),
        template_dirs={},
        instance_root=Path("/tmp"),
        platform_engine=None,  # type: ignore[arg-type] — unused by gate path
        journals_engine=None,  # type: ignore[arg-type] — unused by gate path
        cost_model=load_default_costs(DEFAULT_COSTS_PATH),
        prop_demo_manager=manager,
    )


def _order(*, direction: Direction = Direction.LONG) -> OrderRequest:
    return OrderRequest(
        instrument="SOLUSD",
        direction=direction,
        lots=0.5,
        stop_price=148.0,
        target_price=155.0,
    )


# ---------- Gate ABSENT (no PropDemoManager) ----------


class TestGateAbsent:
    def test_returns_none_when_spawn_config_has_no_manager(self) -> None:
        wg = OrchestratorWinglet(
            bus_url="ws://127.0.0.1:0",
            spawn_config=_spawn_config(manager=None),
        )
        result = wg._build_compliance_gate_check("paper_demo1")
        assert result is None

    def test_returns_none_when_spawn_config_is_none(self) -> None:
        wg = OrchestratorWinglet(bus_url="ws://127.0.0.1:0", spawn_config=None)
        result = wg._build_compliance_gate_check("paper_demo1")
        assert result is None


# ---------- Gate PRESENT — happy path ----------


class TestGateAllowsHealthyOrder:
    def test_healthy_account_allows_open(self) -> None:
        manager = _build_manager()
        wg = OrchestratorWinglet(
            bus_url="ws://127.0.0.1:0",
            spawn_config=_spawn_config(manager=manager),
        )
        gate = wg._build_compliance_gate_check("paper_demo1")
        assert gate is not None

        decision = gate(_order())
        assert isinstance(decision, GateDecision)
        assert decision.allowed is True
        assert decision.reason == "ok"


# ---------- Gate PRESENT — blocking paths ----------


class TestGateBlocksOnCompliance:
    def test_crisis_lock_blocks(self) -> None:
        manager = _build_manager(crisis_active=True)
        wg = OrchestratorWinglet(
            bus_url="ws://127.0.0.1:0",
            spawn_config=_spawn_config(manager=manager),
        )
        gate = wg._build_compliance_gate_check("paper_demo1")

        decision = gate(_order())
        assert decision.allowed is False
        assert decision.reason == "crisis_locked"

    def test_dd_breach_blocks(self) -> None:
        # Snapshot at +5% daily DD vs 4.5% threshold
        h = _healthy_snapshot()
        breach_snap = AccountSnapshot(
            account_id=h.account_id,
            ts_utc=h.ts_utc,
            balance=h.balance,
            equity=h.equity,
            margin=h.margin,
            free_margin=h.free_margin,
            margin_level_pct=h.margin_level_pct,
            floating_pnl_usd=h.floating_pnl_usd,
            open_positions=h.open_positions,
            day_start_balance=h.day_start_balance,
            day_start_equity=h.day_start_equity,
            peak_equity_today=h.peak_equity_today,
            peak_equity_all_time=h.peak_equity_all_time,
            dd_today_pct=5.0,  # breach
            dd_total_pct=h.dd_total_pct,
        )
        manager = _build_manager(snapshot=breach_snap)
        wg = OrchestratorWinglet(
            bus_url="ws://127.0.0.1:0",
            spawn_config=_spawn_config(manager=manager),
        )
        gate = wg._build_compliance_gate_check("paper_demo1")

        decision = gate(_order())
        assert decision.allowed is False
        assert decision.reason == "dd_daily_breach"

    def test_unknown_account_blocks(self) -> None:
        """If state_lookup returns None for an account_id, gate must block."""
        manager = _build_manager()
        wg = OrchestratorWinglet(
            bus_url="ws://127.0.0.1:0",
            spawn_config=_spawn_config(manager=manager),
        )
        # Wire the gate against an account_id the manager doesn't know about
        gate = wg._build_compliance_gate_check("totally_unknown_account")

        decision = gate(_order())
        assert decision.allowed is False
        assert decision.reason == "account_state_missing"


# ---------- Phase 9.D: gate clock (replay bar-time vs wall-clock) ----------


def _bar(symbol: str, when: datetime):
    from modules.candle_importer.models import Bar, Timeframe

    return Bar(
        symbol=symbol,
        timeframe=Timeframe.H1,
        open_time_utc=when,
        open=150.0,
        high=151.0,
        low=149.0,
        close=150.5,
        volume=100.0,
        source="test",
    )


class TestGateClock:
    def test_clock_falls_back_to_wallclock_before_any_bar(self) -> None:
        wg = OrchestratorWinglet(
            bus_url="ws://127.0.0.1:0", spawn_config=_spawn_config(manager=_build_manager())
        )
        # No bar seen yet → _gate_clock returns ~now (a 2026 timestamp, tz-aware)
        clock = wg._gate_clock("SOLUSD")
        assert clock.tzinfo is not None
        assert clock.year >= 2026

    def test_clock_uses_latest_bar_time_per_instrument(self) -> None:
        wg = OrchestratorWinglet(
            bus_url="ws://127.0.0.1:0", spawn_config=_spawn_config(manager=_build_manager())
        )
        bar_time = datetime(2024, 3, 14, 13, 0, tzinfo=UTC)  # a Thursday
        wg._latest_bar_time["SOLUSD"] = bar_time
        assert wg._gate_clock("SOLUSD") == bar_time
        # other instruments still fall back to wall-clock
        assert wg._gate_clock("BTCUSD").year >= 2026

    def test_gate_rejects_weekend_on_bar_time_not_today(self) -> None:
        """A Saturday 2024 bar must trip weekend_closed via BAR time — even though
        'today' (wall-clock) is a weekday. Proves the gate reads the replay clock.
        """
        manager = _build_manager(weekend_close_required=True)
        wg = OrchestratorWinglet(
            bus_url="ws://127.0.0.1:0", spawn_config=_spawn_config(manager=manager)
        )
        gate = wg._build_compliance_gate_check("paper_demo1")
        # 2024-03-16 is a Saturday (weekday()==5)
        sat = datetime(2024, 3, 16, 12, 0, tzinfo=UTC)
        assert sat.weekday() == 5
        wg._latest_bar_time["SOLUSD"] = sat

        decision = gate(_order())
        assert decision.allowed is False
        assert decision.reason == "weekend_closed"

    def test_gate_allows_weekday_bar_under_weekend_rule(self) -> None:
        manager = _build_manager(weekend_close_required=True)
        wg = OrchestratorWinglet(
            bus_url="ws://127.0.0.1:0", spawn_config=_spawn_config(manager=manager)
        )
        gate = wg._build_compliance_gate_check("paper_demo1")
        # 2024-03-14 is a Thursday
        wg._latest_bar_time["SOLUSD"] = datetime(2024, 3, 14, 12, 0, tzinfo=UTC)

        decision = gate(_order())
        assert decision.allowed is True
        assert decision.reason == "ok"


# ---------- Gate signature compatibility ----------


class TestGateAdapterShape:
    def test_returns_gate_decision_type(self) -> None:
        """Whatever path the gate takes, the return MUST be GateDecision —
        BusAccountHandle.place_order checks `.allowed` and `.reason`."""
        manager = _build_manager()
        wg = OrchestratorWinglet(
            bus_url="ws://127.0.0.1:0",
            spawn_config=_spawn_config(manager=manager),
        )
        gate = wg._build_compliance_gate_check("paper_demo1")

        decision = gate(_order(direction=Direction.SHORT))
        assert isinstance(decision, GateDecision)
        assert hasattr(decision, "allowed")
        assert hasattr(decision, "reason")
        assert hasattr(decision, "detail")
