"""Where the databases can live — and whether an upgrade left data behind.

Desk grew four database locations over time:

    desk/code/desk-data      paper pilot (`desk_run`)
    desk/state/operator_dbs  operator brain (`operator`)
    desk/state/dbs           credentials (real DPAPI store)
    desk/instances           legacy per-instance folder

A user who upgrades (or switches brain) can end up with an *empty* active root while
their instances and trades still sit in another one. Nothing crashes; the platform
just looks freshly installed. That is worse than an error, so this module makes the
situation visible: `describe_roots()` reports what is actually on disk and
`warn_if_stale_root()` says so at boot.

It never moves or deletes anything — deciding which root wins is the operator's call.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from .base import create_engine_for_db
from .engines import CODE_ROOT, DESK_ROOT, operator_db_root, run_db_root
from .migrations import current_version

_log = logging.getLogger(__name__)

# Which tables prove "this root is actually in use".
_COUNT_TABLES: dict[str, tuple[str, ...]] = {
    "platform": ("accounts", "strategies", "instances"),
    "journals": ("trades",),
}


@dataclass
class RootInfo:
    """One candidate database location and what is in it."""

    label: str
    role: str
    path: Path
    files: dict[str, int] = field(default_factory=dict)  # db file → bytes
    counts: dict[str, int] = field(default_factory=dict)  # "platform.instances" → n
    versions: dict[str, int] = field(default_factory=dict)  # db name → schema version

    @property
    def exists(self) -> bool:
        return self.path.is_dir()

    @property
    def has_data(self) -> bool:
        return any(self.counts.values())

    @property
    def total_bytes(self) -> int:
        return sum(self.files.values())

    def summary(self) -> str:
        if not self.exists:
            return "not present"
        if not self.files:
            return "present, no databases"
        versions = (
            ", ".join(
                f"{name} v{version}" if version else f"{name} v0 (unstamped)"
                for name, version in sorted(self.versions.items())
            )
            or "no version stamped"
        )
        rows = ", ".join(f"{key.split('.', 1)[1]}={value}" for key, value in self.counts.items())
        parts = [versions, f"{self.total_bytes / 1024:.0f} KiB"]
        if rows:
            parts.append(rows)
        return " · ".join(parts)


def _count_rows(engine, table: str) -> int:  # noqa: ANN001 — sqlalchemy Engine
    try:
        with engine.begin() as conn:
            return int(conn.execute(text(f'SELECT COUNT(*) FROM "{table}"')).scalar() or 0)
    except SQLAlchemyError:
        return 0


def inspect_root(label: str, role: str, path: Path) -> RootInfo:
    """Read one candidate root without creating or changing anything."""
    info = RootInfo(label=label, role=role, path=path)
    if not path.is_dir():
        return info
    for db_name, tables in _COUNT_TABLES.items():
        db_path = path / f"{db_name}.db"
        if not db_path.exists():
            continue
        info.files[db_path.name] = db_path.stat().st_size
        engine = create_engine_for_db(db_path)
        try:
            info.versions[db_name] = current_version(engine, db_name)
            for table in tables:
                info.counts[f"{db_name}.{table}"] = _count_rows(engine, table)
        finally:
            engine.dispose()
    for extra in ("credentials.db", "logs.db", "analytics.db", "cache.db"):
        db_path = path / extra
        if db_path.exists():
            info.files[db_path.name] = db_path.stat().st_size
    return info


def candidates() -> list[tuple[str, str, Path]]:
    """(label, role, path) for every known location, in reporting order.

    Both the env-resolved path AND the built-in default are listed: overriding
    `DESK_DB_ROOT` must not make the old location invisible — that is exactly the
    case where an operator needs to see "your data is still over there".
    """
    entries = [
        ("paper pilot", "desk_run", run_db_root()),
        ("paper pilot (default)", "desk_run", CODE_ROOT / "desk-data"),
        ("operator", "operator", operator_db_root()),
        ("operator (default)", "operator", DESK_ROOT / "state" / "operator_dbs"),
        ("credentials", "shared DPAPI store", DESK_ROOT / "state" / "dbs"),
        ("instances", "legacy instance folders", DESK_ROOT / "instances"),
    ]
    seen: set[Path] = set()
    unique: list[tuple[str, str, Path]] = []
    for label, role, path in entries:
        key = path.resolve()
        if key in seen:
            continue
        seen.add(key)
        unique.append((label, role, path))
    return unique


def describe_roots(
    known: list[tuple[str, str, Path]] | None = None,
) -> list[RootInfo]:
    """Inspect every candidate location (or an explicit list, for tests)."""
    return [inspect_root(label, role, path) for label, role, path in (known or candidates())]


def warn_if_stale_root(
    active_root: Path | str,
    known: list[tuple[str, str, Path]] | None = None,
) -> list[RootInfo]:
    """Log a warning when another root has data and the active one does not.

    Called at brain boot only (never from a library path), so tests and tools stay
    quiet. Returns the roots that were flagged, for the caller to include in output.
    """
    active = Path(active_root).resolve()
    active_info = inspect_root("active", "in use", active)
    flagged = [
        info
        for info in describe_roots(known)
        if info.path.resolve() != active and info.has_data and not active_info.has_data
    ]
    for info in flagged:
        _log.warning(
            "database root %s (%s) is empty, but %s (%s) has data: %s. "
            "This brain will look freshly installed. Point DESK_DB_ROOT at the old "
            "root, or run `desk.ps1 doctor` to compare.",
            active,
            active_info.role,
            info.path,
            info.label,
            info.summary(),
        )
    return flagged


__all__ = [
    "CODE_ROOT",
    "RootInfo",
    "candidates",
    "describe_roots",
    "inspect_root",
    "warn_if_stale_root",
]
