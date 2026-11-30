"""first_run registers the bundled templates into the brain's platform.db."""

from __future__ import annotations

from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from db.base import create_engine_for_db
from db.models import Account, Strategy
from scripts.first_run import main

# The two worked examples every checkout carries; the public snapshot has exactly these.
PUBLISHED = {
    "v17-sol-liquidity-sweep-reversion",
    "v2-btc-simpel",
}


def _strategy_ids(db_root: Path) -> set[str]:
    engine = create_engine_for_db(db_root / "platform.db")
    try:
        with Session(engine) as session:
            return {row.strategy_id for row in session.scalars(select(Strategy)).all()}
    finally:
        engine.dispose()


def test_first_run_registers_published_templates(tmp_path: Path) -> None:
    assert main(["--db-root", str(tmp_path)]) == 0
    ids = _strategy_ids(tmp_path)
    assert ids >= PUBLISHED
    for strategy_id in PUBLISHED:
        assert strategy_id in ids


def test_first_run_is_idempotent(tmp_path: Path) -> None:
    assert main(["--db-root", str(tmp_path)]) == 0
    first = _strategy_ids(tmp_path)
    assert main(["--db-root", str(tmp_path)]) == 0
    assert _strategy_ids(tmp_path) == first


def test_first_run_rejects_a_missing_strategies_folder(tmp_path: Path) -> None:
    missing = tmp_path / "nope"
    assert main(["--db-root", str(tmp_path / "db"), "--strategies-root", str(missing)]) == 1


def test_first_run_seeds_a_paper_account(tmp_path: Path) -> None:
    assert main(["--db-root", str(tmp_path)]) == 0
    engine = create_engine_for_db(tmp_path / "platform.db")
    try:
        with Session(engine) as session:
            account = session.get(Account, "paper_1")
            assert account is not None
            assert account.account_type == "paper"
            assert account.initial_balance_usd == 100_000.0
    finally:
        engine.dispose()


def test_ensure_paper_account_never_overwrites(tmp_path: Path) -> None:
    from db.engines import make_prod_engines
    from modules.strategy_harness.bundled import ensure_paper_account

    engines = make_prod_engines(tmp_path)
    try:
        assert ensure_paper_account(engines.platform, initial_balance_usd=50_000.0) == "paper_1"
        assert ensure_paper_account(engines.platform, initial_balance_usd=10_000.0) == "paper_1"
        with Session(engines.platform) as session:
            assert session.get(Account, "paper_1").initial_balance_usd == 50_000.0
    finally:
        engines.dispose_all()
