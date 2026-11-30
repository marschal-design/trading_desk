"""May this machine be rebooted right now?

A reboot is the most destructive thing an operator script can do to a trading
platform, so the judgement is deliberately local and conservative:

  * it reads the platform's OWN journals DB (open trades, resting limit/stop
    orders) instead of asking a possibly-dead bus,
  * it treats an unreadable database as "unknown" — which blocks, never allows,
  * and it never reboots on its own: the caller decides what to do with the verdict.

The rationale for counting resting orders: they live at the broker, so a reboot
does not cancel them — they can fill while the machine is off, with nothing running
to manage the resulting position.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from sqlalchemy import inspect as sa_inspect
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from db.base import create_engine_for_db


@dataclass
class RebootVerdict:
    """The answer, plus the facts it was based on (so a log explains itself)."""

    safe: bool
    reasons: list[str] = field(default_factory=list)
    facts: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"safe": self.safe, "reasons": self.reasons, "facts": self.facts}


def _query(path: Path, table: str, column: str, where: str) -> tuple[int | None, list[str]]:
    """Count rows of `table` matching `where`; (None, error) when unreadable.

    A table that was never created is *not* an error: it means there is nothing to
    lose (an older DB simply predates that table). A **missing file**, however, is
    an error: it means we are looking at the wrong root, not at an empty account.
    Treating it as "0 open trades" let a reboot through with positions live.
    """
    if not path.exists():
        return None, [f"{path} not found"]
    engine = create_engine_for_db(path)
    try:
        if table not in sa_inspect(engine).get_table_names():
            return 0, []
        with engine.begin() as conn:
            rows = conn.execute(text(f'SELECT "{column}" FROM "{table}" WHERE {where}')).all()
        return len(rows), [str(row[0]) for row in rows[:10]]
    except SQLAlchemyError as exc:
        return None, [str(exc)]
    finally:
        engine.dispose()


def reboot_verdict(
    db_root: Path | str,
    *,
    crisis_lock_path: Path | str | None = None,
    ignore_open_trades: int = 0,
    allow_crisis: bool = False,
    allow_missing_journals: bool = False,
) -> RebootVerdict:
    """Decide whether stopping everything and rebooting loses nothing.

    `ignore_open_trades` exists for the paper-only case where a user accepts losing
    simulated positions; it never applies to demo/live trades. `allow_missing_journals`
    is the explicit opt-out for a machine that has never traded (a missing DB is
    otherwise read as "wrong root", which blocks).
    """
    db_root = Path(db_root)
    journals = db_root / "journals.db"
    lock = Path(crisis_lock_path) if crisis_lock_path else db_root / "crisis.lock"

    facts: dict[str, Any] = {
        "db_root": str(db_root),
        "journals_db": str(journals),
        "journals_present": journals.exists(),
        "crisis_lock_path": str(lock),
    }
    reasons: list[str] = []

    if lock.exists() and not allow_crisis:
        reasons.append(f"crisis lock is present ({lock}) — clear the crisis before rebooting")
    facts["crisis_active"] = lock.exists()

    if not journals.exists() and not allow_missing_journals:
        reasons.append(
            f"journals DB not found at {journals} — cannot prove there are no open "
            "trades (wrong --db-root? pass --allow-missing-journals if this machine "
            "has never traded)"
        )

    open_total, open_ids = _query(journals, "trades", "instance_id", "status = 'open'")
    facts["open_trades"] = open_total
    facts["open_trade_instances"] = sorted(set(open_ids))
    if open_total is None and journals.exists():
        reasons.append(
            f"cannot read {journals} ({open_ids[0] if open_ids else 'unknown error'}) — "
            "refusing to reboot while trade state is unknown"
        )
    elif open_total is not None and open_total > ignore_open_trades:
        reasons.append(
            f"{open_total} open trade(s) in the journals DB"
            + (f" ({', '.join(facts['open_trade_instances'])})" if open_ids else "")
        )

    pending_total, pending_err = _query(
        journals, "pending_orders", "ticket", "status IN ('pending', 'triggered')"
    )
    facts["pending_orders"] = pending_total
    if pending_total is None and journals.exists():
        reasons.append(
            f"cannot read pending orders from {journals} ({pending_err[0] if pending_err else 'unknown error'}) — "
            "refusing to reboot while resting orders are unknown"
        )
    elif pending_total is not None and pending_total > 0:
        reasons.append(
            f"{pending_total} resting limit/stop order(s) — they live at the broker and "
            "can fill while this machine is off"
        )

    return RebootVerdict(safe=not reasons, reasons=reasons, facts=facts)
