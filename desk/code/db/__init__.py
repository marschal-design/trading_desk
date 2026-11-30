"""SQLAlchemy + Alembic foundation for 6 SQLite databases.

Doctrine DATABASE.md: 6 separate SQLite files (platform, credentials,
journals, logs, analytics, cache), each WAL-mode for concurrent reads.

Phase 0 ships:
- Declarative Base + per-DB engine factory
- DBFactory test fixture (in-memory SQLite per test)
- Schema scaffolding (one Base per DB, models added per Phase)

Alembic migrations live in desk/code/alembic/ — generated when first
real schema needs versioning.
"""

from .base import (
    AnalyticsBase,
    CacheBase,
    CredentialsBase,
    JournalsBase,
    LogsBase,
    PlatformBase,
    create_engine_for_db,
    enable_wal_mode,
)
from .factory import DBFactory
from .schema import init_all_dbs, init_single_db

__all__ = [
    "AnalyticsBase",
    "CacheBase",
    "CredentialsBase",
    "DBFactory",
    "JournalsBase",
    "LogsBase",
    "PlatformBase",
    "create_engine_for_db",
    "enable_wal_mode",
    "init_all_dbs",
    "init_single_db",
]
