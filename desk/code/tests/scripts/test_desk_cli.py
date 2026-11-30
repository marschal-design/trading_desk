"""Tests for scripts.desk_cli (Phase 9.F) — add-account / list, DB-isolated via --db."""

from __future__ import annotations

from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from db.base import PlatformBase
from db.models import Account
from db.roots import RootInfo
from scripts import desk_cli
from scripts.desk_cli import main as cli_main
from scripts.desk_cli import resolve_db


def _add_account(db: Path, account_id: str, *, account_type: str = "demo", extra=None) -> int:
    argv = [
        "--db",
        str(db),
        "add-account",
        "--account-id",
        account_id,
        "--broker",
        "ic_markets",
        "--account-type",
        account_type,
    ]
    argv += extra or []
    return cli_main(argv)


class TestResolveDb:
    """The CLI must act on the database the platform is actually using."""

    def test_explicit_db_wins(self, tmp_path: Path) -> None:
        path, reason = resolve_db(tmp_path / "explicit.db")
        assert path == tmp_path / "explicit.db"
        assert reason == "explicit --db"

    def test_desk_db_root_is_honoured(self, tmp_path: Path, monkeypatch) -> None:
        monkeypatch.setenv("DESK_DB_ROOT", str(tmp_path))
        monkeypatch.setattr(desk_cli, "_db_root_of_running_brain", lambda: None)
        path, reason = resolve_db(None)
        assert path == tmp_path / "platform.db"
        assert reason == "DESK_DB_ROOT"

    def test_running_brain_is_the_authority(self, tmp_path: Path, monkeypatch) -> None:
        monkeypatch.delenv("DESK_DB_ROOT", raising=False)
        monkeypatch.setattr(desk_cli, "_db_root_of_running_brain", lambda: tmp_path)
        path, reason = resolve_db(None)
        assert path == tmp_path / "platform.db"
        assert reason == "running brain"

    def test_falls_back_to_the_root_that_holds_the_data(self, tmp_path: Path, monkeypatch) -> None:
        empty_default = tmp_path / "empty"
        with_data = tmp_path / "operator_dbs"
        with_data.mkdir()
        (with_data / "platform.db").write_bytes(b"")
        (empty_default).mkdir()
        monkeypatch.delenv("DESK_DB_ROOT", raising=False)
        monkeypatch.setattr(desk_cli, "_db_root_of_running_brain", lambda: None)
        monkeypatch.setattr(desk_cli, "run_db_root", lambda: empty_default)
        monkeypatch.setattr(
            desk_cli,
            "describe_roots",
            lambda: [
                RootInfo(
                    label="operator",
                    role="operator",
                    path=with_data,
                    counts={"platform.strategies": 3},
                ),
            ],
        )
        path, reason = resolve_db(None)
        assert path == with_data / "platform.db"
        assert "data found in" in reason

    def test_last_resort_is_the_paper_pilot_root(self, tmp_path: Path, monkeypatch) -> None:
        monkeypatch.delenv("DESK_DB_ROOT", raising=False)
        monkeypatch.setattr(desk_cli, "_db_root_of_running_brain", lambda: None)
        monkeypatch.setattr(desk_cli, "run_db_root", lambda: tmp_path)
        monkeypatch.setattr(desk_cli, "describe_roots", lambda: [])
        path, reason = resolve_db(None)
        assert path == tmp_path / "platform.db"
        assert reason == "paper-pilot default"


class TestAddAccount:
    def test_adds_account_row(self, tmp_path: Path) -> None:
        db = tmp_path / "platform.db"
        rc = _add_account(db, "ic_demo_5")
        assert rc == 0
        engine = create_engine(f"sqlite:///{db.resolve()}", future=True)
        with Session(engine) as s:
            a = s.get(Account, "ic_demo_5")
            assert a is not None
            assert a.broker == "ic_markets"
            assert a.account_type == "demo"
            assert a.status == "active"

    def test_duplicate_account_fails(self, tmp_path: Path) -> None:
        db = tmp_path / "platform.db"
        assert _add_account(db, "ic_demo_5") == 0
        assert _add_account(db, "ic_demo_5") == 1  # already exists

    def test_bad_account_type_rejected(self, tmp_path: Path) -> None:
        db = tmp_path / "platform.db"
        # argparse doesn't constrain --account-type; our handler does → exit 2
        rc = _add_account(db, "x", account_type="margin")
        assert rc == 2

    def test_optional_fields_persisted(self, tmp_path: Path) -> None:
        db = tmp_path / "platform.db"
        rc = _add_account(
            db,
            "ic_demo_6",
            extra=[
                "--login",
                "52869926",
                "--server",
                "ICMarketsEU-Demo",
                "--daily-dd-budget-pct",
                "4.5",
            ],
        )
        assert rc == 0
        engine = create_engine(f"sqlite:///{db.resolve()}", future=True)
        with Session(engine) as s:
            a = s.get(Account, "ic_demo_6")
            assert a.login == 52869926
            assert a.server == "ICMarketsEU-Demo"
            assert a.daily_dd_budget_pct == 4.5


class TestList:
    def test_list_accounts_shows_added(self, tmp_path: Path, capsys) -> None:
        db = tmp_path / "platform.db"
        _add_account(db, "ic_demo_5")
        _add_account(db, "ic_demo_6")
        rc = cli_main(["--db", str(db), "list", "accounts"])
        assert rc == 0
        out = capsys.readouterr().out
        assert "ic_demo_5" in out
        assert "ic_demo_6" in out
        assert "Accounts (2)" in out

    def test_list_all_on_an_empty_db(self, tmp_path: Path, capsys) -> None:
        db = tmp_path / "platform.db"
        # A read opens an existing file; it does not create one (see the test below).
        PlatformBase.metadata.create_all(create_engine(f"sqlite:///{db.resolve()}", future=True))
        rc = cli_main(["--db", str(db), "list", "all"])
        assert rc == 0
        out = capsys.readouterr().out
        assert "Accounts (0)" in out
        assert "Strategies (0)" in out
        assert "Instances (0)" in out

    def test_list_never_creates_a_database(self, tmp_path: Path, capsys) -> None:
        db = tmp_path / "not-there" / "platform.db"
        rc = cli_main(["--db", str(db), "list", "all"])
        assert rc == 1
        assert not db.exists(), "a read must not leave a phantom platform.db behind"
        err = capsys.readouterr().err
        assert "no platform.db" in err


class TestDespawnNoop:
    def test_despawn_unknown_instance_is_noop(self, tmp_path: Path, capsys) -> None:
        db = tmp_path / "platform.db"
        # ensure tables exist
        engine = create_engine(f"sqlite:///{db.resolve()}", future=True)
        PlatformBase.metadata.create_all(engine)
        rc = cli_main(["--db", str(db), "despawn", "--instance", "nope.1.acc.run1"])
        assert rc == 0
        assert "nothing to despawn" in capsys.readouterr().out
