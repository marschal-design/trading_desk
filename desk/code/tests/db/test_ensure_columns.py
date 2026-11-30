"""ensure_columns — additive boot-time schema migration (V1 C1).

create_all adds missing TABLES, not COLUMNS. ensure_columns closes that gap: when a
model gains a field but an existing DB lacks it, the column is ALTER-added. Idempotent.
"""

from __future__ import annotations

from pathlib import Path

from sqlalchemy import Float, Integer, String, inspect, text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from db.base import create_engine_for_db, ensure_columns


class _Base(DeclarativeBase):
    pass


class _Widget(_Base):
    __tablename__ = "widgets"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(32), nullable=False)
    # These two are "new" columns an older DB won't have:
    price: Mapped[float | None] = mapped_column(Float, nullable=True)
    qty: Mapped[int] = mapped_column(Integer, nullable=False, default=7)


def _old_table(engine) -> None:
    """Simulate an older DB: the table exists but only with id + name."""
    with engine.begin() as c:
        c.execute(text("CREATE TABLE widgets (id INTEGER PRIMARY KEY, name VARCHAR(32))"))


def test_adds_missing_columns(tmp_path: Path) -> None:
    eng = create_engine_for_db(tmp_path / "t.db")
    try:
        _old_table(eng)
        before = {c["name"] for c in inspect(eng).get_columns("widgets")}
        assert before == {"id", "name"}

        added = ensure_columns(_Base, eng)
        assert set(added) == {"widgets.price", "widgets.qty"}
        after = {c["name"] for c in inspect(eng).get_columns("widgets")}
        assert after == {"id", "name", "price", "qty"}
    finally:
        eng.dispose()


def test_scalar_default_rendered(tmp_path: Path) -> None:
    """A scalar python default (qty=7) is inlined as a SQL DEFAULT so existing rows get it."""
    eng = create_engine_for_db(tmp_path / "t.db")
    try:
        _old_table(eng)
        with eng.begin() as c:
            c.execute(text("INSERT INTO widgets (id, name) VALUES (1, 'a')"))
        ensure_columns(_Base, eng)
        with eng.connect() as c:
            qty = c.execute(text("SELECT qty FROM widgets WHERE id=1")).scalar_one()
        assert qty == 7  # DEFAULT applied to the pre-existing row
    finally:
        eng.dispose()


def test_idempotent_noop_when_current(tmp_path: Path) -> None:
    eng = create_engine_for_db(tmp_path / "t.db")
    try:
        _Base.metadata.create_all(eng)  # full current schema
        assert ensure_columns(_Base, eng) == []  # nothing to add
        assert ensure_columns(_Base, eng) == []  # still nothing on a 2nd run
    finally:
        eng.dispose()


def test_skips_unknown_tables(tmp_path: Path) -> None:
    """A brand-new table (not yet created) is left to create_all — ensure_columns skips it."""
    eng = create_engine_for_db(tmp_path / "t.db")
    try:
        # No table created at all → ensure_columns finds nothing existing to alter.
        assert ensure_columns(_Base, eng) == []
    finally:
        eng.dispose()
