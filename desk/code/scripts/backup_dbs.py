"""backup_dbs — consistent, rotating, COMPRESSED backups of the platform DBs + state.

Why: the hardware is "slightly corrupted" + journals/state are the live record. One disk
incident without backups = the live trade history is gone.

What it does (idempotent, safe to run while the brain is live):
  - For each `*.db` under the db-root: `VACUUM INTO` a fresh file in a timestamped backup
    dir. VACUUM INTO writes a clean, CONSISTENT single-file snapshot even while the DB is
    being written (no need to checkpoint/lock the WAL) — safer than a raw file copy.
  - The shared credentials.db (state/dbs) too, if present.
  - The instance state tree (state.json etc.) via a plain copy (written atomically by the
    platform).
  - The whole snapshot dir is then ZIP-compressed to `backup_<stamp>.zip` and the loose
    dir removed — SQLite databases compress ~10x, so 14 daily backups stay small.
  - Rotation: keep the last N timestamped .zip backups, delete older.

Run manually, or on a schedule (install_autostart.ps1 registers a daily task). CLI:
    python -m scripts.backup_dbs                 # defaults (operator DBs -> state/backups, keep 14)
    python -m scripts.backup_dbs --keep 30
"""

from __future__ import annotations

import argparse
import re
import shutil
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_CODE_ROOT = _HERE.parent
REPO_ROOT = _CODE_ROOT.parent.parent
DESK_ROOT = REPO_ROOT / "desk"

DEFAULT_DB_ROOT = DESK_ROOT / "state" / "operator_dbs"
DEFAULT_DEST_ROOT = DESK_ROOT / "state" / "backups"
CREDENTIALS_DB = DESK_ROOT / "state" / "dbs" / "credentials.db"
DEFAULT_KEEP = 14


def _snapshot_db(src: Path, dest: Path) -> None:
    """Write a consistent snapshot of `src` to `dest` via VACUUM INTO (SQLite online
    backup; works while the DB is in use).

    `VACUUM INTO` does not accept a bound parameter, so validate instead of
    interpolating blindly: a quote in the path would break (or inject into) the
    statement (audit M20).
    """
    dest_str = dest.as_posix()
    if "'" in dest_str:
        raise ValueError(f"backup destination contains a quote: {dest_str!r}")
    con = sqlite3.connect(str(src))
    try:
        con.execute(f"VACUUM INTO '{dest_str}'")
    finally:
        con.close()


def _rotate(dest_root: Path, keep: int) -> list[str]:
    """Keep the newest `keep` timestamped backups; delete older.

    Only names our own writer produces are touched: `backup_YYYYMMDD_HHMMSS`
    (dir, legacy) or `.zip`. Anything else under the destination — even with a
    `backup_` prefix — is left alone (audit M20).
    """
    pattern = re.compile(r"^backup_\d{8}_\d{6}(\.zip)?$")
    dest_root.mkdir(parents=True, exist_ok=True)
    backups = sorted(
        (p for p in dest_root.iterdir() if pattern.match(p.name)),
        key=lambda p: p.name,
    )
    removed: list[str] = []
    # Drop legacy loose dirs first (they have no compressed twin anymore).
    for p in list(backups):
        if p.is_dir():
            shutil.rmtree(p, ignore_errors=True)
            removed.append(p.name)
    zips = [p for p in backups if p.is_file() and p.suffix == ".zip"]
    while len(zips) > keep:
        old = zips.pop(0)
        old.unlink(missing_ok=True)
        removed.append(old.name)
    return removed


def run_backup(
    *,
    db_root: Path = DEFAULT_DB_ROOT,
    dest_root: Path = DEFAULT_DEST_ROOT,
    credentials_db: Path = CREDENTIALS_DB,
    keep: int = DEFAULT_KEEP,
    stamp: str | None = None,
) -> Path:
    """Snapshot all DBs + instance state into a timestamped dir, zip it, and rotate.

    Returns the .zip backup path. `stamp` is injectable for deterministic tests
    (default: UTC now).
    """
    stamp = stamp or datetime.now(tz=UTC).strftime("%Y%m%d_%H%M%S")
    dest_root.mkdir(parents=True, exist_ok=True)
    work = dest_root / f".backup_{stamp}_tmp"
    work.mkdir(parents=True, exist_ok=True)

    snapped: list[str] = []
    if db_root.exists():
        for db in sorted(db_root.glob("*.db")):
            # make_prod_engines creates an (empty) credentials.db in the db-root, but the
            # REAL creds live in the shared state/dbs/credentials.db (backed up explicitly
            # below). Skip the db-root one to avoid a same-name dest collision + a useless
            # empty snapshot.
            if db.name == credentials_db.name:
                continue
            _snapshot_db(db, work / db.name)
            snapped.append(db.name)
    if credentials_db.exists():
        _snapshot_db(credentials_db, work / credentials_db.name)
        snapped.append(credentials_db.name)

    # Instance state tree (state.json / config.json) — plain copy (atomically written).
    instances = db_root / "instances"
    if instances.exists():
        shutil.copytree(instances, work / "instances", dirs_exist_ok=True)

    # Zip the whole snapshot dir (flat member names), then drop the loose dir.
    zip_base = dest_root / f"backup_{stamp}"
    zip_path = Path(shutil.make_archive(str(zip_base), "zip", root_dir=work))
    shutil.rmtree(work, ignore_errors=True)

    removed = _rotate(dest_root, keep)
    print(
        f"[backup_dbs] {zip_path.name}: {len(snapped)} db(s) snapshotted "
        f"({', '.join(snapped)})" + (f"; rotated out {len(removed)}" if removed else "")
    )
    return zip_path


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="backup_dbs", description=__doc__)
    p.add_argument("--db-root", type=Path, default=DEFAULT_DB_ROOT)
    p.add_argument("--dest", type=Path, default=DEFAULT_DEST_ROOT)
    p.add_argument("--credentials-db", type=Path, default=CREDENTIALS_DB)
    p.add_argument("--keep", type=int, default=DEFAULT_KEEP)
    args = p.parse_args(argv)
    run_backup(
        db_root=args.db_root,
        dest_root=args.dest,
        credentials_db=args.credentials_db,
        keep=args.keep,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
