"""Tests for PaperAccountStateSource (Phase 9.C).

Pure aggregation + reference/DD tracking, plus the gate-contract proof: a paper
snapshot lets the real PropDemoManager ALLOW an open, and a DD-breach snapshot
makes it REJECT — closing gap A (paper + compliance gate collide).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime

from modules.paper_trader.account_state_source import PaperAccountStateSource


@dataclass
class _FakeInstance:
    """Minimal stand-in for paper_trader._InstanceState (only fields the source reads)."""

    instance_id: str
    account_id: str
    balance: float
    equity: float
    magic: int = 1
    open_positions: dict = field(default_factory=dict)


def _insts(*items: _FakeInstance) -> dict[str, _FakeInstance]:
    return {i.instance_id: i for i in items}


T0 = datetime(2026, 1, 5, 10, 0, tzinfo=UTC)


class TestAggregation:
    def test_single_instance_snapshot(self) -> None:
        src = PaperAccountStateSource()
        insts = _insts(_FakeInstance("s.1.acc5.run1", "acc5", balance=10_000.0, equity=10_050.0))
        snap = src.build_snapshot("acc5", insts, T0)
        assert snap is not None
        assert snap["account_id"] == "acc5"
        assert snap["balance"] == 10_000.0
        assert snap["equity"] == 10_050.0
        assert snap["floating_pnl_usd"] == 50.0
        assert snap["ts_utc"] == T0.isoformat()

    def test_equity_summed_over_instances_on_account(self) -> None:
        src = PaperAccountStateSource()
        insts = _insts(
            _FakeInstance("s.1.acc5.a", "acc5", balance=10_000.0, equity=10_100.0),
            _FakeInstance("s.2.acc5.b", "acc5", balance=10_000.0, equity=9_900.0),
            _FakeInstance("s.3.acc6.c", "acc6", balance=10_000.0, equity=10_000.0),
        )
        snap = src.build_snapshot("acc5", insts, T0)
        assert snap["balance"] == 20_000.0
        assert snap["equity"] == 20_000.0  # 10100 + 9900
        # acc6 not mixed in
        snap6 = src.build_snapshot("acc6", insts, T0)
        assert snap6["equity"] == 10_000.0

    def test_no_instances_returns_none(self) -> None:
        src = PaperAccountStateSource()
        assert src.build_snapshot("ghost", _insts(), T0) is None

    def test_account_ids_for(self) -> None:
        src = PaperAccountStateSource()
        insts = _insts(
            _FakeInstance("s.1.acc5.a", "acc5", 1.0, 1.0),
            _FakeInstance("s.2.acc6.b", "acc6", 1.0, 1.0),
        )
        assert src.account_ids_for(insts) == {"acc5", "acc6"}


class TestDrawdown:
    def test_no_drawdown_when_equity_at_peak(self) -> None:
        src = PaperAccountStateSource()
        insts = _insts(_FakeInstance("s.1.acc5.a", "acc5", 10_000.0, 10_000.0))
        snap = src.build_snapshot("acc5", insts, T0)
        assert snap["dd_today_pct"] == 0.0
        assert snap["dd_total_pct"] == 0.0

    def test_drawdown_grows_after_peak(self) -> None:
        src = PaperAccountStateSource()
        # first poll: equity 10_000 sets the peak
        src.build_snapshot(
            "acc5", _insts(_FakeInstance("s.1.acc5.a", "acc5", 10_000.0, 10_000.0)), T0
        )
        # second poll: equity dropped to 9_500 → 5% DD from peak
        snap = src.build_snapshot(
            "acc5",
            _insts(_FakeInstance("s.1.acc5.a", "acc5", 10_000.0, 9_500.0)),
            T0.replace(minute=1),
        )
        assert abs(snap["dd_today_pct"] - 5.0) < 1e-9
        assert abs(snap["dd_total_pct"] - 5.0) < 1e-9


class TestGateContract:
    """Gap A: the snapshot must satisfy the real PropDemoManager."""

    def _manager(self):
        from modules.prop_demo_manager.manager import PropDemoManager
        from modules.prop_demo_manager.rules import ComplianceRules

        cache: dict = {}

        rules = ComplianceRules(
            name="test",
            max_daily_dd_pct=5.0,
            safety_margin_daily_dd_pct=4.5,
            max_total_dd_pct=10.0,
            safety_margin_total_dd_pct=9.5,
            weekend_close_required=False,
            min_account_balance_usd=100.0,
        )
        mgr = PropDemoManager(
            rules=rules,
            restriction_checker=None,
            state_lookup=lambda aid: cache.get(aid),
            crisis_check=lambda: False,
            stale_snapshot_seconds=60.0,
        )
        return mgr, cache

    def _rehydrate(self, snap: dict):
        # Mirror PropDemoManagerWinglet._handle_account_state minimal path
        from modules.account_state.models import AccountSnapshot

        return AccountSnapshot(
            account_id=snap["account_id"],
            ts_utc=datetime.fromisoformat(snap["ts_utc"]),
            balance=snap["balance"],
            equity=snap["equity"],
            margin=0.0,
            free_margin=snap["free_margin"],
            margin_level_pct=0.0,
            floating_pnl_usd=snap["floating_pnl_usd"],
            day_start_balance=snap["day_start_balance"],
            day_start_equity=snap["day_start_equity"],
            peak_equity_today=snap["peak_equity_today"],
            peak_equity_all_time=snap["peak_equity_all_time"],
            dd_today_pct=snap["dd_today_pct"],
            dd_total_pct=snap["dd_total_pct"],
            trigger=snap["trigger"],
        )

    def test_healthy_snapshot_allows_open(self) -> None:
        from modules.prop_demo_manager.manager import ActionType, TradeActionRequest

        src = PaperAccountStateSource()
        snap = src.build_snapshot(
            "acc5", _insts(_FakeInstance("s.1.acc5.a", "acc5", 10_000.0, 10_000.0)), T0
        )
        mgr, cache = self._manager()
        cache["acc5"] = self._rehydrate(snap)
        decision = mgr.is_action_allowed(
            TradeActionRequest(
                action=ActionType.OPEN_TRADE,
                account_id="acc5",
                instrument="BTCUSD",
                when=T0,
                direction="long",
                lots=0.1,
            )
        )
        assert decision.allowed is True
        assert decision.reason == "ok"  # NOT account_state_missing

    def test_dd_breach_snapshot_rejects_open(self) -> None:
        from modules.prop_demo_manager.manager import ActionType, TradeActionRequest

        src = PaperAccountStateSource()
        # peak at 10_000, then crater to 9_400 → 6% > 4.5% daily safety margin
        src.build_snapshot(
            "acc5", _insts(_FakeInstance("s.1.acc5.a", "acc5", 10_000.0, 10_000.0)), T0
        )
        snap = src.build_snapshot(
            "acc5",
            _insts(_FakeInstance("s.1.acc5.a", "acc5", 10_000.0, 9_400.0)),
            T0.replace(minute=1),
        )
        mgr, cache = self._manager()
        cache["acc5"] = self._rehydrate(snap)
        decision = mgr.is_action_allowed(
            TradeActionRequest(
                action=ActionType.OPEN_TRADE,
                account_id="acc5",
                instrument="BTCUSD",
                when=T0.replace(minute=1),
                direction="long",
                lots=0.1,
            )
        )
        assert decision.allowed is False
        assert decision.reason == "dd_daily_breach"
