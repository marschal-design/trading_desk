"""archive_logs — cold-archive old `events` rows to JSONL.gz and prune them.

Per LOGDESIGN.md: logs.db.events is the HOT tier (0-90d). Rows older than
`--keep-days` (default 365) are exported to gzip-compressed JSONL under
`desk/state/archive/events/<YYYY-MM>/` and then deleted from the hot table.
The `audit_log` table is NEVER touched (forever-retention, compliance).

Idempotent + safe to run while the brain is live (each row is exported before
its delete, in the same transaction). Rows are exported ordered by ts_utc so
restores are monotonic.

Usage:
    python -m scripts.archive_logs                 # default: keep 365d
    python -m scripts.archive_logs --keep-days 90 --db-root D:/desk/state/operator_dbs
"""

from __future__ import annotations

import argparse
import gzip
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy import select

_HERE = Path(__file__).resolve().parent
_CODE_ROOT = _HERE.parent
REPO_ROOT = _CODE_ROOT.parent.parent
DESK_ROOT = REPO_ROOT / "desk"

DEFAULT_DB_ROOT = DESK_ROOT / "state" / "operator_dbs"
DEFAULT_ARCHIVE_ROOT = DESK_ROOT / "state" / "archive" / "events"
DEFAULT_KEEP_DAYS = 365
_BATCH = 1000


def _row_to_dict(row) -> dict:  # noqa: ANN001 — RowMapping (Core row, column-name keys)
    return {
        "event_id": row["event_id"],
        "ts_utc": row["ts_utc"].isoformat(),
        "severity": row["severity"],
        "source": row["source"],
        "event_type": row["event_type"],
        "message": row["message"],
        "payload_json": row["payload_json"],
        "strategy_name": row["strategy_name"],
        "account_id": row["account_id"],
        "correlation_id": row["correlation_id"],
    }


def archive_events(
    *,
    db_root: Path = DEFAULT_DB_ROOT,
    archive_root: Path = DEFAULT_ARCHIVE_ROOT,
    keep_days: int = DEFAULT_KEEP_DAYS,
    now: datetime | None = None,
) -> tuple[int, Path | None]:
    """Export events older than keep_days to JSONL.gz and delete them.

    Returns (n_archived, archive_file_or_None). Never touches audit_log.
    """
    if keep_days <= 0:
        raise ValueError("keep_days must be > 0")

    # Import lazily so this script doesn't pull the whole ORM stack unless run.
    from db.base import LogsBase, create_engine_for_db  # noqa: PLC0415
    from db.models.logs import LogEvent  # noqa: PLC0415

    logs_db = db_root / "logs.db"
    if not logs_db.exists():
        print(f"[archive_logs] {logs_db} not found — nothing to archive.")
        return 0, None

    now = now or datetime.now(tz=UTC)
    cutoff = now - timedelta(days=keep_days)

    engine = create_engine_for_db(logs_db)
    LogsBase.metadata.create_all(engine)

    n_archived = 0
    out_file: Path | None = None
    try:
        with engine.begin() as conn:
            # Peek oldest ts to skip a pointless run (and avoid opening an empty gz).
            oldest = conn.execute(
                select(LogEvent.ts_utc).order_by(LogEvent.ts_utc.asc()).limit(1)
            ).scalar()
            if oldest is None or oldest >= cutoff:
                print("[archive_logs] no events older than cutoff — nothing to archive.")
                return 0, None

            month = cutoff.strftime("%Y-%m")
            month_dir = archive_root / month
            month_dir.mkdir(parents=True, exist_ok=True)
            stamp = now.strftime("%Y%m%d_%H%M%S")
            out_file = month_dir / f"events_{stamp}.jsonl.gz"

            # Stream in batches: write to gz, then delete the same ids in the SAME
            # transaction so a crash never loses rows (worst case: re-export + re-delete
            # on the next run — but rows are already gone, so export-first is safe).
            with gzip.open(out_file, "wt", encoding="utf-8") as fh:
                while True:
                    rows = (
                        conn.execute(
                            select(LogEvent)
                            .where(LogEvent.ts_utc < cutoff)
                            .order_by(LogEvent.ts_utc.asc())
                            .limit(_BATCH)
                        )
                        .mappings()
                        .all()
                    )
                    if not rows:
                        break
                    for row in rows:
                        fh.write(json.dumps(_row_to_dict(row), default=str) + "\n")
                    ids = [row["event_id"] for row in rows]
                    conn.execute(LogEvent.__table__.delete().where(LogEvent.event_id.in_(ids)))
                    n_archived += len(ids)
    finally:
        engine.dispose()

    print(f"[archive_logs] archived {n_archived} events -> {out_file}")
    return n_archived, out_file


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="archive_logs", description=__doc__)
    p.add_argument("--db-root", type=Path, default=DEFAULT_DB_ROOT)
    p.add_argument("--archive-root", type=Path, default=DEFAULT_ARCHIVE_ROOT)
    p.add_argument("--keep-days", type=int, default=DEFAULT_KEEP_DAYS)
    args = p.parse_args(argv)
    archive_events(db_root=args.db_root, archive_root=args.archive_root, keep_days=args.keep_days)
    return 0


if __name__ == "__main__":
    sys.exit(main())
