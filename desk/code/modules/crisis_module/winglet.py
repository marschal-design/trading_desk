"""CrisisModuleWinglet — bus interface to crisis-module.

Subscriptions (commands; every one replies on `<topic>.response`):
  - crisis.trigger    payload: {mode: kill_all|kick_credentials|nuclear,
                                 reason: str, confirmed: bool}
  - crisis.clear      payload: {confirm_token: "RESUME"}
                       (caller must dual-confirm; token guards against
                        accidental clears)

Publications (on activation):
  - crisis.activated      → notification-module routes CRITICAL alert
  - crisis.kill_all       → when the mode closes positions (fan-out: paper-trader,
                            broker-bridge, orchestrator, prop/demo gate, UI)
  - terminal.force_close_all  (when mode requires)
  - logs.audit            → CRITICAL audit entry

Publications (on clear):
  - crisis.cleared        → notification-module routes WARN alert
  - logs.audit            → WARN audit entry

There is exactly ONE way to trigger a crisis (`crisis.trigger`) and ONE way to
clear it (`crisis.clear`). The UI and Telegram both use these; `crisis.kill_all`
is an event the crisis module publishes, never a command callers send.
"""

from __future__ import annotations

import logging
from pathlib import Path

from bus.message import MessageEnvelope
from bus.rpc import (
    ERR_BAD_REQUEST,
    ERR_DENIED,
    ERR_INTERNAL,
    error_payload,
    ok_payload,
    reply_topic,
)
from winglets.base import BaseWinglet

from .modes import CrisisMode
from .module import CrisisModule

_log = logging.getLogger(__name__)


_CLEAR_TOKEN = "RESUME"


