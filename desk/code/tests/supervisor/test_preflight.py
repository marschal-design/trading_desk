"""Reboot preflight: local, conservative, and it must never allow on ignorance."""

from __future__ import annotations

from pathlib import Path

from sqlalchemy import create_engine, text

from runtime.preflight import reboot_verdict


def _journals(path: Path, *, trades: list[tuple[str, str]] = (), pending: int = 0) -> None:
    """Minimal journals-shaped DB: only the columns the preflight reads."""
    engine = create_engine(f"sqlite:///{path}")
    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "CREATE TABLE IF NOT EXISTS trades "
                    "(trade_id TEXT PRIMARY KEY, instance_id TEXT, status TEXT)"
                )
            )
            conn.execute(
                text(
                    "CREATE TABLE IF NOT EXISTS pending_orders "
                    "(ticket INTEGER PRIMARY KEY, status TEXT)"
                )
            )
            for trade_id, instance_id in trades:
                conn.execute(
                    text(
                        "INSERT INTO trades (trade_id, instance_id, status) VALUES (:t, :i, 'open')"
                    ),
                    {"t": trade_id, "i": instance_id},
                )
            for ticket in range(pending):
                conn.execute(
                    text("INSERT INTO pending_orders (ticket, status) VALUES (:t, 'pending')"),
                    {"t": ticket + 1},
                )
    finally:
        engine.dispose()


def test_missing_journals_blocks_by_default(tmp_path: Path) -> None:
    """A missing DB means "wrong root", not "nothing to lose" (audit C4)."""
    verdict = reboot_verdict(tmp_path)
    assert verdict.safe is False
    assert verdict.facts["journals_present"] is False
    assert any("not found" in reason for reason in verdict.reasons)


def test_missing_journals_can_be_allowed_explicitly(tmp_path: Path) -> None:
    verdict = reboot_verdict(tmp_path, allow_missing_journals=True)
    assert verdict.safe is True
    assert verdict.facts["journals_present"] is False


def test_open_trade_blocks_the_reboot(tmp_path: Path) -> None:
    _journals(tmp_path / "journals.db", trades=[("t1", "dummy.9999.paper_1.run1")])

    verdict = reboot_verdict(tmp_path)

    assert verdict.safe is False
    assert "1 open trade(s)" in verdict.reasons[0]
    assert verdict.facts["open_trade_instances"] == ["dummy.9999.paper_1.run1"]


def test_resting_orders_block_because_they_survive_at_the_broker(tmp_path: Path) -> None:
    _journals(tmp_path / "journals.db", pending=2)

    verdict = reboot_verdict(tmp_path)

    assert verdict.safe is False
    assert "2 resting limit/stop order(s)" in verdict.reasons[0]


def test_crisis_lock_blocks_unless_explicitly_allowed(tmp_path: Path) -> None:
    _journals(tmp_path / "journals.db")  # isolate the crisis dimension from the DB check
    (tmp_path / "crisis.lock").write_text("{}", encoding="utf-8")

    blocked = reboot_verdict(tmp_path)
    allowed = reboot_verdict(tmp_path, allow_crisis=True)

    assert blocked.safe is False
    assert "crisis lock" in blocked.reasons[0]
    assert allowed.safe is True


def test_paper_trades_can_be_tolerated_explicitly(tmp_path: Path) -> None:
    _journals(tmp_path / "journals.db", trades=[("t1", "paper.1")])

    verdict = reboot_verdict(tmp_path, ignore_open_trades=1)

    assert verdict.safe is True


def test_unreadable_journals_blocks_instead_of_allowing(tmp_path: Path) -> None:
    (tmp_path / "journals.db").write_bytes(b"this is not a database")

    verdict = reboot_verdict(tmp_path)

    assert verdict.safe is False
    assert any("cannot read" in reason for reason in verdict.reasons)


def test_a_missing_table_means_nothing_to_lose(tmp_path: Path) -> None:
    """An older DB may predate the pending_orders table; that is not corruption."""
    engine = create_engine(f"sqlite:///{tmp_path / 'journals.db'}")
    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "CREATE TABLE trades (trade_id TEXT PRIMARY KEY, instance_id TEXT, status TEXT)"
                )
            )
    finally:
        engine.dispose()

    verdict = reboot_verdict(tmp_path)

    assert verdict.safe is True
    assert verdict.facts["pending_orders"] == 0
