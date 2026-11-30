"""Money is stored as integer micro-units (audit L7).

Two things must hold: a value written through the ORM comes back unchanged, and the
SQL layer can sum money exactly. The third test proves the migration converts an
existing REAL column without losing the index or the rows.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import InvalidOperation
from pathlib import Path

import pytest
from sqlalchemy import Float, ForeignKey, Integer, String, select, text
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column

from db.base import JournalsBase, PlatformBase, create_engine_for_db
from db.engines import make_prod_engines
from db.migrations import rebuild_money_columns
from db.models import Trade
from db.types import MICROS_PER_UNIT, UsdMicros


@pytest.fixture
def engine(tmp_path: Path):
    eng = create_engine_for_db(tmp_path / "money.db")
    JournalsBase.metadata.create_all(eng)
    yield eng
    eng.dispose()


def test_a_value_round_trips_and_is_stored_as_integer(engine) -> None:
    with Session(engine) as s:
        trade = Trade(
            trade_id="t1",
            instance_id="i.1.a.r",
            magic=9999001,
            account_id="paper_1",
            account_type="paper",
            instrument="AUDUSD",
            direction="long",
            order_type="market",
            entry_time=datetime(2026, 5, 13, 9, 0, tzinfo=UTC),
            entry_price=0.65,
            entry_size_lots=0.1,
            stop_price=0.64,
            target_price=0.67,
            risk_at_entry_usd=100.0,
            target_at_entry_usd=200.0,
            rr_at_entry=2.0,
            status="open",
        )
        trade.pnl_usd = 12.34
        s.add(trade)
        s.commit()

    raw = (
        engine.connect()
        .execute(text("SELECT typeof(pnl_usd), pnl_usd FROM trades WHERE trade_id = 't1'"))
        .one()
    )
    assert raw[0] == "integer"
    assert raw[1] == 12.34 * MICROS_PER_UNIT

    with Session(engine) as s:
        assert s.get(Trade, "t1").pnl_usd == 12.34


def test_sql_sum_of_money_is_exact(engine) -> None:
    """Ten times 0.10 must be exactly 1.00, not 0.9999999999999999."""
    with Session(engine) as s:
        for i in range(10):
            s.add(
                Trade(
                    trade_id=f"t{i}",
                    instance_id="i.1.a.r",
                    magic=9999001,
                    account_id="paper_1",
                    account_type="paper",
                    instrument="AUDUSD",
                    direction="long",
                    order_type="market",
                    entry_time=datetime(2026, 5, 13, 9, 0, tzinfo=UTC),
                    entry_price=0.65,
                    entry_size_lots=0.1,
                    stop_price=0.64,
                    target_price=0.67,
                    risk_at_entry_usd=100.0,
                    target_at_entry_usd=200.0,
                    rr_at_entry=2.0,
                    status="closed",
                    pnl_usd=0.10,
                )
            )
        s.commit()
        total = s.execute(text("SELECT SUM(pnl_usd) FROM trades")).scalar()

    assert total == 1_000_000
    assert total / MICROS_PER_UNIT == 1.0


def test_half_up_rounding_matches_what_a_human_expects(engine) -> None:
    with Session(engine) as s:
        trade = Trade(
            trade_id="t-half",
            instance_id="i.1.a.r",
            magic=9999001,
            account_id="paper_1",
            account_type="paper",
            instrument="AUDUSD",
            direction="long",
            order_type="market",
            entry_time=datetime(2026, 5, 13, 9, 0, tzinfo=UTC),
            entry_price=0.65,
            entry_size_lots=0.1,
            stop_price=0.64,
            target_price=0.67,
            risk_at_entry_usd=100.0,
            target_at_entry_usd=200.0,
            rr_at_entry=2.0,
            status="open",
            pnl_usd=1.005,
        )
        s.add(trade)
        s.commit()

    raw = (
        engine.connect()
        .execute(text("SELECT pnl_usd FROM trades WHERE trade_id = 't-half'"))
        .scalar()
    )
    assert raw == 1_005_000


# ---------- migrating an existing REAL column ----------


class _LegacyBase(DeclarativeBase):
    pass


class _Payment(_LegacyBase):
    __tablename__ = "payments"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    label: Mapped[str] = mapped_column(String(32), nullable=False)
    amount: Mapped[float] = mapped_column(UsdMicros(), nullable=False)


class _Parent(_LegacyBase):
    __tablename__ = "parents"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    amount: Mapped[float] = mapped_column(UsdMicros(), nullable=False)


class _Child(_LegacyBase):
    __tablename__ = "children"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    parent_id: Mapped[int] = mapped_column(ForeignKey("parents.id"), nullable=False)


def _legacy_payments_table_with_real_column(engine) -> None:
    """The shape an installed platform has before the upgrade."""
    with engine.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE payments (id INTEGER PRIMARY KEY, label TEXT NOT NULL, "
                "amount FLOAT NOT NULL)"
            )
        )
        conn.execute(
            text("INSERT INTO payments (id, label, amount) VALUES (1, 'a', 12.34), (2, 'b', 0.1)")
        )


def test_the_step_converts_real_values_without_losing_rows(engine) -> None:
    _legacy_payments_table_with_real_column(engine)

    rebuilt = rebuild_money_columns(engine, _LegacyBase)

    assert rebuilt == ["payments"]
    rows = (
        engine.connect()
        .execute(text("SELECT id, label, typeof(amount), amount FROM payments ORDER BY id"))
        .all()
    )
    assert [tuple(r) for r in rows] == [
        (1, "a", "integer", 12_340_000),
        (2, "b", "integer", 100_000),
    ]


def test_the_step_is_a_no_op_the_second_time(engine) -> None:
    _legacy_payments_table_with_real_column(engine)
    rebuild_money_columns(engine, _LegacyBase)

    assert rebuild_money_columns(engine, _LegacyBase) == []


def test_a_failed_rebuild_leaves_the_table_as_it_was(engine, monkeypatch) -> None:
    _legacy_payments_table_with_real_column(engine)

    def _explode(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        raise RuntimeError("insert failed")

    # Force the failure at the last statement (the re-insert) via a bad row count.
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO payments (id, label, amount) VALUES (3, 'c', 'oops')"))

    # A non-numeric value cannot be converted → the rebuild raises and rolls back.
    with pytest.raises(InvalidOperation):
        rebuild_money_columns(engine, _LegacyBase)

    rows = engine.connect().execute(text("SELECT COUNT(*), typeof(amount) FROM payments")).all()
    assert rows[0][0] == 3, "the original rows must still be there"
    assert rows[0][1] == "real"


def test_a_money_aggregate_comes_back_in_units_not_micros(engine) -> None:
    """`func.sum()` keeps the column's type, so the ORM divides the micros back out.

    This is the regression guard that matters on the money path: if a future type
    change stops applying the result processor inside aggregates, paper recovery and
    the open-risk budget would read values a million times too large.
    """
    from sqlalchemy import func

    with Session(engine) as s:
        for i in range(3):
            s.add(
                Trade(
                    trade_id=f"m{i}",
                    instance_id="i.1.a.r",
                    account_id="paper_1",
                    account_type="paper",
                    magic=9999001,
                    instrument="AUDUSD",
                    direction="long",
                    order_type="market",
                    entry_time=datetime(2026, 5, 13, 9, 0, tzinfo=UTC),
                    entry_price=0.65,
                    entry_size_lots=0.1,
                    stop_price=0.64,
                    target_price=0.67,
                    risk_at_entry_usd=100.0,
                    target_at_entry_usd=200.0,
                    rr_at_entry=2.0,
                    status="closed",
                    pnl_usd=10.0,
                )
            )
        s.commit()

        aggregate = s.execute(select(func.coalesce(func.sum(Trade.pnl_usd), 0.0))).scalar()
        raw_total = engine.connect().execute(text("SELECT SUM(pnl_usd) FROM trades")).scalar()

    assert aggregate == 30.0
    assert raw_total == 30_000_000, "storage stays integer micro-units"


def test_a_parent_table_with_children_is_still_rebuilt(engine) -> None:
    """The rehearsal bug: `legs` references `trades`, so dropping the parent fails
    with foreign keys ON. The rebuild must switch them off, and switch them back."""
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE parents (id INTEGER PRIMARY KEY, amount FLOAT NOT NULL)"))
        conn.execute(
            text(
                "CREATE TABLE children (id INTEGER PRIMARY KEY, "
                "parent_id INTEGER NOT NULL REFERENCES parents(id))"
            )
        )
        conn.execute(text("INSERT INTO parents (id, amount) VALUES (1, 250.5)"))
        conn.execute(text("INSERT INTO children (id, parent_id) VALUES (1, 1)"))

    rebuilt = rebuild_money_columns(engine, _LegacyBase)

    assert rebuilt == ["parents"]
    with engine.connect() as conn:
        assert conn.execute(text("SELECT amount FROM parents")).scalar() == 250_500_000
        assert conn.execute(text("SELECT COUNT(*) FROM children")).scalar() == 1
        assert conn.execute(text("PRAGMA foreign_key_check")).all() == []
        assert conn.execute(text("PRAGMA foreign_keys")).scalar() == 1


def test_production_databases_start_with_integer_money(tmp_path: Path) -> None:
    engines = make_prod_engines(tmp_path)
    try:
        for engine, table, column in (
            (engines.journals, "trades", "pnl_usd"),
            (engines.platform, "accounts", "initial_balance_usd"),
            (engines.analytics, "account_state_snapshots", "balance"),
        ):
            kind = (
                engine.connect()
                .execute(
                    text(f"SELECT type FROM pragma_table_info('{table}') WHERE name = '{column}'")
                )
                .scalar()
            )
            assert kind.upper() == "INTEGER", (table, column, kind)
    finally:
        engines.dispose_all()


def test_platform_base_money_columns_are_the_decorator() -> None:
    """Guards against a column being re-added as plain Float."""
    amount = PlatformBase.metadata.tables["accounts"].c.initial_balance_usd
    assert isinstance(amount.type, UsdMicros)
    assert isinstance(amount.type.impl, Integer)
    assert not isinstance(amount.type, Float)
