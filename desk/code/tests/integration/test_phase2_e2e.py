"""End-to-end Phase 2 integration: notification + crisis-module
together with Phase 1 modules.

Closes the dead-man's-switch loop:
  crisis-module triggered → crisis.lock written →
  credential-manager (already running) DENIES next get →
  audit + Telegram alert visible

Plus: persistence across credential-manager restart.

Phase 2 done criterium per BUILD_ORDER.md.
"""

from __future__ import annotations

import asyncio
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
from db.models.logs import AuditLogEntry
from modules.credential_manager.crisis_gate import CrisisGate
from modules.credential_manager.winglet import CredentialManagerWinglet
from modules.crisis_module.winglet import CrisisModuleWinglet
from modules.logging_module.winglet import LoggingModuleWinglet
from modules.notification_module.channel import (
    MockTelegramChannel,
    UIToastChannel,
)
from modules.notification_module.winglet import NotificationModuleWinglet

_TEST_PORT = 28780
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


# ---------- Test 1: end-to-end alert via notification ----------


@pytest.mark.asyncio
async def test_alert_published_via_notify_topic(factory) -> None:
    async with _running_server() as _:
        tg = MockTelegramChannel()
        ui = UIToastChannel()
        notif_w = NotificationModuleWinglet(channels=[tg, ui], bus_url=_TEST_URL)
        await notif_w.start()
        try:
            client = BusClient(name="test-publisher", url=_TEST_URL)
            await client.connect()
            try:
                await client.publish(
                    "notify.send",
                    {
                        "severity": "critical",
                        "title": "Test alert",
                        "body": "End-to-end check",
                        "source": "test-publisher",
                    },
                )
                await _wait_for(lambda: len(tg.sent) == 1, timeout=2.0)
                assert tg.sent[0].title == "Test alert"
                assert len(ui.queue) == 1
            finally:
                await client.close()
        finally:
            await notif_w.stop()


# ---------- Test 2: crisis trigger writes lockfile + cred-manager denies ----------


@pytest.mark.asyncio
async def test_crisis_loop_blocks_credential_manager(tmp_path, factory) -> None:
    """The cross-module loop:
    crisis-module activates → crisis.lock written →
    credential-manager (subscriber to crisis.lock via gate) → DENIED on get
    """
    async with _running_server() as _:
        lock_path = tmp_path / "crisis.lock"
        cred_engine = factory.credentials_engine()
        logs_engine = factory.logs_engine()

        # Wire credential-manager to the same lock_path
        cred_w = CredentialManagerWinglet(
            engine=cred_engine, bus_url=_TEST_URL, allow_dev_shim=True, allow_bus_get=True
        )
        cred_w.manager.crisis_gate = CrisisGate(lock_path=lock_path)

        log_w = LoggingModuleWinglet(engine=logs_engine, bus_url=_TEST_URL)
        crisis_w = CrisisModuleWinglet(lock_path=lock_path, bus_url=_TEST_URL)

        tg = MockTelegramChannel()
        ui = UIToastChannel()
        notif_w = NotificationModuleWinglet(channels=[tg, ui], bus_url=_TEST_URL)

        await log_w.start()
        await notif_w.start()
        await cred_w.start()
        await crisis_w.start()

        try:
            # Pre-store a credential
            client = BusClient(name="test-client", url=_TEST_URL)
            await client.connect()
            try:
                import base64

                # Store via bus
                resp_received: list[MessageEnvelope] = []

                async def on_resp(env: MessageEnvelope) -> None:
                    if env.sender != "test-client":
                        resp_received.append(env)

                await client.subscribe("**", on_resp)
                await asyncio.sleep(0.1)

                cid = str(uuid.uuid4())
                await client.publish(
                    "cred.store",
                    {
                        "key_name": "guarded_key",
                        "plaintext_b64": base64.b64encode(b"secret").decode("ascii"),
                    },
                    correlation_id=cid,
                )
                await _wait_for(
                    lambda: any(
                        e.topic == "cred.store.response" and e.correlation_id == cid
                        for e in resp_received
                    ),
                    timeout=2.0,
                )

                # Trigger crisis (kick_credentials writes lockfile)
                resp_received.clear()
                trigger_cid = str(uuid.uuid4())
                await client.publish(
                    "crisis.trigger",
                    {
                        "mode": "kick_credentials",
                        "reason": "integration test",
                        "confirmed": True,
                    },
                    correlation_id=trigger_cid,
                )

                # Wait for lockfile write + crisis.activated event
                await _wait_for(lock_path.exists, timeout=2.0)

                # Wait for telegram alert (CRITICAL)
                await _wait_for(lambda: len(tg.sent) >= 1, timeout=2.0)
                assert tg.sent[0].severity == "critical"
                assert "Crisis activated" in tg.sent[0].title

                # Now try to GET the credential — must be DENIED
                resp_received.clear()
                get_cid = str(uuid.uuid4())
                await client.publish(
                    "cred.get",
                    {"key_name": "guarded_key"},
                    correlation_id=get_cid,
                )
                await _wait_for(
                    lambda: any(
                        e.topic == "cred.get.response" and e.correlation_id == get_cid
                        for e in resp_received
                    ),
                    timeout=2.0,
                )
                resp = next(
                    e
                    for e in resp_received
                    if e.topic == "cred.get.response" and e.correlation_id == get_cid
                )
                assert resp.payload["ok"] is False
                assert resp.payload["error"]["code"] == "denied"

                # Audit chain should have CRISIS_ACTIVATED + CREDENTIAL_ACCESS_DENIED
                def has_both_audits() -> bool:
                    with Session(logs_engine) as s:
                        types = set(s.scalars(select(AuditLogEntry.action_type)).all())
                        return "CRISIS_ACTIVATED" in types and "CREDENTIAL_ACCESS_DENIED" in types

                await _wait_for(has_both_audits, timeout=2.0)
            finally:
                await client.close()
        finally:
            await crisis_w.stop()
            await cred_w.stop()
            await notif_w.stop()
            await log_w.stop()


