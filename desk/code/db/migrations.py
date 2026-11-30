"""Versioned, forward-only schema evolution for the six SQLite databases.

What already existed: `create_all` adds missing *tables*, `ensure_columns` adds
missing *columns*. Both are additive repair and both are idempotent — but neither
records anything, so a database has no memory of what it has been through, and
nothing covers a rename, a type change, a drop, an index change or a data backfill.

This module adds that missing layer without throwing the working one away:

  baseline (version 1)  = whatever `create_all` + `ensure_columns` produce today
  step (version n → n+1) = one named, ordered, transactional change

Boot order per database: `create_all` → `ensure_columns` → pending steps → stamp.
The additive pass runs first on purpose: a step that backfills a newly added column
needs that column to exist, and `ensure_columns` is the cheapest way to be sure the
model and the file agree before a step touches real data.

Two tables, both owned by this module (never by a model, so they cannot drift):

  schema_version     one row: which version this file is at, and when it got there
  schema_migrations  one row per applied step: the audit trail of an upgrade

The version only moves after its step committed, and a step that raises leaves the
file untouched (SQLite DDL is transactional). A failed upgrade can therefore be
retried instead of leaving a half-migrated install.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from sqlalchemy import Engine, Integer, inspect, text
from sqlalchemy.exc import SQLAlchemyError

from .base import (
    AnalyticsBase,
    CacheBase,
    CredentialsBase,
    JournalsBase,
    LogsBase,
    PlatformBase,
    ensure_columns,
)

_log = logging.getLogger(__name__)

BASELINE_VERSION = 1
VERSION_TABLE = "schema_version"
HISTORY_TABLE = "schema_migrations"

# A step receives the engine so it can use either DDL or the ORM; it must be
# idempotent-safe to attempt (a re-run after a crash re-applies it cleanly).
StepRun = Callable[[Engine], None]


@dataclass(frozen=True)
class Step:
    """One schema change, identified by the version it produces."""

    version: int
    name: str
    run: StepRun


@dataclass(frozen=True)
class SchemaSpec:
    """Which Base and which steps belong to one database file."""

    name: str  # "platform", "journals", … (used in logs and the version row)
    base: type
    steps: tuple[Step, ...] = ()

    def __post_init__(self) -> None:
        versions = [step.version for step in self.steps]
        expected = list(range(BASELINE_VERSION + 1, BASELINE_VERSION + 1 + len(versions)))
        if versions != expected:
            raise ValueError(
                f"schema {self.name}: steps must be consecutive from "
                f"v{BASELINE_VERSION + 1}, got {versions}"
            )

    @property
    def latest_version(self) -> int:
        return max((BASELINE_VERSION, *(step.version for step in self.steps)))


@dataclass
class SchemaReport:
    """What one boot did to one file — logged, and asserted in tests."""

    name: str
    version_before: int
    version_after: int
    added_columns: list[str] = field(default_factory=list)
    applied_steps: list[str] = field(default_factory=list)

    @property
    def changed(self) -> bool:
        return bool(self.added_columns or self.applied_steps)


# ---------------------------------------------------------------- money storage
#
# Money columns moved from REAL to INTEGER micro-units (audit L7). SQLite cannot
# ALTER a column's type, so the affected tables are rebuilt: rows are read raw, the
# table is dropped and recreated from the model (indexes come with it), and the rows
# go back in with every money value multiplied by 1e6.
#
# Two details this depends on:
#   * foreign keys OFF — `legs.trade_id` references `trades`, so dropping the parent
#     fails while children hold rows (found by rehearsing on a real database);
#   * one connection for the whole rebuild, because the PRAGMA is per connection.
# The transaction covers the drop + recreate + re-insert, and a failing
# `foreign_key_check` rolls it back, so a bad rebuild leaves the file untouched.


def _money_tables(base: type) -> list[Any]:
    """Tables of `base` that own at least one money column."""
    from db.types import UsdMicros

    return [
        table
        for table in base.metadata.sorted_tables  # type: ignore[attr-defined]
        if any(isinstance(col.type, UsdMicros) for col in table.columns)
    ]


def _needs_rebuild(inspector: Any, table: Any) -> bool:
    from db.types import UsdMicros

    if not inspector.has_table(table.name):
        return False
    existing = {col["name"]: col for col in inspector.get_columns(table.name)}
    money_columns = [col for col in table.columns if isinstance(col.type, UsdMicros)]
    return not all(
        col.name in existing and isinstance(existing[col.name]["type"], Integer)
        for col in money_columns
    )


def rebuild_money_columns(engine: Engine, base: type) -> list[str]:
    """Convert every money column of `base` to INTEGER micro-units. Returns the tables
    rebuilt (empty when they already are)."""
    from db.types import MICROS_PER_UNIT, UsdMicros

    inspector = inspect(engine)
    pending = [table for table in _money_tables(base) if _needs_rebuild(inspector, table)]
    if not pending:
        return []

    rebuilt: list[str] = []
    with engine.connect() as conn:
        with conn.begin():
            conn.execute(text("PRAGMA foreign_keys=OFF"))
            for table in pending:
                name = table.name
                money_names = {col.name for col in table.columns if isinstance(col.type, UsdMicros)}
                columns = [col.name for col in table.columns]
                insert_sql = (
                    f'INSERT INTO "{name}" ({", ".join(columns)}) '
                    f"VALUES ({', '.join(':' + col for col in columns)})"
                )
                raw_rows = conn.execute(text(f'SELECT * FROM "{name}"')).mappings().all()
                converted: list[dict[str, Any]] = []
                for row in raw_rows:
                    values = dict(row)
                    for col in money_names:
                        values[col] = _as_micros(values.get(col), MICROS_PER_UNIT)
                    converted.append(values)
                conn.execute(text(f'DROP TABLE "{name}"'))
                table.create(conn)
                if converted:
                    conn.execute(text(insert_sql), converted)
                rebuilt.append(name)
                _log.info("schema: rebuilt %s money columns as integer micro-units", name)
            violations = conn.execute(text("PRAGMA foreign_key_check")).all()
            if violations:
                raise RuntimeError(
                    f"foreign key violations after rebuilding {rebuilt}: {violations[:5]}"
                )
        # Same connection: the PRAGMA is per connection, and enforcement must come back.
        conn.execute(text("PRAGMA foreign_keys=ON"))
    return rebuilt


def _as_micros(value: Any, factor: int) -> int | None:
    """A stored REAL becomes integer micro-units; an already-integer value is kept.

    An integer here means "this row was written after the conversion" — multiplying
    it again would inflate it by a million.
    """
    if value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        value = Decimal(value)
    quantity = value.scaleb(6) if isinstance(value, Decimal) else Decimal(str(value)).scaleb(6)
    return int(quantity.to_integral_value(rounding=ROUND_HALF_UP))


def money_as_micros_step(base: type) -> StepRun:
    """A one-line step factory: `Step(version, name, money_as_micros_step(SomeBase))`."""

    def _run(engine: Engine) -> None:
        from db import models  # noqa: F401 — populate the metadata before inspecting it

        rebuild_money_columns(engine, base)

    return _run


# ---------------------------------------------------------------- defaults
#
# The six production databases and their current step lists. A new schema change
# gets ONE line here plus one Step — the only place a migration is registered.

DEFAULT_SPECS: tuple[SchemaSpec, ...] = (
    SchemaSpec(
        "platform",
        PlatformBase,
        steps=(Step(2, "money_columns_as_micros", money_as_micros_step(PlatformBase)),),
    ),
    SchemaSpec("credentials", CredentialsBase),
    SchemaSpec(
        "journals",
        JournalsBase,
        steps=(Step(2, "money_columns_as_micros", money_as_micros_step(JournalsBase)),),
    ),
    SchemaSpec("logs", LogsBase),
    SchemaSpec(
        "analytics",
        AnalyticsBase,
        steps=(Step(2, "money_columns_as_micros", money_as_micros_step(AnalyticsBase)),),
    ),
    SchemaSpec("cache", CacheBase),
)

SPECS_BY_NAME: dict[str, SchemaSpec] = {spec.name: spec for spec in DEFAULT_SPECS}


# ---------------------------------------------------------------- bookkeeping


def _ensure_bookkeeping(engine: Engine) -> None:
    with engine.begin() as conn:
        conn.execute(
            text(
                f"CREATE TABLE IF NOT EXISTS {VERSION_TABLE} ("
                "db_name TEXT PRIMARY KEY, "
                "version INTEGER NOT NULL, "
                "updated_at TEXT NOT NULL)"
            )
        )
        conn.execute(
            text(
                f"CREATE TABLE IF NOT EXISTS {HISTORY_TABLE} ("
                "version INTEGER PRIMARY KEY, "
                "name TEXT NOT NULL, "
                "applied_at TEXT NOT NULL)"
            )
        )


class SchemaReadError(RuntimeError):
    """The schema-version tables exist but cannot be read.

    Returning 0 here would make `ensure_schema` believe the file was never
    stamped and re-run every migration step on live data (audit M13).
    """


def current_version(engine: Engine, name: str) -> int:
    """Version of `name` in this file; 0 when the file has never been stamped."""
    try:
        with engine.begin() as conn:
            row = conn.execute(
                text(f"SELECT version FROM {VERSION_TABLE} WHERE db_name = :n"), {"n": name}
            ).first()
    except SQLAlchemyError as e:
        if _table_exists(engine, VERSION_TABLE):
            raise SchemaReadError(f"cannot read {VERSION_TABLE} in this database: {e}") from e
        return 0
    return int(row[0]) if row is not None else 0


def applied_steps(engine: Engine) -> list[dict[str, Any]]:
    """Every step this file has run, oldest first."""
    try:
        with engine.begin() as conn:
            rows = conn.execute(
                text(f"SELECT version, name, applied_at FROM {HISTORY_TABLE} ORDER BY version")
            ).all()
    except SQLAlchemyError as e:
        if _table_exists(engine, HISTORY_TABLE):
            raise SchemaReadError(f"cannot read {HISTORY_TABLE} in this database: {e}") from e
        return []
    return [
        {"version": int(row[0]), "name": str(row[1]), "applied_at": str(row[2])} for row in rows
    ]


def _table_exists(engine: Engine, table: str) -> bool:
    try:
        return table in inspect(engine).get_table_names()
    except SQLAlchemyError:
        return False


def _stamp(engine: Engine, name: str, version: int) -> None:
    now = datetime.now(tz=UTC).isoformat()
    with engine.begin() as conn:
        conn.execute(
            text(
                f"INSERT INTO {VERSION_TABLE} (db_name, version, updated_at) "
                "VALUES (:n, :v, :ts) "
                "ON CONFLICT(db_name) DO UPDATE SET version = :v, updated_at = :ts"
            ),
            {"n": name, "v": version, "ts": now},
        )


def _record_step(engine: Engine, step: Step) -> None:
    with engine.begin() as conn:
        conn.execute(
            text(
                f"INSERT INTO {HISTORY_TABLE} (version, name, applied_at) "
                "VALUES (:v, :n, :ts) "
                "ON CONFLICT(version) DO UPDATE SET name = :n"
            ),
            {"v": step.version, "n": step.name, "ts": datetime.now(tz=UTC).isoformat()},
        )


# ---------------------------------------------------------------- the boot path


def ensure_schema(engine: Engine, spec: SchemaSpec) -> SchemaReport:
    """Bring one database file to `spec.latest_version`, and say what changed.

    Idempotent: a current file is a no-op apart from re-stamping nothing (the
    version row is only written when it actually moves).
    """
    _ensure_bookkeeping(engine)
    before = current_version(engine, spec.name)
    report = SchemaReport(name=spec.name, version_before=before, version_after=before)

    # 1. additive repair: tables, then columns (a step may need them to exist)
    spec.base.metadata.create_all(engine)  # type: ignore[attr-defined]
    report.added_columns = ensure_columns(spec.base, engine)  # type: ignore[arg-type]

    # 2. pending steps, in order, one commit each
    for step in sorted(spec.steps, key=lambda s: s.version):
        if step.version <= before:
            continue
        try:
            step.run(engine)
        except Exception as exc:  # noqa: BLE001 — a failed upgrade must be loud
            _log.error(
                "schema step %s (%s) failed on %s: %s — this file stays at v%d",
                step.version,
                step.name,
                spec.name,
                exc,
                current_version(engine, spec.name),
            )
            raise
        _record_step(engine, step)
        report.applied_steps.append(f"{step.version}:{step.name}")
        _log.info("schema %s: applied step %s (%s)", spec.name, step.version, step.name)

    # 3. stamp only when the version actually moves
    latest = spec.latest_version
    if before < latest:
        _stamp(engine, spec.name, latest)
        report.version_after = latest
    return report
