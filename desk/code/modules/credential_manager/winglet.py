"""CredentialManagerWinglet — bus-facing winglet for credential-manager.

Commands (canonical reply on `<topic>.response`, see bus/rpc.py):
  - cred.store     payload: {"key_name": str, "plaintext_b64": str}
                                                   result: {key_name, credential_id}
  - cred.revoke    payload: {"key_name": str}      result: {key_name, revoked_count}
  - cred.has_active payload: {"key_name": str}     result: {key_name, present}
  - cred.list      payload: {}                     result: {key_names: [str]}
  - cred.get       payload: {"key_name": str}      result: {key_name, plaintext_b64}
                   **OFF BY DEFAULT** (`allow_bus_get=True` to enable). The reply
                   goes to the shared `<topic>.response` topic, so enabling it lets
                   any connected client read plaintext secrets and lets every
                   subscriber harvest the replies. In-process consumers should use
                   `CredentialManager.get()` instead.

DENIED responses (crisis lock) are also published as audit-style events
via logs.audit topic so the logging-module records them.
"""

from __future__ import annotations

import base64
import logging
from typing import Any

from sqlalchemy import Engine

from bus.message import MessageEnvelope
from bus.rpc import (
    ERR_DENIED,
    ERR_INTERNAL,
    ERR_NOT_FOUND,
    error_payload,
    ok_payload,
    reply_topic,
)
from winglets.base import BaseWinglet

from .crisis_gate import CrisisGate
from .module import (
    CredentialAccessDenied,
    CredentialManager,
    ForbiddenKeyError,
)

_log = logging.getLogger(__name__)


class CredentialManagerWinglet(BaseWinglet):
    """Bus-facing wrapper around CredentialManager."""

    name = "credential-manager"

    def __init__(
        self,
        *,
        engine: Engine,
        bus_url: str = "ws://127.0.0.1:7777",
        allow_dev_shim: bool = False,
        crisis_gate: CrisisGate | None = None,
        allow_bus_get: bool = False,
    ) -> None:
        super().__init__(bus_url=bus_url)
        self.manager = CredentialManager(
            engine=engine, crisis_gate=crisis_gate, allow_dev_shim=allow_dev_shim
        )
        # Plaintext retrieval over a broadcast reply topic is opt-in (audit H1).
        self.allow_bus_get = allow_bus_get

    async def on_start(self) -> None:
        if self.allow_bus_get:
            await self.subscribe("cred.get")
        await self.subscribe("cred.store")
        await self.subscribe("cred.revoke")
        await self.subscribe("cred.has_active")
        await self.subscribe("cred.list")

    async def on_message(self, envelope: MessageEnvelope) -> None:
        topic = envelope.topic
        cid = envelope.correlation_id
        try:
            if topic == "cred.get":
                await self._handle_get(envelope, cid)
            elif topic == "cred.store":
                await self._handle_store(envelope, cid)
            elif topic == "cred.revoke":
                await self._handle_revoke(envelope, cid)
            elif topic == "cred.has_active":
                await self._handle_has_active(envelope, cid)
            elif topic == "cred.list":
                await self._handle_list(envelope, cid)
        except CredentialAccessDenied as e:
            await self._reply_error(topic, cid, ERR_DENIED, str(e), e.context)
            await self._publish_audit(
                action_type="CREDENTIAL_ACCESS_DENIED",
                severity="critical",
                correlation_id=cid,
                target=envelope.payload.get("key_name"),
                context=e.context,
            )
        except ForbiddenKeyError as e:
            await self._reply_error(topic, cid, "forbidden", str(e), e.context)
        except KeyError as e:
            await self._reply_error(topic, cid, ERR_NOT_FOUND, str(e), {})
        except Exception as e:  # noqa: BLE001 — boundary
            await self._reply_error(topic, cid, ERR_INTERNAL, str(e), {})

    # ---------- Handlers ----------

    async def _handle_get(self, envelope: MessageEnvelope, cid: str | None) -> None:
        key_name = envelope.payload["key_name"]
        plaintext = self.manager.get(key_name)
        await self._reply_ok(
            envelope.topic,
            cid,
            {
                "key_name": key_name,
                "plaintext_b64": base64.b64encode(plaintext).decode("ascii"),
            },
        )

    async def _handle_store(self, envelope: MessageEnvelope, cid: str | None) -> None:
        key_name = envelope.payload["key_name"]
        plaintext_b64 = envelope.payload["plaintext_b64"]
        plaintext = base64.b64decode(plaintext_b64)
        credential_id = self.manager.store(key_name, plaintext)
        await self._reply_ok(
            envelope.topic, cid, {"key_name": key_name, "credential_id": credential_id}
        )
        await self._publish_audit(
            action_type="CREDENTIAL_STORED",
            severity="info",
            correlation_id=cid,
            target=key_name,
            context={"credential_id": credential_id},
        )

    async def _handle_revoke(self, envelope: MessageEnvelope, cid: str | None) -> None:
        key_name = envelope.payload["key_name"]
        count = self.manager.revoke(key_name)
        await self._reply_ok(envelope.topic, cid, {"key_name": key_name, "revoked_count": count})
        await self._publish_audit(
            action_type="CREDENTIAL_REVOKED",
            severity="warn",
            correlation_id=cid,
            target=key_name,
            context={"revoked_count": count},
        )

    async def _handle_has_active(self, envelope: MessageEnvelope, cid: str | None) -> None:
        key_name = envelope.payload["key_name"]
        present = self.manager.has_active(key_name)
        await self._reply_ok(envelope.topic, cid, {"key_name": key_name, "present": present})

    async def _handle_list(self, envelope: MessageEnvelope, cid: str | None) -> None:
        key_names = self.manager.list_key_names()
        await self._reply_ok(envelope.topic, cid, {"key_names": key_names})

    # ---------- Reply + audit helpers ----------

    async def _reply_ok(self, topic: str, cid: str | None, result: dict[str, Any]) -> None:
        await self.publish(
            reply_topic(topic),
            ok_payload(result, correlation_id=cid),
            correlation_id=cid,
        )

    async def _reply_error(
        self,
        topic: str,
        cid: str | None,
        code: str,
        message: str,
        context: dict[str, Any],
    ) -> None:
        await self.publish(
            reply_topic(topic),
            error_payload(code, message, detail=context or None, correlation_id=cid),
            correlation_id=cid,
        )

    async def _publish_audit(
        self,
        *,
        action_type: str,
        severity: str,
        correlation_id: str | None,
        target: str | None,
        context: dict[str, Any],
    ) -> None:
        """Publish to audit topic; logging-module subscribes + writes to DB."""
        await self.publish(
            "logs.audit",
            {
                "action_category": "permission",
                "action_type": action_type,
                "severity": severity,
                "actor": "system",
                "target": target,
                "context_json": context,
            },
            correlation_id=correlation_id,
        )
