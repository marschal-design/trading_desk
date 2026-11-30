"""DBFactory test fixture. Provides isolated in-memory SQLite engines per test.

Usage in tests:

    from db.factory import DBFactory

    def test_something():
        with DBFactory() as factory:
            engine = factory.platform_engine()
            # ... use engine; it's torn down at scope exit

Or with pytest:

    @pytest.fixture
    def db_factory():
        with DBFactory() as f:
            yield f
"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from typing import Self

from sqlalchemy import Engine
from sqlalchemy.orm import DeclarativeBase, Session

# Importing models registers them against their Base.metadata so that
# create_all() in the factory creates the tables.
from . import models as _models  # noqa: F401
from .base import (
    AnalyticsBase,
    CacheBase,
    CredentialsBase,
    JournalsBase,
    LogsBase,
    PlatformBase,
    create_engine_for_db,
)


class DBFactory(contextlib.AbstractContextManager["DBFactory"]):
    """Per-test database factory. All engines disposed on scope exit."""

    def __init__(self) -> None:
        self._engines: dict[str, Engine] = {}

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc_info: object) -> None:  # type: ignore[override]
        self.dispose_all()

    # Per-DB factories
    def platform_engine(self) -> Engine:
        return self._lazy_engine("platform", PlatformBase)

    def credentials_engine(self) -> Engine:
        return self._lazy_engine("credentials", CredentialsBase)

    def journals_engine(self) -> Engine:
        return self._lazy_engine("journals", JournalsBase)

    def logs_engine(self) -> Engine:
        return self._lazy_engine("logs", LogsBase)

    def analytics_engine(self) -> Engine:
        return self._lazy_engine("analytics", AnalyticsBase)

    def cache_engine(self) -> Engine:
        return self._lazy_engine("cache", CacheBase)

    @contextlib.contextmanager
    def session(self, engine: Engine) -> Iterator[Session]:
        with Session(engine) as s:
            yield s

    def dispose_all(self) -> None:
        for engine in self._engines.values():
            engine.dispose()
        self._engines.clear()

    def _lazy_engine(self, name: str, base: type[DeclarativeBase]) -> Engine:
        if name not in self._engines:
            engine = create_engine_for_db(":memory:")
            base.metadata.create_all(engine)
            self._engines[name] = engine
        return self._engines[name]