# ---------- Test 3: crisis.lock persists across cred-manager restart ----------


@pytest.mark.asyncio
async def test_lockfile_persists_across_credential_manager_restart(tmp_path, factory) -> None:
    """Doctrine §13 dead-man's-switch: a credential-manager that boots
    AFTER crisis was triggered must still see the lock and deny.
    """
    async with _running_server() as _:
        lock_path = tmp_path / "crisis.lock"
        cred_engine = factory.credentials_engine()
        logs_engine = factory.logs_engine()

        # First cred-manager pre-stores
        cred_w1 = CredentialManagerWinglet(
            engine=cred_engine, bus_url=_TEST_URL, allow_dev_shim=True, allow_bus_get=True
        )
        cred_w1.manager.crisis_gate = CrisisGate(lock_path=lock_path)

        log_w = LoggingModuleWinglet(engine=logs_engine, bus_url=_TEST_URL)
        crisis_w = CrisisModuleWinglet(lock_path=lock_path, bus_url=_TEST_URL)
        tg = MockTelegramChannel()
        notif_w = NotificationModuleWinglet(channels=[tg], bus_url=_TEST_URL)

        await log_w.start()
        await notif_w.start()
        await cred_w1.start()
        await crisis_w.start()

        try:
            import base64

            client = BusClient(name="test-client", url=_TEST_URL)
            await client.connect()
            received: list[MessageEnvelope] = []

            async def on_msg(env: MessageEnvelope) -> None:
                if env.sender != "test-client":
                    received.append(env)

            await client.subscribe("**", on_msg)
            await asyncio.sleep(0.1)

            # Store
            await client.publish(
                "cred.store",
                {
                    "key_name": "persist_key",
                    "plaintext_b64": base64.b64encode(b"x").decode("ascii"),
                },
            )
            await _wait_for(
                lambda: any(e.topic == "cred.store.response" for e in received),
                timeout=2.0,
            )

            # Trigger crisis
            await client.publish(
                "crisis.trigger",
                {"mode": "nuclear", "reason": "test", "confirmed": True},
            )
            await _wait_for(lock_path.exists, timeout=2.0)

            # Stop cred-manager #1
            await cred_w1.stop()

            # Boot cred-manager #2 (simulating restart) with same engine + lock path
            cred_w2 = CredentialManagerWinglet(
                engine=cred_engine, bus_url=_TEST_URL, allow_dev_shim=True, allow_bus_get=True
            )
            cred_w2.manager.crisis_gate = CrisisGate(lock_path=lock_path)
            await cred_w2.start()

            try:
                # GET via the new winglet — must be DENIED because lockfile still exists
                received.clear()
                get_cid = str(uuid.uuid4())
                await client.publish(
                    "cred.get",
                    {"key_name": "persist_key"},
                    correlation_id=get_cid,
                )
                await _wait_for(
                    lambda: any(
                        e.topic == "cred.get.response" and e.correlation_id == get_cid
                        for e in received
                    ),
                    timeout=2.0,
                )
                resp = next(
                    e
                    for e in received
                    if e.topic == "cred.get.response" and e.correlation_id == get_cid
                )
                assert resp.payload["ok"] is False
                assert resp.payload["error"]["code"] == "denied"
            finally:
                await cred_w2.stop()
                await client.close()
        finally:
            await crisis_w.stop()
            await notif_w.stop()
            await log_w.stop()


# ---------- Test 4: clear with bad token rejected ----------


@pytest.mark.asyncio
async def test_clear_requires_resume_token(tmp_path, factory) -> None:
    async with _running_server() as _:
        lock_path = tmp_path / "crisis.lock"
        logs_engine = factory.logs_engine()

        log_w = LoggingModuleWinglet(engine=logs_engine, bus_url=_TEST_URL)
        crisis_w = CrisisModuleWinglet(lock_path=lock_path, bus_url=_TEST_URL)
        tg = MockTelegramChannel()
        notif_w = NotificationModuleWinglet(channels=[tg], bus_url=_TEST_URL)

        await log_w.start()
        await notif_w.start()
        await crisis_w.start()

        try:
            client = BusClient(name="test", url=_TEST_URL)
            await client.connect()
            try:
                # Activate first
                await client.publish(
                    "crisis.trigger",
                    {"mode": "nuclear", "reason": "test", "confirmed": True},
                )
                await _wait_for(lock_path.exists, timeout=2.0)

                # Clear with WRONG token — lockfile must remain
                await client.publish("crisis.clear", {"confirm_token": "wrong"})
                await asyncio.sleep(0.5)
                assert lock_path.exists()

                # Clear with right token
                await client.publish("crisis.clear", {"confirm_token": "RESUME"})
                await _wait_for(lambda: not lock_path.exists(), timeout=2.0)
            finally:
                await client.close()
        finally:
            await crisis_w.stop()
            await notif_w.stop()
            await log_w.stop()
