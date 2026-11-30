"""AccountStateProvider tests with fake AccountHandle + real analytics.db."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from db.base import AnalyticsBase, JournalsBase, create_engine_for_db
from db.models import AccountStateSnapshot, DailyAccountSummary, Trade
from modules.account_state import AccountStateProvider
from modules.strategy_harness.account_handle import (
    AccountInfo,
    Direction,
    PositionInfo,
)


class FakeHandle:
    """AccountHandle test double — caller drives info + positions."""

    def __init__(self, account_id: str = "demo1") -> None:
        self._account_id = account_id
        self._info: AccountInfo | None = None
        self._positions: list[PositionInfo] = []

    @property
    def account_id(self) -> str:
        return self._account_id

    @property
    def account_type(self) -> str:
        return "demo"

    def set_state(
        self,
        *,
        balance: float,
        equity: float,
        ts: datetime,
        positions: list[PositionInfo] | None = None,
        margin: float = 0.0,
        free_margin: float | None = None,
    ) -> None:
        self._info = AccountInfo(
            account_id=self._account_id,
            balance=balance,
            equity=equity,
            margin=margin,
            free_margin=free_margin if free_margin is not None else equity - margin,
            margin_level_pct=0.0,
            floating_pnl_usd=equity - balance,
            open_positions_count=len(positions or []),
            snapshot_time=ts,
        )
        self._positions = positions or []

    def place_order(self, order):  # noqa: ANN001 — not used in these tests
        raise NotImplementedError

    def close_position(self, ticket, reason):  # noqa: ANN001
        raise NotImplementedError

    def get_open_positions(self) -> list[PositionInfo]:
        return list(self._positions)

    def get_account_state(self) -> AccountInfo:
        assert self._info is not None, "Call set_state() first"
        return self._info


@pytest.fixture
def engines(tmp_path: Path):
    """Separate journals + analytics engines per prod-config (6d.1, MUSTDO #3).

    Returns a tuple (journals_engine, analytics_engine). Tests that need
    to insert seed Trade rows use `journals`; tests that inspect snapshot
    rows use `analytics`.
    """
    journals = create_engine_for_db(tmp_path / "journals.db")
    analytics = create_engine_for_db(tmp_path / "analytics.db")
    JournalsBase.metadata.create_all(journals)
    AnalyticsBase.metadata.create_all(analytics)
    yield journals, analytics
    journals.dispose()
    analytics.dispose()


def _make_position(
    *,
    ticket: int = 100,
    trade_id: str | None = "t1",
    direction: str = "long",
    entry_price: float = 1.0,
    current_price: float = 1.005,
    stop_price: float = 0.99,
    target_price: float = 1.02,
    lots: float = 0.1,
    unrealized: float = 5.0,
) -> PositionInfo:
    return PositionInfo(
        ticket=ticket,
        trade_id=trade_id,
        instrument="AUDUSD",
        direction=Direction.LONG if direction == "long" else Direction.SHORT,
        lots=lots,
        entry_price=entry_price,
        current_price=current_price,
        stop_price=stop_price,
        target_price=target_price,
        unrealized_pnl_usd=unrealized,
        opened_at=datetime(2026, 5, 11, 9, tzinfo=UTC),
    )


# ---------- Account-level metrics ----------


class TestAccountMetrics:
    def test_initial_snapshot_seeds_reference(self, engines) -> None:
        journals, analytics = engines
        h = FakeHandle()
        h.set_state(balance=10000.0, equity=10000.0, ts=datetime(2026, 5, 11, 9, tzinfo=UTC))
        provider = AccountStateProvider(
            account_handle=h, journals_engine=journals, analytics_engine=analytics
        )
        snap = provider.snapshot_now(trigger="boot")
        assert snap.balance == 10000.0
        assert snap.equity == 10000.0
        assert snap.peak_equity_today == 10000.0
        assert snap.peak_equity_all_time == 10000.0
        assert snap.day_start_equity == 10000.0
        assert snap.dd_today_pct == 0.0

    def test_peak_tracking_across_polls(self, engines) -> None:
        journals, analytics = engines
        h = FakeHandle()
        provider = AccountStateProvider(
            account_handle=h, journals_engine=journals, analytics_engine=analytics
        )

        base = datetime(2026, 5, 11, 10, tzinfo=UTC)
        h.set_state(balance=10000.0, equity=10000.0, ts=base)
        provider.snapshot_now()

        h.set_state(balance=10000.0, equity=10500.0, ts=base + timedelta(minutes=1))
        s2 = provider.snapshot_now()
        assert s2.peak_equity_today == 10500.0

        # Drop equity → DD should appear, peak preserved
        h.set_state(balance=10000.0, equity=10100.0, ts=base + timedelta(minutes=2))
        s3 = provider.snapshot_now()
        assert s3.peak_equity_today == 10500.0  # preserved
        assert s3.dd_today_pct == pytest.approx((10500 - 10100) / 10500 * 100)

    def test_floating_pnl_derived(self, engines) -> None:
        journals, analytics = engines
        h = FakeHandle()
        h.set_state(balance=10000.0, equity=10250.0, ts=datetime(2026, 5, 11, 9, tzinfo=UTC))
        provider = AccountStateProvider(
            account_handle=h, journals_engine=journals, analytics_engine=analytics
        )
        snap = provider.snapshot_now()
        assert snap.floating_pnl_usd == 250.0

    def test_snapshot_persists_to_db(self, engines) -> None:
        journals, analytics = engines
        h = FakeHandle()
        h.set_state(balance=10000.0, equity=10100.0, ts=datetime(2026, 5, 11, 9, tzinfo=UTC))
        provider = AccountStateProvider(
            account_handle=h, journals_engine=journals, analytics_engine=analytics
        )
        provider.snapshot_now(trigger="manual")

        with Session(analytics) as session:
            rows = session.execute(select(AccountStateSnapshot)).scalars().all()
        assert len(rows) == 1
        assert rows[0].balance == 10000.0
        assert rows[0].trigger == "manual"


# ---------- Locked-at-entry risk invariant ----------


class TestLockedRiskInvariant:
    def test_locked_risk_read_from_trades_table(self, engines) -> None:
        """If trade row exists, position uses the LOCKED risk from it,
        not a recomputed value from current SL distance.
        """
        journals, analytics = engines
        # Seed a trade with explicit locked risk
        with Session(journals) as session:
            session.add(
                Trade(
                    trade_id="t1",
                    instance_id="dummy.9999.demo1.run1",
                    account_id="demo1",
                    account_type="paper",
                    magic=9999,
                    instrument="AUDUSD",
                    direction="long",
                    entry_time=datetime(2026, 5, 11, 9, tzinfo=UTC),
                    entry_price=1.000,
                    entry_size_lots=0.1,
                    stop_price=0.990,
                    target_price=1.020,
                    risk_at_entry_usd=42.0,  # LOCKED — provider must read this
                    target_at_entry_usd=84.0,
                    rr_at_entry=2.0,
                )
            )
            session.commit()

        h = FakeHandle()
        # Position has DIFFERENT SL/entry than trade — provider must NOT recompute
        h.set_state(
            balance=10000.0,
            equity=10005.0,
            ts=datetime(2026, 5, 11, 10, tzinfo=UTC),
            positions=[
                _make_position(
                    trade_id="t1",
                    entry_price=1.000,
                    current_price=1.010,
                    stop_price=0.985,  # broker moved SL — risk would change if we recomputed
                    target_price=1.020,
                    lots=0.1,
                    unrealized=5.0,
                )
            ],
        )
        provider = AccountStateProvider(
            account_handle=h, journals_engine=journals, analytics_engine=analytics
        )
        snap = provider.snapshot_now()

        assert len(snap.open_positions) == 1
        pos = snap.open_positions[0]
        # LOCKED value used — NOT recomputed from current SL
        assert pos.risk_at_entry_usd == 42.0
        assert pos.target_at_entry_usd == 84.0
        assert pos.rr_at_entry == 2.0
        # current_r derived from locked risk + unrealized
        assert pos.current_r == pytest.approx(5.0 / 42.0)
        assert pos.is_orphan is False

    def test_orphan_position_falls_back_to_sl_distance(self, engines) -> None:
        """No trade row → orphan, best-effort risk calc + is_orphan flag."""
        journals, analytics = engines
        h = FakeHandle()
        h.set_state(
            balance=10000.0,
            equity=10000.0,
            ts=datetime(2026, 5, 11, 10, tzinfo=UTC),
            positions=[
                _make_position(
                    trade_id="nonexistent",
                    entry_price=1.0,
                    stop_price=0.99,
                    lots=1.0,
                    unrealized=0.0,
                )
            ],
        )
        provider = AccountStateProvider(
            account_handle=h, journals_engine=journals, analytics_engine=analytics
        )
        snap = provider.snapshot_now()
        pos = snap.open_positions[0]
        assert pos.is_orphan is True
        # Best-effort: |1.0 - 0.99| * 1.0 = 0.01
        assert pos.risk_at_entry_usd == pytest.approx(0.01)


# ---------- Daily rollover ----------


class TestDailyRollover:
    def test_rollover_writes_daily_summary(self, engines) -> None:
        journals, analytics = engines
        h = FakeHandle()
        provider = AccountStateProvider(
            account_handle=h, journals_engine=journals, analytics_engine=analytics
        )

        # Day 1 — establish open + peak
        day1 = datetime(2026, 5, 11, 0, 5, tzinfo=UTC)
        h.set_state(balance=10000.0, equity=10000.0, ts=day1)
        provider.snapshot_now()
        h.set_state(balance=10000.0, equity=10500.0, ts=day1 + timedelta(hours=12))
        provider.snapshot_now()
        # Drop a bit before rollover
        h.set_state(balance=10000.0, equity=10100.0, ts=day1 + timedelta(hours=23))
        provider.snapshot_now()

        # Day 2 first poll → triggers rollover
        day2 = datetime(2026, 5, 12, 0, 5, tzinfo=UTC)
        h.set_state(balance=10100.0, equity=10100.0, ts=day2)
        snap = provider.snapshot_now()

        # DailyAccountSummary row for 2026-05-11 written
        with Session(analytics) as session:
            rows = session.execute(select(DailyAccountSummary)).scalars().all()
        assert len(rows) == 1
        ds = rows[0]
        assert ds.account_id == "demo1"
        assert ds.date.isoformat() == "2026-05-11"
        assert ds.opening_balance == 10000.0

        # New day, fresh day-scoped peak
        assert snap.day_start_balance == 10100.0
        assert snap.peak_equity_today == 10100.0
        # All-time peak preserved
        assert snap.peak_equity_all_time == 10500.0


# ---------- Event-triggered snapshots ----------


class TestEventTriggers:
    def test_trade_open_event_writes_snapshot_with_trigger(self, engines) -> None:
        journals, analytics = engines
        h = FakeHandle()
        h.set_state(balance=10000.0, equity=10000.0, ts=datetime(2026, 5, 11, 9, tzinfo=UTC))
        provider = AccountStateProvider(
            account_handle=h, journals_engine=journals, analytics_engine=analytics
        )

        provider.on_trade_opened(trade_id="t99")
        with Session(analytics) as session:
            rows = session.execute(select(AccountStateSnapshot)).scalars().all()
        assert len(rows) == 1
        assert rows[0].trigger == "trade_open"

    def test_crisis_event_snapshot(self, engines) -> None:
        journals, analytics = engines
        h = FakeHandle()
        h.set_state(balance=10000.0, equity=9500.0, ts=datetime(2026, 5, 11, 9, tzinfo=UTC))
        provider = AccountStateProvider(
            account_handle=h, journals_engine=journals, analytics_engine=analytics
        )
        provider.on_crisis("kill_all")
        with Session(analytics) as session:
            row = session.execute(select(AccountStateSnapshot)).scalar_one()
        assert row.trigger == "crisis"

    def test_news_event_snapshot(self, engines) -> None:
        journals, analytics = engines
        h = FakeHandle()
        h.set_state(balance=10000.0, equity=10000.0, ts=datetime(2026, 5, 11, 9, tzinfo=UTC))
        provider = AccountStateProvider(
            account_handle=h, journals_engine=journals, analytics_engine=analytics
        )
        provider.on_news_event(instrument="AUDUSD")
        with Session(analytics) as session:
            row = session.execute(select(AccountStateSnapshot)).scalar_one()
        assert row.trigger == "news_event"


# ---------- Boot recovery ----------


class TestBootRecovery:
    def test_reference_loaded_from_latest_snapshot(self, engines) -> None:
        """Provider on second boot should restore peak / day_start from
        latest DB snapshot — not re-seed from current equity.
        """
        journals, analytics = engines
        h = FakeHandle()
        # First boot: establish 10500 peak
        h.set_state(balance=10000.0, equity=10000.0, ts=datetime(2026, 5, 11, 9, tzinfo=UTC))
        p1 = AccountStateProvider(
            account_handle=h, journals_engine=journals, analytics_engine=analytics
        )
        p1.snapshot_now()
        h.set_state(balance=10000.0, equity=10500.0, ts=datetime(2026, 5, 11, 12, tzinfo=UTC))
        p1.snapshot_now()

        # Second boot: equity has dipped to 10200
        h2 = FakeHandle()
        h2.set_state(balance=10000.0, equity=10200.0, ts=datetime(2026, 5, 11, 13, tzinfo=UTC))
        p2 = AccountStateProvider(
            account_handle=h2, journals_engine=journals, analytics_engine=analytics
        )
        p2.initialize_reference()
        snap = p2.snapshot_now()

        # Peak preserved across reboot
        assert snap.peak_equity_today == 10500.0
        assert snap.peak_equity_all_time == 10500.0
        # DD should now reflect dip from peak
        assert snap.dd_today_pct == pytest.approx((10500 - 10200) / 10500 * 100)
