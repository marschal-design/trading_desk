"""Production engine factory — 6 separate SQLite engines on disk.

Mirrors `tests/helpers/db.make_prod_engines` but lives in the prod package
so production startup (`scripts/desk_run.py`) doesn't import from `tests/`.

Each Base (Platform / Credentials / Journals / Logs / Analytics / Cache)
maps 1:1 to its own SQLite file under `db_root`. Cross-DB tests + the prod
boot exercise the same physical layout.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy.engine import Engine

from .base import create_engine_for_db
from .migrations import DEFAULT_SPECS, ensure_schema

_log = logging.getLogger(__name__)

# desk/code and desk/ — resolved once so DB locations never depend on the cwd.
CODE_ROOT = Path(__file__).resolve().parents[1]
DESK_ROOT = CODE_ROOT.parent
PROJECT_ROOT = DESK_ROOT.parent


def display_path(path: Path | str) -> str:
    """A path as a user should see it: relative to the checkout when it is inside it.

    Absolute paths leak the machine's user name into the cockpit (and into any
    screenshot of it), so anything under the project is shown as `desk/strategies`
    instead of `C:\\Users\\<name>\\...`. Paths the user pointed at elsewhere keep their
    absolute form — there is no relative truth for them.
    """
    resolved = Path(path).expanduser().resolve()
    try:
        return resolved.relative_to(PROJECT_ROOT).as_posix()
    except ValueError:
        return str(resolved)


def run_db_root() -> Path:
    """DB root for the paper pilot (`desk_run`): DESK_DB_ROOT or desk/code/desk-data."""
    env = os.environ.get("DESK_DB_ROOT")
    return Path(env).expanduser().resolve() if env else CODE_ROOT / "desk-data"


def operator_db_root() -> Path:
    """DB root for the operator brain: desk/state/operator_dbs."""
    env = os.environ.get("DESK_OPERATOR_DB_ROOT")
    return Path(env).expanduser().resolve() if env else DESK_ROOT / "state" / "operator_dbs"


def default_db_root_for(brain: str | None) -> Path:
    """The DB root the given brain uses (default: the paper pilot)."""
    return operator_db_root() if brain == "operator" else run_db_root()


@dataclass(frozen=True)
class ProdEngines:
    platform: Engine
    credentials: Engine
    journals: Engine
    logs: Engine
    analytics: Engine
    cache: Engine

    def dispose_all(self) -> None:
        for e in (
            self.platform,
            self.credentials,
            self.journals,
            self.logs,
            self.analytics,
            self.cache,
        ):
            e.dispose()


def make_prod_engines(db_root: Path) -> ProdEngines:
    """Create 6 engines under db_root, idempotent — safe to re-run on a populated root.

    Each file goes through `ensure_schema`: missing tables and columns are added
    (additive repair), pending migration steps run once, and the file is stamped with
    the schema version it reached. The reasoning and the step registry live in
    `db/migrations.py`.
    """
    db_root.mkdir(parents=True, exist_ok=True)

    platform = create_engine_for_db(db_root / "platform.db")
    credentials = create_engine_for_db(db_root / "credentials.db")
    journals = create_engine_for_db(db_root / "journals.db")
    logs = create_engine_for_db(db_root / "logs.db")
    analytics = create_engine_for_db(db_root / "analytics.db")
    cache = create_engine_for_db(db_root / "cache.db")

    engines_by_name = {
        "platform": platform,
        "credentials": credentials,
        "journals": journals,
        "logs": logs,
        "analytics": analytics,
        "cache": cache,
    }
    for spec in DEFAULT_SPECS:
        report = ensure_schema(engines_by_name[spec.name], spec)
        if report.changed:
            _log.info(
                "schema %s -> v%d (%d column(s), %d step(s))",
                report.name,
                report.version_after,
                len(report.added_columns),
                len(report.applied_steps),
            )

    return ProdEngines(
        platform=platform,
        credentials=credentials,
        journals=journals,
        logs=logs,
        analytics=analytics,
        cache=cache,
    )
