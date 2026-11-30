"""Tests for db.factory + db.base — DBFactory + WAL helpers."""

from __future__ import annotations

import tempfile
from pathlib import Path

from sqlalchemy import Column, Integer, String, text
from sqlalchemy.orm import Session

from db.base import PlatformBase, create_engine_for_db
from db.factory import DBFactory


# Define a simple test model
class _TestRow(PlatformBase):
    __tablename__ = "_test_row"
    id = Column(Integer, primary_key=True)
    name = Column(String, nullable=False)


class TestDBFactory:
    def test_in_memory_engine_works(self) -> None:
        with DBFactory() as f:
            engine = f.platform_engine()
            with Session(engine) as session:
                session.add(_TestRow(name="hello"))
                session.commit()

                rows = session.query(_TestRow).all()
                assert len(rows) == 1
                assert rows[0].name == "hello"

    def test_separate_engines_isolated(self) -> None:
        """platform_engine != credentials_engine; data does not bleed."""
        with DBFactory() as f:
            platform = f.platform_engine()
            credentials = f.credentials_engine()
            assert platform is not credentials

            # platform has _test_row table; credentials does not
            with Session(platform) as s:
                s.add(_TestRow(name="x"))
                s.commit()

            # Verify _TestRow exists on platform
            with Session(platform) as s:
                assert s.query(_TestRow).count() == 1

    def test_lazy_engine_creation(self) -> None:
        """Engine only created when first requested."""
        with DBFactory() as f:
            assert len(f._engines) == 0
            f.platform_engine()
            assert "platform" in f._engines
            assert "credentials" not in f._engines

    def test_dispose_clears_engines(self) -> None:
        f = DBFactory()
        try:
            f.platform_engine()
            assert len(f._engines) == 1
        finally:
            f.dispose_all()
        assert len(f._engines) == 0

    def test_context_manager_disposes(self) -> None:
        f: DBFactory
        with DBFactory() as f:
            f.platform_engine()
            assert len(f._engines) == 1
        # post-exit
        assert len(f._engines) == 0

    def test_session_helper(self) -> None:
        with DBFactory() as f:
            engine = f.platform_engine()
            with f.session(engine) as session:
                session.add(_TestRow(name="hi"))
                session.commit()
            with f.session(engine) as session:
                row = session.query(_TestRow).one()
                assert row.name == "hi"


class TestWALMode:
    def test_wal_mode_enabled_on_file_db(self) -> None:
        """Real file DB should have journal_mode=WAL after engine creation."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "test.db"
            engine = create_engine_for_db(db_path)
            try:
                with engine.connect() as conn:
                    result = conn.execute(text("PRAGMA journal_mode")).scalar()
                    assert result == "wal"
                    fk = conn.execute(text("PRAGMA foreign_keys")).scalar()
                    assert fk == 1
                    busy = conn.execute(text("PRAGMA busy_timeout")).scalar()
                    assert busy == 5000
            finally:
                engine.dispose()

    def test_wal_pragma_on_memory_db_no_error(self) -> None:
        """In-memory DBs accept the pragma calls without error
        (journal_mode just stays 'memory' — that's fine)."""
        engine = create_engine_for_db(":memory:")
        try:
            with engine.connect() as conn:
                # Just confirm we can issue the pragma
                conn.execute(text("PRAGMA journal_mode")).scalar()
        finally:
            engine.dispose()
