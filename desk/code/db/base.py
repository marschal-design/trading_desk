"""SQLAlchemy declarative Base instances + WAL helpers.

Per doctrine DATABASE.md, 6 separate databases. We use one
declarative_base per DB to keep their schemas isolated (no
accidental cross-DB foreign keys, even if same metadata host).
"""

from __future__ import annotations

import logging
from pathlib import Path

from sqlalchemy import Engine, create_engine, event, text
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.orm import DeclarativeBase
from sqlalchemy.pool import StaticPool

_log = logging.getLogger(__name__)


class PlatformBase(DeclarativeBase):
    """platform.db — module status, system_state, etc."""


class CredentialsBase(DeclarativeBase):
    """credentials.db — DPAPI-encrypted secrets + status."""


class JournalsBase(DeclarativeBase):
    """journals.db — trade entries, fills, exits."""


class LogsBase(DeclarativeBase):
    """logs.db — structured events + audit chain."""


class AnalyticsBase(DeclarativeBase):
    """analytics.db — equity curves, summaries, approved-strategy registry."""


class CacheBase(DeclarativeBase):
    """cache.db — derived/regenerable data."""


def create_engine_for_db(db_path: Path | str, *, echo: bool = False) -> Engine:
    """Create a SQLAlchemy engine for a SQLite file. WAL mode enabled
    via PRAGMA on connect.

    Pass ":memory:" for in-memory test databases. In-memory SQLite is
    connection-scoped, so we use StaticPool to share a single connection
    across threads (otherwise each thread sees an empty DB). This is
    safe because: (a) `check_same_thread=False` allows cross-thread use,
    and (b) SQLAlchemy serializes access via the pool.
    """
    in_memory = str(db_path) == ":memory:"
    url = "sqlite:///:memory:" if in_memory else f"sqlite:///{db_path}"

    engine_kwargs: dict = {"echo": echo}
    if in_memory:
        # In-memory SQLite is connection-scoped, so StaticPool shares one
        # connection across threads and check_same_thread must be off. A
        # file-backed engine keeps SQLite's own thread guard (audit L8).
        engine_kwargs["poolclass"] = StaticPool
        engine_kwargs["connect_args"] = {"check_same_thread": False}

    engine = create_engine(url, **engine_kwargs)
    enable_wal_mode(engine)
    return engine


def _literal_default(col) -> str | None:  # noqa: ANN001 — sqlalchemy Column
    """Render a column's default as a SQL literal for ADD COLUMN, or None.
    server_default (already SQL) wins; else inline a SCALAR python default
    (callables like _utc_now can't be inlined → None = added without DEFAULT)."""
    if col.server_default is not None:
        arg = getattr(col.server_default, "arg", None)
        if arg is not None:
            return str(getattr(arg, "text", arg))
    d = col.default
    if d is not None and getattr(d, "is_scalar", False):
        val = d.arg
        if isinstance(val, bool):
            return "1" if val else "0"
        if isinstance(val, (int, float)):
            return str(val)
        if isinstance(val, str):
            return "'" + val.replace("'", "''") + "'"
    return None


def ensure_columns(base: type[DeclarativeBase], engine: Engine) -> list[str]:
    """Additive schema migration — ADD COLUMN for any model column missing from an
    EXISTING table. `create_all` only adds missing TABLES, not COLUMNS; this closes that
    gap (a model gains a field, an older DB lacks it — bit us with accounts.initial_balance_usd).

    Idempotent: a matching schema is a no-op. SQLite can't ADD a NOT NULL column without a
    constant default, so columns are added NULLABLE (the ORM still applies model defaults on
    new rows; pre-existing rows get NULL). Returns the "table.column" names that were added.
    """
    insp = sa_inspect(engine)
    existing_tables = set(insp.get_table_names())
    added: list[str] = []
    for table in base.metadata.sorted_tables:
        if table.name not in existing_tables:
            continue  # create_all owns brand-new tables
        db_cols = {c["name"] for c in insp.get_columns(table.name)}
        for col in table.columns:
            if col.name in db_cols:
                continue
            coltype = col.type.compile(dialect=engine.dialect)
            ddl = f'ALTER TABLE "{table.name}" ADD COLUMN "{col.name}" {coltype}'
            default = _literal_default(col)
            if default is not None:
                ddl += f" DEFAULT {default}"
            with engine.begin() as conn:
                conn.execute(text(ddl))
            added.append(f"{table.name}.{col.name}")
            if not col.nullable and default is None:
                _log.warning(
                    "ensure_columns: added %s.%s as NULLABLE (model wants NOT NULL but "
                    "SQLite can't ADD NOT NULL without a default — backfill if needed)",
                    table.name,
                    col.name,
                )
    if added:
        _log.info("ensure_columns: added %d column(s): %s", len(added), ", ".join(added))
    return added


def enable_wal_mode(engine: Engine) -> None:
    """Set WAL journal mode + sensible pragmas on every new connection.

    WAL allows concurrent readers + one writer without blocking. Required
    for 13 winglets pounding the same DB family. Doctrine DATABASE.md.

    Note: in-memory DBs ignore journal_mode=WAL (it's a no-op there) but
    the pragma call is still safe.
    """

    @event.listens_for(engine, "connect")
    def _on_connect(dbapi_conn, _record):  # type: ignore[no-untyped-def]
        cursor = dbapi_conn.cursor()
        try:
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA synchronous=NORMAL")
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA busy_timeout=5000")
        finally:
            cursor.close()
