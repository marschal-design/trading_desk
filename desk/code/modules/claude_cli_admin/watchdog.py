"""AdminWatchdog (claude-cli-admin role 2) — anomaly detection -> operator alerts.

Descriptive + tunable (mirrors the Analytics "describe, don't prescribe" stance): it
FLAGS conditions for the operator, it never stops trading. A second set of eyes that
turns bus activity into `notify.send` alerts (warn/critical reach Telegram).

v1 rule — **gate-reject streak**: N consecutive `strategy.trade_rejected` for one instance
with NO intervening fill = a strategy stuck behind the gate (misconfig / protection gap /
AutoTrading off / DD breach). The reject reason is carried so the operator can act. Fires
once per streak; re-arms after a real fill. Count-based (no wall-clock) so it's deterministic
+ unit-testable.

Future tunable rules slot in the same on_message dispatch: trade-frequency spike, stale
candle feed, correlation spike (via E), winglet crash. (winglet-offline is intentionally NOT
a rule yet — a clean shutdown also emits offline, so it would false-alarm.)
"""

from __future__ import annotations

import contextlib
import logging

from bus.message import MessageEnvelope
from winglets.base import BaseWinglet

_log = logging.getLogger(__name__)

DEFAULT_REJECT_STREAK_THRESHOLD = 3


def _instance_from(topic: str, prefix: str) -> str:
    return topic[len(prefix) :] if topic.startswith(prefix) else ""


class AdminWatchdogWinglet(BaseWinglet):
    name = "admin-watchdog"

    def __init__(
        self,
        *,
        reject_streak_threshold: int = DEFAULT_REJECT_STREAK_THRESHOLD,
        bus_url: str = "ws://127.0.0.1:7777",
    ) -> None:
        super().__init__(bus_url=bus_url)
        self.threshold = reject_streak_threshold
        self._streak: dict[str, int] = {}  # instance_id -> consecutive rejects
        self._alerted: set[str] = set()  # instance_ids already alerted this streak

    async def on_start(self) -> None:
        await self.subscribe("strategy.trade_rejected.**")
        await self.subscribe("strategy.trade_opened.**")

    async def on_stop(self) -> None:
        pass

    async def on_message(self, envelope: MessageEnvelope) -> None:
        topic = envelope.topic
        if topic.startswith("strategy.trade_opened."):
            iid = envelope.payload.get("instance_id") or _instance_from(
                topic, "strategy.trade_opened."
            )
            # A real fill clears the streak + re-arms the alert.
            self._streak.pop(iid, None)
            self._alerted.discard(iid)
        elif topic.startswith("strategy.trade_rejected."):
            iid = envelope.payload.get("instance_id") or _instance_from(
                topic, "strategy.trade_rejected."
            )
            if not iid:
                return
            reason = envelope.payload.get("reason", "unknown")
            n = self._streak.get(iid, 0) + 1
            self._streak[iid] = n
            if n >= self.threshold and iid not in self._alerted:
                self._alerted.add(iid)
                await self._alert(iid, n, reason)

    async def _alert(self, instance_id: str, streak: int, reason: str) -> None:
        with contextlib.suppress(Exception):
            await self.publish(
                "notify.send",
                {
                    "severity": "warn",
                    "title": f"Watchdog — {instance_id} stuck behind the gate",
                    "body": f"{streak} consecutive rejects (latest: {reason}). Trades are "
                    "being blocked — check config / DD / open-risk / AutoTrading.",
                    "source": "admin-watchdog",
                },
            )
        _log.warning("watchdog: %s reject-streak=%d reason=%s", instance_id, streak, reason)
