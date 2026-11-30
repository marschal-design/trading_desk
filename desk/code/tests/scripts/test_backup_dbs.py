"""backup_dbs — VACUUM-INTO snapshots, zipped + rotated (V1 C2 + compression)."""

from __future__ import annotations

import sqlite3
import zipfile
from pathlib import Path

from scripts.backup_dbs import run_backup


def _make_db(path: Path, rows: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(path))
    try:
        con.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT)")
        con.executemany("INSERT INTO t (v) VALUES (?)", [(f"r{i}",) for i in range(rows)])
        con.commit()
    finally:
        con.close()


def _read_db_from_zip(zip_path: Path, member: str) -> list[tuple]:
    """Read rows of `member` inside a .zip backup using a temp SQLite file."""
    with zipfile.ZipFile(zip_path) as zf:
        data = zf.read(member)
    tmp = zip_path.parent / f"_tmp_{member}"
    tmp.write_bytes(data)
    con = sqlite3.connect(str(tmp))
    try:
        return con.execute("SELECT * FROM t").fetchall()
    finally:
        con.close()
        tmp.unlink(missing_ok=True)


def _names_in_zip(zip_path: Path) -> set[str]:
    with zipfile.ZipFile(zip_path) as zf:
        return set(zf.namelist())


def test_snapshots_dbs_and_instance_state(tmp_path: Path) -> None:
    db_root = tmp_path / "dbs"
    _make_db(db_root / "platform.db", 3)
    _make_db(db_root / "journals.db", 5)
    (db_root / "instances" / "inst1").mkdir(parents=True)
    (db_root / "instances" / "inst1" / "state.json").write_text('{"open": true}', encoding="utf-8")
    cred = tmp_path / "creds" / "credentials.db"
    _make_db(cred, 1)

    out = run_backup(
        db_root=db_root,
        dest_root=tmp_path / "backups",
        credentials_db=cred,
        keep=14,
        stamp="20260605_120000",
    )

    assert out.name == "backup_20260605_120000.zip"
    assert out.exists()
    # Each DB snapshotted inside the zip + readable + row-complete.
    for name, rows in (("platform.db", 3), ("journals.db", 5), ("credentials.db", 1)):
        assert len(_read_db_from_zip(out, name)) == rows
    # Instance state copied into the zip.
    assert "instances/inst1/state.json" in _names_in_zip(out)


def test_rotation_keeps_newest_n(tmp_path: Path) -> None:
    db_root = tmp_path / "dbs"
    _make_db(db_root / "platform.db", 1)
    dest = tmp_path / "backups"
    stamps = ["20260601_000000", "20260602_000000", "20260603_000000", "20260604_000000"]
    for s in stamps:
        run_backup(
            db_root=db_root, dest_root=dest, credentials_db=tmp_path / "none.db", keep=2, stamp=s
        )
    kept = sorted(p.name for p in dest.iterdir() if p.is_file() and p.suffix == ".zip")
    assert kept == ["backup_20260603_000000.zip", "backup_20260604_000000.zip"]  # newest 2


def test_credentials_collision_prefers_explicit_shared_db(tmp_path: Path) -> None:
    """make_prod_engines puts an EMPTY credentials.db in the db-root; the REAL creds are
    the shared explicit one. The db-root copy must be skipped so the backup holds the
    real (row-bearing) credentials.db."""
    db_root = tmp_path / "dbs"
    _make_db(db_root / "platform.db", 1)
    _make_db(db_root / "credentials.db", 0)  # empty artifact in db-root
    real_cred = tmp_path / "shared" / "credentials.db"
    _make_db(real_cred, 9)  # the real shared one

    out = run_backup(
        db_root=db_root,
        dest_root=tmp_path / "b",
        credentials_db=real_cred,
        keep=14,
        stamp="20260605_120000",
    )

    assert len(_read_db_from_zip(out, "credentials.db")) == 9  # the REAL one


def test_missing_db_root_is_safe(tmp_path: Path) -> None:
    out = run_backup(
        db_root=tmp_path / "nope",
        dest_root=tmp_path / "backups",
        credentials_db=tmp_path / "none.db",
        keep=5,
        stamp="20260605_120000",
    )
    assert out.exists() and out.suffix == ".zip"  # empty backup zip created, no crash
