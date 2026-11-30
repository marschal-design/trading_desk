"""DB schema initialization helpers.

For MVP we use SQLAlchemy `Base.metadata.create_all()` directly. Alembic
is set up in `alembic/` for future schema migrations but isn't wired
into the create flow yet — first schema bump triggers Alembic adoption.

Usage:
    from db.schema import init_all_dbs
    paths = init_all_dbs(Path("desk/state/dbs/"))
    # paths is a dict: {"platform": Path, "credentials": Path, ...}
"""

from __future__ import annotations

from pathlib import Path

# Importing the models package registers them against their Base.metadata.
# Without this import, create_all() finds no tables.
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

_DB_BASES: dict[str, type] = {
    "platform": PlatformBase,
    "credentials": CredentialsBase,
    "journals": JournalsBase,
    "logs": LogsBase,
    "analytics": AnalyticsBase,
    "cache": CacheBase,
}


def init_all_dbs(directory: Path) -> dict[str, Path]:
    """Create all 6 DBs in `directory` (created if missing). Idempotent
    — if a DB file already exists, only missing tables are created.

    Returns a mapping of DB name → file path.
    """
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    paths: dict[str, Path] = {}
    for name, base in _DB_BASES.items():
        db_path = directory / f"{name}.db"
        engine = create_engine_for_db(db_path)
        try:
            base.metadata.create_all(engine)
            paths[name] = db_path
        finally:
            engine.dispose()
    return paths


def init_single_db(directory: Path, db_name: str) -> Path:
    """Init just one DB. Useful for tests + isolated module setup."""
    if db_name not in _DB_BASES:
        raise ValueError(f"Unknown db_name: {db_name!r}; expected one of {list(_DB_BASES)}")
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    db_path = directory / f"{db_name}.db"
    engine = create_engine_for_db(db_path)
    try:
        _DB_BASES[db_name].metadata.create_all(engine)
    finally:
        engine.dispose()
    return db_path
