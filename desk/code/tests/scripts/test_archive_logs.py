"""archive_logs — cold-archive old events to JSONL.gz + prune (audit untouched)."""

from __future__ import annotations

import gzip
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from db.base import LogsBase, create_engine_for_db
from scripts.archive_logs import archive_events


def _seed(engine) -> None:
    LogsBase.metadata.create_all(engine)
    from sqlalchemy import text  # noqa: PLC0415

    now = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO events (ts_utc, severity, source, event_type, message, payload_json) "
                "VALUES (:t, 'INFO', 's', 'e', 'm', '{}')"
            ),
            [
                {"t": now - timedelta(days=400)},
                {"t": now - timedelta(days=500)},
                {"t": now - timedelta(days=1)},  # recent — must stay
            ],
        )
        conn.execute(
            text(
                "INSERT INTO audit_log (ts_utc, action_category, action_type, severity, actor, "
                "context_json, prev_hash) VALUES (:t, 'cat', 'act', 'INFO', 'a', '{}', :ph)"
            ),
            {"t": now - timedelta(days=400), "ph": "0" * 64},
        )


def _count(engine, table: str) -> int:
    from sqlalchemy import text  # noqa: PLC0415

    with engine.connect() as conn:
        return conn.execute(text(f"SELECT COUNT(*) FROM {table}")).scalar_one()


def test_archives_old_events_and_leaves_audit(tmp_path: Path) -> None:
    db_root = tmp_path / "dbs"
    db_root.mkdir(parents=True)
    engine = create_engine_for_db(db_root / "logs.db")
    try:
        _seed(engine)
        now = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
        archive_root = tmp_path / "archive"

        n, out = archive_events(db_root=db_root, archive_root=archive_root, keep_days=365, now=now)

        assert n == 2
        assert out is not None and out.suffix == ".gz"
        # 2 old events exported + pruned; recent event + audit row remain.
        assert _count(engine, "events") == 1
        assert _count(engine, "audit_log") == 1

        with gzip.open(out, "rt", encoding="utf-8") as fh:
            lines = [json.loads(ln) for ln in fh if ln.strip()]
        assert len(lines) == 2
        assert all("ts_utc" in ln and "event_id" in ln for ln in lines)
    finally:
        engine.dispose()


def test_no_old_events_is_noop(tmp_path: Path) -> None:
    db_root = tmp_path / "dbs"
    db_root.mkdir(parents=True)
    engine = create_engine_for_db(db_root / "logs.db")
    try:
        _seed(engine)
        # cutoff far in the past → nothing older than keep_days
        n, out = archive_events(
            db_root=db_root,
            archive_root=tmp_path / "archive",
            keep_days=365,
            now=datetime(2020, 1, 1, tzinfo=UTC),
        )
        assert n == 0 and out is None
        assert _count(engine, "events") == 3
    finally:
        engine.dispose()


def test_missing_logs_db_is_safe(tmp_path: Path) -> None:
    n, out = archive_events(
        db_root=tmp_path / "nope", archive_root=tmp_path / "archive", keep_days=365
    )
    assert n == 0 and out is None
