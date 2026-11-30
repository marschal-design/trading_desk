"""Tests for logging-module writers (no bus): event + audit."""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from audit.entry import ActionCategory, Actor, AuditSeverity
from audit.hash_chain import GENESIS_PREV_HASH, verify_chain
from db.factory import DBFactory
from db.models.logs import AuditLogEntry, LogEvent
from modules.logging_module.audit_writer import AuditWriter
from modules.logging_module.event_writer import EventWriter


@pytest.fixture
def logs_engine():
    factory = DBFactory()
    engine = factory.logs_engine()
    yield engine
    factory.dispose_all()


# ---------- EventWriter ----------


class TestEventWriter:
    def test_basic_write(self, logs_engine) -> None:
        w = EventWriter(logs_engine)
        eid = w.write(
            severity="info",
            source="test-source",
            event_type="test_event",
            message="hello",
            payload={"x": 1},
        )
        assert isinstance(eid, int)

        with Session(logs_engine) as s:
            row = s.scalars(select(LogEvent).where(LogEvent.event_id == eid)).one()
            assert row.severity == "info"
            assert row.source == "test-source"
            assert row.message == "hello"
            assert row.payload_json == {"x": 1}

    def test_denormalized_fields_persist(self, logs_engine) -> None:
        w = EventWriter(logs_engine)
        eid = w.write(
            severity="warn",
            source="test",
            event_type="trade_attempt",
            message="entry rejected",
            strategy_name="audusd-asia",
            account_id="ic-demo-001",
            correlation_id="trade-uuid-123",
        )
        with Session(logs_engine) as s:
            row = s.scalars(select(LogEvent).where(LogEvent.event_id == eid)).one()
            assert row.strategy_name == "audusd-asia"
            assert row.account_id == "ic-demo-001"
            assert row.correlation_id == "trade-uuid-123"

    def test_multiple_writes_increment_ids(self, logs_engine) -> None:
        w = EventWriter(logs_engine)
        ids = [
            w.write(severity="info", source="x", event_type="y", message=str(i)) for i in range(3)
        ]
        assert ids[0] < ids[1] < ids[2]


# ---------- AuditWriter ----------


class TestAuditWriter:
    @pytest.mark.asyncio
    async def test_first_write_has_genesis_prev_hash(self, logs_engine) -> None:
        w = AuditWriter(logs_engine)
        aid = await w.write(
            action_category=ActionCategory.SYSTEM,
            action_type="boot",
            severity=AuditSeverity.INFO,
            actor=Actor.SYSTEM,
        )
        with Session(logs_engine) as s:
            row = s.scalars(select(AuditLogEntry).where(AuditLogEntry.audit_id == aid)).one()
            assert row.prev_hash == GENESIS_PREV_HASH

    @pytest.mark.asyncio
    async def test_chain_links_correctly(self, logs_engine) -> None:
        w = AuditWriter(logs_engine)
        for i in range(5):
            await w.write(
                action_category=ActionCategory.SYSTEM,
                action_type=f"event-{i}",
                severity=AuditSeverity.INFO,
                actor=Actor.SYSTEM,
                context={"step": i},
            )

        # Reconstruct chain from DB and verify
        with Session(logs_engine) as s:
            rows = s.scalars(select(AuditLogEntry).order_by(AuditLogEntry.audit_id)).all()
            chain = [
                {
                    "ts_utc": r.ts_utc.isoformat(),
                    "action_category": r.action_category,
                    "action_type": r.action_type,
                    "severity": r.severity,
                    "actor": r.actor,
                    "target": r.target,
                    "context_json": r.context_json,
                    "correlation_id": r.correlation_id,
                    "account_type": r.account_type,
                    "prev_hash": r.prev_hash,
                }
                for r in rows
            ]

        ok, idx, reason = verify_chain(chain)
        assert ok, f"chain broken at {idx}: {reason}"

    @pytest.mark.asyncio
    async def test_concurrent_writes_serialized(self, logs_engine) -> None:
        """Audit chain integrity must hold under concurrent writes.
        Writer's asyncio.Lock + asyncio.to_thread should serialize.
        """
        w = AuditWriter(logs_engine)

        async def write_one(i: int) -> int:
            return await w.write(
                action_category=ActionCategory.SYSTEM,
                action_type=f"concurrent-{i}",
                severity=AuditSeverity.INFO,
                actor=Actor.SYSTEM,
            )

        ids = await asyncio.gather(*(write_one(i) for i in range(10)))
        assert len(set(ids)) == 10  # all unique

        with Session(logs_engine) as s:
            rows = s.scalars(select(AuditLogEntry).order_by(AuditLogEntry.audit_id)).all()
            chain = [
                {
                    "ts_utc": r.ts_utc.isoformat(),
                    "action_category": r.action_category,
                    "action_type": r.action_type,
                    "severity": r.severity,
                    "actor": r.actor,
                    "target": r.target,
                    "context_json": r.context_json,
                    "correlation_id": r.correlation_id,
                    "account_type": r.account_type,
                    "prev_hash": r.prev_hash,
                }
                for r in rows
            ]

        ok, idx, reason = verify_chain(chain)
        assert ok, f"concurrent chain broken at {idx}: {reason}"
