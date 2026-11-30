"""AccountStateWriter (Phase 10.E) — brain-side account.state → analytics.db.

on_message is pure persistence (no bus publish), so these construct the winglet
without a bus and drive it directly with MessageEnvelopes.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from bus.message import MessageEnvelope
from db.base import AnalyticsBase, create_engine_for_db
from db.models import AccountStateSnapshot as Row
from modules.account_state.models import AccountSnapshot, snapshot_from_payload
from modules.account_state.persister import AccountStateWriter
from modules.account_state.winglet import _snapshot_to_payload


@pytest.fixture
def engine(tmp_path: Path):
    eng = create_engine_for_db(tmp_path / "analytics.db")
    AnalyticsBase.metadata.create_all(eng)
    yield eng
    eng.dispose()


def _snap(
    *, account_id="ic_demo_5", ts: datetime, equity=100_000.0, balance=100_000.0, trigger="poll"
) -> AccountSnapshot:
    return AccountSnapshot(
        account_id=account_id,
        ts_utc=ts,
        balance=balance,
        equity=equity,
        margin=0.0,
        free_margin=equity,
        margin_level_pct=0.0,
        floating_pnl_usd=equity - balance,
        peak_equity_all_time=max(equity, balance),
        initial_balance=balance,
        trigger=trigger,
    )


def _env(snap: AccountSnapshot, *, topic: str | None = None) -> MessageEnvelope:
    return MessageEnvelope(
        topic=topic or f"account.state.{snap.account_id}",
        payload=_snapshot_to_payload(snap),
        sender="test",
        correlation_id=None,
    )


def _rows(engine, account_id="ic_demo_5") -> list[Row]:
    with Session(engine) as s:
        return list(
            s.execute(select(Row).where(Row.account_id == account_id).order_by(Row.ts_utc))
            .scalars()
            .all()
        )


def test_snapshot_payload_round_trip() -> None:
    """snapshot_from_payload is the exact inverse of _snapshot_to_payload."""
    ts = datetime(2026, 6, 4, 12, 0, tzinfo=UTC)
    snap = _snap(ts=ts, equity=99_500.0, balance=100_000.0, trigger="trade_open")
    back = snapshot_from_payload(_snapshot_to_payload(snap))
    assert back.account_id == snap.account_id
    assert back.equity == snap.equity
    assert back.balance == snap.balance
    assert back.initial_balance == snap.initial_balance
    assert back.trigger == "trade_open"
    assert back.ts_utc == ts


@pytest.mark.asyncio
async def test_persists_poll_snapshot(engine) -> None:
    wg = AccountStateWriter(analytics_engine=engine)
    ts = datetime(2026, 6, 4, 12, 0, tzinfo=UTC)
    await wg.on_message(_env(_snap(ts=ts, equity=100_000.0)))
    rows = _rows(engine)
    assert len(rows) == 1
    assert rows[0].equity == 100_000.0
    assert rows[0].trigger == "poll"


@pytest.mark.asyncio
async def test_throttles_polls_within_interval(engine) -> None:
    wg = AccountStateWriter(analytics_engine=engine, min_persist_interval_s=60.0)
    base = datetime(2026, 6, 4, 12, 0, tzinfo=UTC)
    await wg.on_message(_env(_snap(ts=base, equity=100_000.0)))  # persisted (first)
    await wg.on_message(_env(_snap(ts=base + timedelta(seconds=30), equity=99_900.0)))  # throttled
    assert len(_rows(engine)) == 1
    await wg.on_message(_env(_snap(ts=base + timedelta(seconds=70), equity=99_800.0)))  # persisted
    rows = _rows(engine)
    assert len(rows) == 2
    assert rows[-1].equity == 99_800.0


@pytest.mark.asyncio
async def test_event_trigger_always_persists(engine) -> None:
    wg = AccountStateWriter(analytics_engine=engine, min_persist_interval_s=60.0)
    base = datetime(2026, 6, 4, 12, 0, tzinfo=UTC)
    await wg.on_message(_env(_snap(ts=base, equity=100_000.0)))  # poll, persisted
    # 1s later — within throttle window, but it's an EVENT → must persist
    await wg.on_message(
        _env(_snap(ts=base + timedelta(seconds=1), equity=99_000.0, trigger="trade_close"))
    )
    rows = _rows(engine)
    assert len(rows) == 2
    assert rows[-1].trigger == "trade_close"


@pytest.mark.asyncio
async def test_ignores_refresh_request_topic(engine) -> None:
    wg = AccountStateWriter(analytics_engine=engine)
    env = MessageEnvelope(
        topic="account.state.refresh.ic_demo_5",
        payload={},  # refresh request — not a snapshot
        sender="test",
        correlation_id=None,
    )
    await wg.on_message(env)  # must NOT crash and NOT persist
    assert _rows(engine) == []


@pytest.mark.asyncio
async def test_malformed_payload_no_crash(engine) -> None:
    wg = AccountStateWriter(analytics_engine=engine)
    env = MessageEnvelope(
        topic="account.state.ic_demo_5",
        payload={"account_id": "ic_demo_5"},  # missing required keys
        sender="test",
        correlation_id=None,
    )
    await wg.on_message(env)  # caught + logged, no raise
    assert _rows(engine) == []
