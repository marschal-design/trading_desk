"""Versioned schema evolution: stamp, apply once, never lie about the state.

The additive pass (`create_all` + `ensure_columns`) is covered by
`test_ensure_columns.py`; here the question is what a *file* remembers and what
happens to the version when a step succeeds, fails, or is re-run.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import Integer, String, text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from db.base import create_engine_for_db
from db.engines import make_prod_engines
from db.migrations import (
    BASELINE_VERSION,
    SPECS_BY_NAME,
    SchemaSpec,
    Step,
    applied_steps,
    current_version,
    ensure_schema,
)


class _Base(DeclarativeBase):
    pass


class _Widget(_Base):
    __tablename__ = "widgets"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(32), nullable=False)


def _engine(tmp_path: Path):  # noqa: ANN202 — sqlalchemy Engine
    return create_engine_for_db(tmp_path / "test.db")


def test_fresh_file_is_stamped_at_the_baseline(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    try:
        report = ensure_schema(engine, SchemaSpec("test", _Base))
        assert report.version_before == 0
        assert report.version_after == BASELINE_VERSION
        assert current_version(engine, "test") == BASELINE_VERSION
    finally:
        engine.dispose()


def test_second_boot_changes_nothing(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    try:
        ensure_schema(engine, SchemaSpec("test", _Base))
        report = ensure_schema(engine, SchemaSpec("test", _Base))
        assert report.changed is False
        assert report.version_before == report.version_after == BASELINE_VERSION
        assert applied_steps(engine) == []
    finally:
        engine.dispose()


def test_an_old_file_gains_its_missing_column_and_keeps_its_rows(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    try:
        with engine.begin() as conn:
            conn.execute(text("CREATE TABLE widgets (id INTEGER PRIMARY KEY)"))
            conn.execute(text("INSERT INTO widgets (id) VALUES (7)"))

        report = ensure_schema(engine, SchemaSpec("test", _Base))

        assert "widgets.name" in report.added_columns
        with engine.begin() as conn:
            rows = conn.execute(text("SELECT id FROM widgets")).all()
        assert rows == [(7,)]
        assert current_version(engine, "test") == BASELINE_VERSION
    finally:
        engine.dispose()


def test_a_step_runs_once_and_is_recorded(tmp_path: Path) -> None:
    def add_notes(engine) -> None:  # noqa: ANN001
        from sqlalchemy import text as sql

        with engine.begin() as conn:
            conn.execute(sql("CREATE TABLE widget_notes (id INTEGER PRIMARY KEY)"))
            conn.execute(sql("INSERT INTO widget_notes (id) VALUES (1)"))

    spec = SchemaSpec("test", _Base, steps=(Step(2, "add widget_notes", add_notes),))
    engine = _engine(tmp_path)
    try:
        first = ensure_schema(engine, spec)
        assert first.applied_steps == ["2:add widget_notes"]
        assert first.version_after == 2
        assert current_version(engine, "test") == 2
        history = applied_steps(engine)
        assert [(row["version"], row["name"]) for row in history] == [(2, "add widget_notes")]

        second = ensure_schema(engine, spec)
        assert second.changed is False
        assert current_version(engine, "test") == 2
        with engine.begin() as conn:
            count = conn.execute(text("SELECT COUNT(*) FROM widget_notes")).scalar()
        assert count == 1  # not re-applied
    finally:
        engine.dispose()


def test_a_failing_step_leaves_the_file_at_its_old_version(tmp_path: Path) -> None:
    def boom(engine) -> None:  # noqa: ANN001
        raise RuntimeError("simulated migration failure")

    spec = SchemaSpec("test", _Base, steps=(Step(2, "boom", boom),))
    engine = _engine(tmp_path)
    try:
        ensure_schema(engine, SchemaSpec("test", _Base))  # established at the baseline
        with pytest.raises(RuntimeError, match="simulated migration failure"):
            ensure_schema(engine, spec)
        assert current_version(engine, "test") == BASELINE_VERSION
        assert applied_steps(engine) == []
    finally:
        engine.dispose()


def test_steps_must_be_consecutive() -> None:
    with pytest.raises(ValueError, match="consecutive"):
        SchemaSpec("test", _Base, steps=(Step(3, "skipped version 2", lambda engine: None),))


def test_production_engines_stamp_all_six_databases(tmp_path: Path) -> None:
    engines = make_prod_engines(tmp_path)
    try:
        for name, engine in (
            ("platform", engines.platform),
            ("credentials", engines.credentials),
            ("journals", engines.journals),
            ("logs", engines.logs),
            ("analytics", engines.analytics),
            ("cache", engines.cache),
        ):
            expected = SPECS_BY_NAME[name].latest_version
            assert current_version(engine, name) == expected, name
    finally:
        engines.dispose_all()

    # A second boot on a populated root is a no-op, not a re-stamp.
    engines = make_prod_engines(tmp_path)
    try:
        assert (
            current_version(engines.platform, "platform")
            == SPECS_BY_NAME["platform"].latest_version
        )
    finally:
        engines.dispose_all()
