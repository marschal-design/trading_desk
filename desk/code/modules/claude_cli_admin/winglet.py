"""ClaudeCliAdminWinglet — runs audit cycle on schedule + exposes chat gateway.

MVP scope (Phase 5 kickoff):
  ✅ Role 1 — periodic audit cron (default 24h)
  ✅ Role 4 — user chat gateway (one-shot Q&A)
  ⏳ Role 2 watchdog + Role 3 spawn-on-crash → MUSTDO post-MVP

Per BUS_TOPICS.md:
  - SUBSCRIBES `claude_admin.audit.run_now` → trigger immediate audit
  - SUBSCRIBES `claude_admin.chat.<correlation_id>` → one-shot chat
  - PUBLISHES `claude_admin.chat.response.<correlation_id>` with response
  - PUBLISHES `analytics.audit_findings.created` when audit writes
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy.engine import Engine

from bus.message import MessageEnvelope
from modules.analytics import FindingsStore
from winglets.base import BaseWinglet

from .audit import DEFAULT_AUDIT_INTERVAL_S, AuditCycle
from .chat import UserChatGateway
from .cli import ClaudeCliRunner

_log = logging.getLogger(__name__)


class ClaudeCliAdminWinglet(BaseWinglet):
    name = "claude-cli-admin"

    def __init__(
        self,
        *,
        platform_engine: Engine,
        logs_engine: Engine,
        analytics_engine: Engine,
        runner: ClaudeCliRunner | None = None,
        bus_url: str = "ws://127.0.0.1:7777",
        audit_interval_s: float = DEFAULT_AUDIT_INTERVAL_S,
        crisis_lock_path: Path | None = None,
    ) -> None:
        super().__init__(bus_url=bus_url)
        self.findings_store = FindingsStore(analytics_engine)
        self.audit_cycle = AuditCycle(
            platform_engine=platform_engine,
            logs_engine=logs_engine,
            analytics_engine=analytics_engine,
            findings_store=self.findings_store,
            crisis_lock_path=crisis_lock_path,
            interval_s=audit_interval_s,
        )
        self.runner = runner  # may be None for chat-disabled mode
        self.chat = UserChatGateway(runner) if runner is not None else None
        self.audit_interval_s = audit_interval_s
        self._stop_event = asyncio.Event()
        self._audit_loop_task: asyncio.Task | None = None

    async def on_start(self) -> None:
        await self.subscribe("claude_admin.audit.run_now")
        await self.subscribe("claude_admin.chat.**")
        self._stop_event.clear()
        self._audit_loop_task = asyncio.create_task(self._audit_loop())

    async def on_stop(self) -> None:
        self._stop_event.set()
        if self._audit_loop_task is not None:
            self._audit_loop_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._audit_loop_task
            self._audit_loop_task = None

    async def on_message(self, envelope: MessageEnvelope) -> None:
        topic = envelope.topic
        if topic == "claude_admin.audit.run_now":
            await self._run_audit_once()
        elif topic.startswith("claude_admin.chat."):
            correlation_id = topic[len("claude_admin.chat.") :]
            # Don't recurse on our own response topic
            if correlation_id.startswith("response."):
                return
            await self._handle_chat(correlation_id, envelope.payload)

    # ---------- Audit cron ----------

    async def _audit_loop(self) -> None:
        # First run shortly after boot (5s grace for other winglets to settle)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._stop_event.wait(), timeout=5.0)
        if self._stop_event.is_set():
            return
        await self._run_audit_once()
        try:
            while not self._stop_event.is_set():
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._stop_event.wait(), timeout=self.audit_interval_s)
                if self._stop_event.is_set():
                    break
                await self._run_audit_once()
        except asyncio.CancelledError:
            raise

    async def _run_audit_once(self) -> None:
        try:
            results = await asyncio.to_thread(self.audit_cycle.run_once)
        except Exception as e:  # noqa: BLE001
            _log.warning("audit_cycle run_once failed: %s", e)
            return
        if not results:
            return
        await self.publish(
            "analytics.audit_findings.created",
            {
                "source_module": "claude-cli-admin",
                "ts_utc": datetime.now(tz=UTC).isoformat(),
                "count": len(results),
            },
        )
        # Role 1 → operator alert (feedback_alerts_not_logs): summarize the new findings so
        # they reach the operator (warn/critical route to Telegram; info stays UI-only).
        n_crit = sum(1 for r in results if str(r.severity) == "critical")
        n_warn = sum(1 for r in results if str(r.severity) == "warn")
        severity = "critical" if n_crit else ("warn" if n_warn else "info")
        top = "; ".join(f"{r.subject_id}: {r.message}" for r in results[:3])
        await self.publish(
            "notify.send",
            {
                "severity": severity,
                "title": f"Audit — {len(results)} finding(s) ({n_crit} critical, {n_warn} warn)",
                "body": top + (" …" if len(results) > 3 else ""),
                "source": "claude-cli-admin",
            },
        )

    # ---------- Chat gateway ----------

    async def _handle_chat(self, correlation_id: str, payload: dict) -> None:
        if self.chat is None:
            await self.publish(
                f"claude_admin.chat.response.{correlation_id}",
                {"ok": False, "error": "claude_cli_runner_not_configured"},
            )
            return

        user_message = payload.get("message", "")
        context_blocks = payload.get("context_blocks") or []
        timeout_s = float(payload.get("timeout_s", 60.0))

        try:
            turn = await asyncio.to_thread(
                self.chat.ask,
                user_message,
                context_blocks=context_blocks,
                timeout_s=timeout_s,
            )
        except Exception as e:  # noqa: BLE001
            _log.warning("chat ask failed: %s", e)
            await self.publish(
                f"claude_admin.chat.response.{correlation_id}",
                {"ok": False, "error": str(e)},
            )
            return

        await self.publish(
            f"claude_admin.chat.response.{correlation_id}",
            {
                "ok": True,
                "response": turn.response,
                "returncode": turn.returncode,
                "duration_s": turn.duration_s,
                "ts_utc": turn.ts_utc.isoformat(),
            },
        )
