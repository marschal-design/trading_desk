"""Analytics query helpers — equity_curve / daily_pnl / instance_performance."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from datetime import date as date_cls
from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from db.base import AnalyticsBase, JournalsBase, create_engine_for_db
from db.models import (
    AccountStateSnapshot,
    DailyAccountSummary,
    Trade,
)
from modules.analytics import (
    account_health,
    daily_pnl,
    equity_curve,
    instance_correlations,
    instance_performance,
    instance_stats,
    open_risk_usd,
)


@pytest.fixture
def engine(tmp_path: Path):
    eng = create_engine_for_db(tmp_path / "test.db")
    AnalyticsBase.metadata.create_all(eng)
    JournalsBase.metadata.create_all(eng)
    yield eng
    eng.dispose()


def _seed_snapshot(
    session: Session,
    *,
    account_id: str,
    ts: datetime,
    equity: float,
    balance: float | None = None,
    floating: float | None = None,
    dd_today_pct: float = 0.0,
) -> None:
    bal = balance if balance is not None else equity
    flt = floating if floating is not None else (equity - bal)
    session.add(
        AccountStateSnapshot(
            account_id=account_id,
            ts_utc=ts,
            balance=bal,
            equity=equity,
            margin=0.0,
            free_margin=equity,
            margin_level_pct=0.0,
            floating_pnl_usd=flt,
            open_positions_count=0,
            open_positions_json=[],
            day_start_balance=bal,
            day_start_equity=bal,
            peak_equity_today=equity,
            peak_equity_all_time=equity,
            dd_today_pct=dd_today_pct,
            dd_total_pct=0.0,
            trigger="poll",
        )
    )


class TestEquityCurve:
    def test_empty_returns_empty(self, engine) -> None:
        out = equity_curve(engine, account_id="demo1")
        assert out == []

    def test_orders_by_ts_asc(self, engine) -> None:
        base = datetime(2026, 5, 11, 9, tzinfo=UTC)
        with Session(engine) as s:
            for i in [2, 0, 1]:
                _seed_snapshot(
                    s,
                    account_id="demo1",
                    ts=base + timedelta(minutes=i),
                    equity=10000 + i * 10,
                )
            s.commit()
        out = equity_curve(engine, account_id="demo1")
        assert [p.equity for p in out] == [10000.0, 10010.0, 10020.0]

    def test_filters_by_account(self, engine) -> None:
        base = datetime(2026, 5, 11, 9, tzinfo=UTC)
        with Session(engine) as s:
            _seed_snapshot(s, account_id="demo1", ts=base, equity=10000)
            _seed_snapshot(s, account_id="demo2", ts=base, equity=20000)
            s.commit()
        out1 = equity_curve(engine, account_id="demo1")
        out2 = equity_curve(engine, account_id="demo2")
        assert len(out1) == 1 and out1[0].equity == 10000.0
        assert len(out2) == 1 and out2[0].equity == 20000.0

    def test_time_window(self, engine) -> None:
        base = datetime(2026, 5, 11, 9, tzinfo=UTC)
        with Session(engine) as s:
            for i in range(5):
                _seed_snapshot(
                    s,
                    account_id="demo1",
                    ts=base + timedelta(hours=i),
                    equity=10000 + i * 100,
                )
            s.commit()
        out = equity_curve(
            engine,
            account_id="demo1",
            start=base + timedelta(hours=1),
            end=base + timedelta(hours=3),
        )
        assert len(out) == 3
        assert out[0].equity == 10100.0
        assert out[-1].equity == 10300.0


class TestDailyPnL:
    def test_returns_in_date_order(self, engine) -> None:
        with Session(engine) as s:
            for day in [date_cls(2026, 5, 12), date_cls(2026, 5, 10), date_cls(2026, 5, 11)]:
                s.add(
                    DailyAccountSummary(
                        account_id="demo1",
                        date=day,
                        opening_balance=10000,
                        closing_balance=10100,
                        high_water_mark=10200,
                        low_water_mark=9950,
                        max_drawdown_today_pct=2.5,
                        trades_count=3,
                        realized_pnl_usd=100,
                        total_volume_lots=0.3,
                    )
                )
            s.commit()
        out = daily_pnl(engine, account_id="demo1")
        assert [r.date for r in out] == [
            date_cls(2026, 5, 10),
            date_cls(2026, 5, 11),
            date_cls(2026, 5, 12),
        ]


class TestInstancePerformance:
    def test_no_trades_returns_zeroed(self, engine) -> None:
        out = instance_performance(engine, instance_id="nope")
        assert out.trades_count == 0
        assert out.win_rate == 0.0

    def test_aggregates_closed_trades(self, engine) -> None:
        with Session(engine) as s:
            for i, r in enumerate([1.5, -1.0, 2.0, -1.0, 0.5]):
                s.add(
                    Trade(
                        trade_id=f"t{i}",
                        instance_id="dummy.9999.demo1.run1",
                        account_id="demo1",
                        account_type="paper",
                        magic=9999,
                        instrument="AUDUSD",
                        direction="long",
                        entry_time=datetime(2026, 5, 11, 9, i, tzinfo=UTC),
                        entry_price=0.65,
                        entry_size_lots=0.1,
                        stop_price=0.649,
                        target_price=0.652,
                        risk_at_entry_usd=10.0,
                        target_at_entry_usd=20.0,
                        rr_at_entry=2.0,
                        exit_time=datetime(2026, 5, 11, 10, i, tzinfo=UTC),
                        exit_price=0.651,
                        exit_reason="tp_hit" if r > 0 else "sl_hit",
                        r_multiple=r,
                        pnl_usd=r * 10.0,
                        costs_usd=1.4,
                        status="closed",
                    )
                )
            s.commit()
        perf = instance_performance(engine, instance_id="dummy.9999.demo1.run1")
        assert perf.trades_count == 5
        assert perf.wins == 3
        assert perf.losses == 2
        assert perf.win_rate == 0.6
        assert perf.avg_r == pytest.approx((1.5 - 1.0 + 2.0 - 1.0 + 0.5) / 5)
        assert perf.best_r == 2.0
        assert perf.worst_r == -1.0

    def test_open_trades_excluded(self, engine) -> None:
        with Session(engine) as s:
            s.add(
                Trade(
                    trade_id="t1",
                    instance_id="dummy.9999.demo1.run1",
                    account_id="demo1",
                    account_type="paper",
                    magic=9999,
                    instrument="AUDUSD",
                    direction="long",
                    entry_time=datetime(2026, 5, 11, 9, tzinfo=UTC),
                    entry_price=0.65,
                    entry_size_lots=0.1,
                    stop_price=0.649,
                    target_price=0.652,
                    risk_at_entry_usd=10.0,
                    target_at_entry_usd=20.0,
                    rr_at_entry=2.0,
                    status="open",  # ← excluded
                )
            )
            s.commit()
        perf = instance_performance(engine, instance_id="dummy.9999.demo1.run1")
        assert perf.trades_count == 0


class TestInstanceStats:
    def _add(
        self,
        s: Session,
        *,
        tid: str,
        instance_id: str,
        account_type: str,
        r: float | None,
        entry: datetime,
        exit_: datetime | None,
        status: str = "closed",
    ) -> None:
        s.add(
            Trade(
                trade_id=tid,
                instance_id=instance_id,
                account_id=instance_id.split(".")[2],
                account_type=account_type,
                magic=int(instance_id.split(".")[1]),
                instrument="BTCUSD",
                direction="long",
                entry_time=entry,
                entry_price=67000.0,
                entry_size_lots=0.1,
                stop_price=66800.0,
                target_price=67400.0,
                risk_at_entry_usd=10.0,
                target_at_entry_usd=20.0,
                rr_at_entry=2.0,
                exit_time=exit_,
                exit_price=67400.0 if (r or 0) > 0 else 66800.0,
                exit_reason="tp_hit" if (r or 0) > 0 else "sl_hit",
                r_multiple=r,
                pnl_usd=(r or 0.0) * 10.0,
                costs_usd=1.4,
                status=status,
            )
        )

    def test_empty_returns_empty(self, engine) -> None:
        assert instance_stats(engine, account_type="paper") == []

    def test_buckets_per_instance_and_filters_account_type(self, engine) -> None:
        base = datetime(2026, 5, 11, 9, tzinfo=UTC)
        with Session(engine) as s:
            # instance A (paper): 2 wins 1 loss
            self._add(
                s,
                tid="a1",
                instance_id="v2-btc.18011.demo5.V11",
                account_type="paper",
                r=1.5,
                entry=base,
                exit_=base + timedelta(hours=1),
            )
            self._add(
                s,
                tid="a2",
                instance_id="v2-btc.18011.demo5.V11",
                account_type="paper",
                r=-1.0,
                entry=base + timedelta(minutes=5),
                exit_=base + timedelta(hours=2),
            )
            self._add(
                s,
                tid="a3",
                instance_id="v2-btc.18011.demo5.V11",
                account_type="paper",
                r=2.0,
                entry=base + timedelta(minutes=10),
                exit_=base + timedelta(hours=3),
            )
            # instance B (paper): single trade
            self._add(
                s,
                tid="b1",
                instance_id="v2-eth.18021.demo5.B5",
                account_type="paper",
                r=0.5,
                entry=base,
                exit_=base + timedelta(hours=1),
            )
            # instance C (demo): excluded from paper query
            self._add(
                s,
                tid="c1",
                instance_id="v2-btc.18011.demo6.V11",
                account_type="demo",
                r=1.0,
                entry=base,
                exit_=base + timedelta(hours=1),
            )
            s.commit()

        rows = instance_stats(engine, account_type="paper")
        assert [r.instance_id for r in rows] == [
            "v2-btc.18011.demo5.V11",
            "v2-eth.18021.demo5.B5",
        ]
        a = rows[0]
        assert a.strategy_id == "v2-btc"
        assert a.account_id == "demo5"
        assert a.account_type == "paper"
        assert a.trade_count == 3
        assert a.wins == 2 and a.losses == 1
        assert a.win_rate == pytest.approx(2 / 3)
        assert a.cum_r == pytest.approx(2.5)
        assert a.avg_r == pytest.approx(2.5 / 3)
        assert a.best_r == 2.0 and a.worst_r == -1.0
        # cum-R curve 1.5 -> 0.5 -> 2.5: peak 1.5 then -1.0 trough = max DD 1.0R.
        assert a.max_drawdown_r == pytest.approx(1.0)
        # SQLite round-trips datetimes tz-naive; the wall value is what matters.
        assert a.first_trade_time.replace(tzinfo=UTC) == base
        assert a.last_trade_time.replace(tzinfo=UTC) == base + timedelta(hours=3)

        demo = instance_stats(engine, account_type="demo")
        assert [r.instance_id for r in demo] == ["v2-btc.18011.demo6.V11"]

    def test_open_excluded_by_default(self, engine) -> None:
        base = datetime(2026, 5, 11, 9, tzinfo=UTC)
        with Session(engine) as s:
            self._add(
                s,
                tid="o1",
                instance_id="v2-btc.18011.demo5.V11",
                account_type="paper",
                r=None,
                entry=base,
                exit_=None,
                status="open",
            )
            s.commit()
        assert instance_stats(engine, account_type="paper") == []
        opened = instance_stats(engine, account_type="paper", include_open=True)
        assert len(opened) == 1 and opened[0].trade_count == 1


class TestInstanceCorrelations:
    def _add(self, s: Session, *, tid: str, iid: str, r: float, day: int) -> None:
        base = datetime(2026, 5, 1, tzinfo=UTC)
        s.add(
            Trade(
                trade_id=tid,
                instance_id=iid,
                account_id=iid.split(".")[2],
                account_type="paper",
                magic=int(iid.split(".")[1]),
                instrument="BTCUSD",
                direction="long",
                entry_time=base + timedelta(days=day),
                entry_price=1.0,
                entry_size_lots=0.1,
                stop_price=0.99,
                target_price=1.02,
                risk_at_entry_usd=10.0,
                target_at_entry_usd=20.0,
                rr_at_entry=2.0,
                exit_time=base + timedelta(days=day, hours=2),
                exit_price=1.01,
                exit_reason="tp_hit" if r > 0 else "sl_hit",
                r_multiple=r,
                pnl_usd=r * 10.0,
                status="closed",
            )
        )

    def test_high_positive_correlation(self, engine) -> None:
        a = "v2-btc.18011.demo5.A"
        b = "v2-btc.18011.demo5.B"
        rs_a = [1.0, -1.0, 2.0, -2.0, 1.5, -1.5]
        with Session(engine) as s:
            for d, r in enumerate(rs_a):
                self._add(s, tid=f"a{d}", iid=a, r=r, day=d)
                self._add(s, tid=f"b{d}", iid=b, r=2 * r, day=d)  # B = 2*A → corr +1
            s.commit()
        out = instance_correlations(engine, account_type="paper", min_overlap=5)
        assert len(out) == 1
        assert out[0].tier == "high"
        assert out[0].corr == pytest.approx(1.0)
        assert out[0].n_overlap == 6

    def test_below_min_overlap_omitted(self, engine) -> None:
        a = "v2-btc.18011.demo5.A"
        b = "v2-btc.18011.demo5.B"
        with Session(engine) as s:
            for d, r in enumerate([1.0, -1.0, 2.0]):  # only 3 common days
                self._add(s, tid=f"a{d}", iid=a, r=r, day=d)
                self._add(s, tid=f"b{d}", iid=b, r=r, day=d)
            s.commit()
        assert instance_correlations(engine, account_type="paper", min_overlap=5) == []


class TestAccountHealth:
    def test_empty_returns_none(self, engine) -> None:
        assert account_health(engine, account_id="demo1") is None

    def test_returns_latest_snapshot(self, engine) -> None:
        base = datetime(2026, 6, 4, 9, tzinfo=UTC)
        with Session(engine) as s:
            _seed_snapshot(s, account_id="demo1", ts=base, equity=100_000)
            _seed_snapshot(
                s,
                account_id="demo1",
                ts=base + timedelta(minutes=5),
                equity=98_500,
                dd_today_pct=1.5,
            )
            _seed_snapshot(s, account_id="demo2", ts=base, equity=50_000)
            s.commit()
        h = account_health(engine, account_id="demo1")
        assert h is not None
        assert h.equity == 98_500.0  # latest by ts
        assert h.dd_today_pct == 1.5
        # SQLite round-trips datetimes tz-naive; the wall value is what matters.
        assert h.ts_utc.replace(tzinfo=UTC) == base + timedelta(minutes=5)


class TestOpenRisk:
    def _add_trade(
        self, s: Session, *, trade_id: str, account_id: str, risk: float, status: str
    ) -> None:
        s.add(
            Trade(
                trade_id=trade_id,
                instance_id=f"dummy.9999.{account_id}.run1",
                account_id=account_id,
                account_type="demo",
                magic=9999,
                instrument="BTCUSD",
                direction="long",
                entry_time=datetime(2026, 6, 4, 9, tzinfo=UTC),
                entry_price=67000.0,
                entry_size_lots=0.1,
                stop_price=66800.0,
                target_price=67400.0,
                risk_at_entry_usd=risk,
                target_at_entry_usd=risk * 2,
                rr_at_entry=2.0,
                status=status,
            )
        )

    def test_no_open_trades_returns_zero(self, engine) -> None:
        assert open_risk_usd(engine, account_id="demo1") == 0.0

    def test_sums_open_excludes_closed_and_other_accounts(self, engine) -> None:
        with Session(engine) as s:
            self._add_trade(s, trade_id="o1", account_id="demo1", risk=250.0, status="open")
            self._add_trade(s, trade_id="o2", account_id="demo1", risk=250.0, status="open")
            self._add_trade(s, trade_id="c1", account_id="demo1", risk=999.0, status="closed")
            self._add_trade(s, trade_id="x1", account_id="demo2", risk=500.0, status="open")
            s.commit()
        assert open_risk_usd(engine, account_id="demo1") == 500.0
        assert open_risk_usd(engine, account_id="demo2") == 500.0
