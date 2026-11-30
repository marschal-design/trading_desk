"""End-to-end Phase 1 integration: logging-module + credential-manager
running as winglets on the bus, exercising:

  1. credential-manager.store + get via bus messages
  2. logging-module captures heartbeats + audit events
  3. Crisis flow: crisis.lock → DENIED + audit entry written

Phase 1 done criterium per BUILD_ORDER.md.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import uuid
from collections.abc import AsyncIterator

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from bus.client import BusClient
from bus.message import MessageEnvelope
from bus.server import BusServer
from db.factory import DBFactory
from db.models.logs import AuditLogEntry, LogEvent
from modules.credential_manager.crisis_gate import CrisisGate
from modules.credential_manager.winglet import CredentialManagerWinglet
from modules.logging_module.winglet import LoggingModuleWinglet

_TEST_PORT = 28779
_TEST_URL = f"ws://127.0.0.1:{_TEST_PORT}"


@contextlib.asynccontextmanager
async def _running_server() -> AsyncIterator[BusServer]:
    server = BusServer(host="127.0.0.1", port=_TEST_PORT)
    await server.start()
    try:
        yield server
    finally:
        await server.stop()


async def _wait_for(predicate, timeout: float = 3.0, interval: float = 0.05) -> None:
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        if predicate():
            return
        await asyncio.sleep(interval)
    raise AssertionError(f"predicate did not become true within {timeout}s")


@pytest.fixture
def factory():
    f = DBFactory()
    yield f
    f.dispose_all()


# ---------- Helper for client request/response ----------


class _RequestResponseClient:
    """Simple bus client that sends a request and awaits the matching
    response by correlation_id.
    """

    def __init__(self, name: str, url: str = _TEST_URL) -> None:
        self.client = BusClient(name=name, url=url)
        self._pending: dict[str, asyncio.Future] = {}

    async def __aenter__(self):
        await self.client.connect()
        await self.client.subscribe("**", self._on_message)
        await asyncio.sleep(0.1)
        return self

    async def __aexit__(self, *exc):
        await self.client.close()

    async def _on_message(self, env: MessageEnvelope) -> None:
        # Ignore our own messages bouncing back via fanout
        if env.sender == self.client.name:
            return
        if env.correlation_id and env.correlation_id in self._pending:
            fut = self._pending[env.correlation_id]
            if not fut.done():
                fut.set_result(env)

    async def request(
        self,
        topic: str,
        payload: dict,
        *,
        timeout: float = 3.0,
    ) -> MessageEnvelope:
        cid = str(uuid.uuid4())
        fut: asyncio.Future = asyncio.get_event_loop().create_future()
        self._pending[cid] = fut
        try:
            await self.client.publish(topic, payload, correlation_id=cid)
            return await asyncio.wait_for(fut, timeout=timeout)
        finally:
            self._pending.pop(cid, None)


# ---------- Test 1: store + get via bus ----------


@pytest.mark.asyncio
async def test_credential_store_and_get_via_bus(tmp_path, factory) -> None:
    async with _running_server() as _:
        gate = CrisisGate(lock_path=tmp_path / "crisis.lock")
        cred_engine = factory.credentials_engine()
        logs_engine = factory.logs_engine()

        cred_w = CredentialManagerWinglet(
            engine=cred_engine,
            bus_url=_TEST_URL,
            allow_dev_shim=True,
            allow_bus_get=True,  # this file exercises the crisis gate via cred.get
        )
        cred_w.manager.crisis_gate = gate

        log_w = LoggingModuleWinglet(engine=logs_engine, bus_url=_TEST_URL)

        await cred_w.start()
        await log_w.start()

        try:
            async with _RequestResponseClient("test-client") as client:
                # Store
                secret = b"my-mt5-password"
                resp = await client.request(
                    "cred.store",
                    {
                        "key_name": "mt5_pass_demo1",
                        "plaintext_b64": base64.b64encode(secret).decode("ascii"),
                    },
                )
                assert resp.payload["ok"] is True
                assert resp.payload["result"]["credential_id"] > 0

                # Get
                resp = await client.request(
                    "cred.get",
                    {"key_name": "mt5_pass_demo1"},
                )
                assert resp.payload["ok"] is True
                retrieved = base64.b64decode(resp.payload["result"]["plaintext_b64"])
                assert retrieved == secret
        finally:
            await cred_w.stop()
            await log_w.stop()


# ---------- Test 2: audit entry written by logging-module ----------


@pytest.mark.asyncio
async def test_audit_entry_persisted(tmp_path, factory) -> None:
    async with _running_server() as _:
        gate = CrisisGate(lock_path=tmp_path / "crisis.lock")
        cred_engine = factory.credentials_engine()
        logs_engine = factory.logs_engine()

        cred_w = CredentialManagerWinglet(
            engine=cred_engine,
            bus_url=_TEST_URL,
            allow_dev_shim=True,
            allow_bus_get=True,  # this file exercises the crisis gate via cred.get
        )
        cred_w.manager.crisis_gate = gate

        log_w = LoggingModuleWinglet(engine=logs_engine, bus_url=_TEST_URL)

        await cred_w.start()
        await log_w.start()

        try:
            async with _RequestResponseClient("test-client") as client:
                # Store creates audit entry
                resp = await client.request(
                    "cred.store",
                    {
                        "key_name": "audit_test_key",
                        "plaintext_b64": base64.b64encode(b"data").decode("ascii"),
                    },
                )
                assert resp.payload["ok"] is True

                # Wait for logging-module to persist the audit
                def has_audit_entry() -> bool:
                    with Session(logs_engine) as s:
                        rows = s.scalars(
                            select(AuditLogEntry).where(
                                AuditLogEntry.action_type == "CREDENTIAL_STORED"
                            )
                        ).all()
                        return len(rows) >= 1

                await _wait_for(has_audit_entry)

                with Session(logs_engine) as s:
                    row = s.scalars(
                        select(AuditLogEntry).where(
                            AuditLogEntry.action_type == "CREDENTIAL_STORED"
                        )
                    ).first()
                    assert row is not None
                    assert row.target == "audit_test_key"
                    assert row.action_category == "permission"
        finally:
            await cred_w.stop()
            await log_w.stop()


# ---------- Test 3: Crisis flow → DENIED + audit ----------


@pytest.mark.asyncio
async def test_crisis_flow_denies_and_audits(tmp_path, factory) -> None:
    async with _running_server() as _:
        gate = CrisisGate(lock_path=tmp_path / "crisis.lock")
        cred_engine = factory.credentials_engine()
        logs_engine = factory.logs_engine()

        cred_w = CredentialManagerWinglet(
            engine=cred_engine,
            bus_url=_TEST_URL,
            allow_dev_shim=True,
            allow_bus_get=True,  # this file exercises the crisis gate via cred.get
        )
        cred_w.manager.crisis_gate = gate

        log_w = LoggingModuleWinglet(engine=logs_engine, bus_url=_TEST_URL)

        await cred_w.start()
        await log_w.start()

        try:
            async with _RequestResponseClient("test-client") as client:
                # Pre-store a credential
                await client.request(
                    "cred.store",
                    {
                        "key_name": "guarded_key",
                        "plaintext_b64": base64.b64encode(b"secret").decode("ascii"),
                    },
                )

                # Activate crisis
                gate.lock_for_test()
                assert gate.is_locked()

                # GET should return DENIED
                resp = await client.request(
                    "cred.get",
                    {"key_name": "guarded_key"},
                )
                assert resp.payload["ok"] is False
                assert resp.payload["error"]["code"] == "denied"

                # Audit entry written
                def has_denied_audit() -> bool:
                    with Session(logs_engine) as s:
                        rows = s.scalars(
                            select(AuditLogEntry).where(
                                AuditLogEntry.action_type == "CREDENTIAL_ACCESS_DENIED"
                            )
                        ).all()
                        return len(rows) >= 1

                await _wait_for(has_denied_audit)
                with Session(logs_engine) as s:
                    denied_row = s.scalars(
                        select(AuditLogEntry).where(
                            AuditLogEntry.action_type == "CREDENTIAL_ACCESS_DENIED"
                        )
                    ).first()
                    assert denied_row is not None
                    assert denied_row.severity == "critical"
                    assert denied_row.target == "guarded_key"
        finally:
            gate.unlock_for_test()
            await cred_w.stop()
            await log_w.stop()


# ---------- Test 4: Heartbeat events captured by logging-module ----------


@pytest.mark.asyncio
async def test_heartbeats_captured_in_events(tmp_path, factory) -> None:
    async with _running_server() as _:
        cred_engine = factory.credentials_engine()
        logs_engine = factory.logs_engine()

        cred_w = CredentialManagerWinglet(
            engine=cred_engine,
            bus_url=_TEST_URL,
            allow_dev_shim=True,
            allow_bus_get=True,  # this file exercises the crisis gate via cred.get
        )
        cred_w.heartbeat_interval_s = 0.1  # fast for test

        log_w = LoggingModuleWinglet(engine=logs_engine, bus_url=_TEST_URL)

        await log_w.start()  # log-module first so it can subscribe
        await asyncio.sleep(0.1)
        await cred_w.start()

        try:
            # Wait for several heartbeats to be persisted
            def has_heartbeats() -> bool:
                with Session(logs_engine) as s:
                    rows = s.scalars(
                        select(LogEvent).where(LogEvent.event_type == "heartbeat")
                    ).all()
                    return len(rows) >= 2

            await _wait_for(has_heartbeats, timeout=2.0)
        finally:
            await cred_w.stop()
            await log_w.stop()