class CrisisModuleWinglet(BaseWinglet):
    name = "crisis-module"

    def __init__(
        self,
        *,
        lock_path: Path,
        bus_url: str = "ws://127.0.0.1:7777",
    ) -> None:
        super().__init__(bus_url=bus_url)
        self.crisis = CrisisModule(lock_path=lock_path)

    async def on_start(self) -> None:
        await self.subscribe("crisis.trigger")
        await self.subscribe("crisis.clear")

    async def on_message(self, envelope: MessageEnvelope) -> None:
        if envelope.topic == "crisis.trigger":
            await self._handle_trigger(envelope)
        elif envelope.topic == "crisis.clear":
            await self._handle_clear(envelope)

    # ---------- Handlers ----------

    async def _handle_trigger(self, envelope: MessageEnvelope) -> None:
        p = envelope.payload
        mode_str = p.get("mode")
        reason = p.get("reason", "no reason given")
        confirmed = p.get("confirmed", False)
        cid = envelope.correlation_id

        if not confirmed:
            # Auto-triggers MUST set confirmed=True. Manual triggers from
            # UI have already passed dual-confirm. This guard catches
            # accidental publishes.
            await self._publish_audit(
                action_type="CRISIS_TRIGGER_REJECTED_UNCONFIRMED",
                severity="warn",
                correlation_id=cid,
                target=mode_str,
                context={"reason": reason, "sender": envelope.sender},
            )
            await self._reply_error(
                envelope,
                ERR_DENIED,
                "trigger rejected: confirmed=true is required",
            )
            return

        try:
            mode = CrisisMode(mode_str)
        except ValueError:
            await self._publish_audit(
                action_type="CRISIS_TRIGGER_INVALID_MODE",
                severity="warn",
                correlation_id=cid,
                target=mode_str,
                context={"valid_modes": [m.value for m in CrisisMode]},
            )
            await self._reply_error(
                envelope,
                ERR_BAD_REQUEST,
                f"invalid mode {mode_str!r}; expected one of {[m.value for m in CrisisMode]}",
            )
            return

        try:
            result = self.crisis.activate(mode=mode, reason=reason)
        except Exception as e:  # noqa: BLE001 — the caller must hear about this
            _log.exception("crisis activate failed")
            await self._reply_error(envelope, ERR_INTERNAL, str(e))
            return

        # Audit FIRST (so the trail exists even if next steps fail)
        await self._publish_audit(
            action_type="CRISIS_ACTIVATED",
            severity="critical",
            correlation_id=cid,
            target=mode.value,
            context={
                "reason": reason,
                "lockfile_written": result.lockfile_written,
                "force_close_required": result.force_close_required,
                "sender": envelope.sender,
            },
        )

        # Publish activation event (notification-module routes critical alert)
        await self.publish(
            "crisis.activated",
            {
                "mode": mode.value,
                "reason": reason,
                "lockfile_written": result.lockfile_written,
            },
            correlation_id=cid,
        )

        # Fan out the position-closing event the execution winglets subscribe to.
        # Without this a crisis.trigger would only write a lockfile and never
        # flatten anything.
        if result.force_close_required:
            await self.publish(
                "crisis.kill_all",
                {"mode": mode.value, "reason": reason, "source": self.name},
                correlation_id=cid,
            )
            await self.publish(
                "terminal.force_close_all",
                {"reason": f"crisis: {mode.value}"},
                correlation_id=cid,
            )

        # Send notification (CRITICAL severity → Telegram + UI + sound)
        await self.publish(
            "notify.send",
            {
                "severity": "critical",
                "title": f"Crisis activated: {mode.value}",
                "body": f"Reason: {reason}. Lockfile written: {result.lockfile_written}.",
                "source": self.name,
            },
            correlation_id=cid,
        )

        await self.publish(
            reply_topic(envelope.topic),
            ok_payload(
                {
                    "mode": mode.value,
                    "lockfile_written": result.lockfile_written,
                    "force_close_required": result.force_close_required,
                },
                correlation_id=cid,
            ),
            correlation_id=cid,
        )

    async def _handle_clear(self, envelope: MessageEnvelope) -> None:
        p = envelope.payload
        token = p.get("confirm_token")
        cid = envelope.correlation_id
        if token != _CLEAR_TOKEN:
            await self._publish_audit(
                action_type="CRISIS_CLEAR_REJECTED_BAD_TOKEN",
                severity="warn",
                correlation_id=cid,
                target=None,
                context={"sender": envelope.sender},
            )
            await self._reply_error(
                envelope, ERR_DENIED, "clear rejected: confirm_token must be 'RESUME'"
            )
            return

        try:
            meta = self.crisis.clear()
        except Exception as e:  # noqa: BLE001
            _log.exception("crisis clear failed")
            await self._reply_error(envelope, ERR_INTERNAL, str(e))
            return

        if meta is None:
            await self._publish_audit(
                action_type="CRISIS_CLEAR_NO_LOCK_PRESENT",
                severity="info",
                correlation_id=cid,
                target=None,
                context={"sender": envelope.sender},
            )
            await self.publish(
                reply_topic(envelope.topic),
                ok_payload({"cleared": False, "reason": "no_crisis_lock"}, correlation_id=cid),
                correlation_id=cid,
            )
            return

        await self._publish_audit(
            action_type="CRISIS_CLEARED",
            severity="warn",
            correlation_id=cid,
            target=str(meta.get("mode")),
            context={"prior_metadata": meta, "sender": envelope.sender},
        )
        await self.publish(
            "crisis.cleared",
            {"prior_metadata": meta},
            correlation_id=cid,
        )
        await self.publish(
            "notify.send",
            {
                "severity": "warn",
                "title": "Crisis cleared",
                "body": f"Crisis lockfile removed. Prior mode: {meta.get('mode')}.",
                "source": self.name,
            },
            correlation_id=cid,
        )
        await self.publish(
            reply_topic(envelope.topic),
            ok_payload({"cleared": True, "prior_metadata": meta}, correlation_id=cid),
            correlation_id=cid,
        )

    async def _reply_error(self, envelope: MessageEnvelope, code: str, message: str) -> None:
        await self.publish(
            reply_topic(envelope.topic),
            error_payload(code, message, correlation_id=envelope.correlation_id),
            correlation_id=envelope.correlation_id,
        )

    # ---------- Audit helper ----------

    async def _publish_audit(
        self,
        *,
        action_type: str,
        severity: str,
        correlation_id: str | None,
        target: str | None,
        context: dict,
    ) -> None:
        await self.publish(
            "logs.audit",
            {
                "action_category": "system",
                "action_type": action_type,
                "severity": severity,
                "actor": "system",
                "target": target,
                "context_json": context,
            },
            correlation_id=correlation_id,
        )
