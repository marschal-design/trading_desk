"""AlertMonitor — DD + monthly-R alerts (Phase 9.E step 8).

Decision #3 (v1): the platform MEASURES + ALERTS, it does NOT judge or auto-stop.
This winglet turns two conditions into `notify.send` events for the operator:

  1. Drawdown — watching `account.state.<id>`:
       NEAR  (warn)     : dd >= safety-margin threshold (the soft FTMO buffer)
       HIT   (critical) : dd >= hard max threshold
     Both daily and total DD. Dedup per (account, scope, level) so a sustained
     drawdown alerts once per level, not every snapshot — re-arms when DD recovers
     below the NEAR threshold.

  2. Monthly R/% turning negative — a periodic check fed by an injected
     `monthly_r_lookup(account_id) -> float`. Alert (warn), do NOT stop. Dedup per
     account; re-arms when it goes positive again. (The lookup is injected so this
     module doesn't hard-couple to analytics/journals — the winglet wraps it.)

Pure decision logic (`evaluate_dd`, `evaluate_monthly_r`) is split out for CI.
"""

from __future__ import annotations

import contextlib
import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from bus.message import MessageEnvelope
from winglets.base import BaseWinglet

if TYPE_CHECKING:
    from collections.abc import Callable

    from modules.prop_demo_manager.rules import ComplianceRules

_log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Alert:
    account_id: str
    severity: str  # warn | critical
    title: str
    body: str
    key: str  # dedup key


@dataclass
class _DDThresholds:
    daily_near: float | None
    daily_hit: float | None
    total_near: float | None
    total_hit: float | None


@dataclass
class DrawdownEvaluator:
    """Stateful DD alert decision. Dedups per (scope, level); re-arms on recovery."""

    thresholds: _DDThresholds
    _fired: set[str] = field(default_factory=set)

    def evaluate(self, account_id: str, dd_today_pct: float, dd_total_pct: float) -> list[Alert]:
        alerts: list[Alert] = []
        alerts += self._eval_scope(
            account_id, "daily", dd_today_pct, self.thresholds.daily_near, self.thresholds.daily_hit
        )
        alerts += self._eval_scope(
            account_id, "total", dd_total_pct, self.thresholds.total_near, self.thresholds.total_hit
        )
        return alerts

    def _eval_scope(self, account_id, scope, dd, near, hit) -> list[Alert]:  # noqa: ANN001
        out: list[Alert] = []
        hit_key = f"{account_id}:{scope}:hit"
        near_key = f"{account_id}:{scope}:near"
        # Re-arm: if DD recovered below NEAR, clear both fired flags for this scope.
        if near is not None and dd < near:
            self._fired.discard(hit_key)
            self._fired.discard(near_key)
            return out
        if hit is not None and dd >= hit and hit_key not in self._fired:
            self._fired.add(hit_key)
            out.append(
                Alert(
                    account_id=account_id,
                    severity="critical",
                    title=f"{scope.upper()} DD LIMIT HIT",
                    body=f"{account_id}: {scope} drawdown {dd:.2f}% >= max {hit:.2f}%",
                    key=hit_key,
                )
            )
        elif (
            near is not None
            and dd >= near
            and near_key not in self._fired
            and hit_key not in self._fired
        ):
            self._fired.add(near_key)
            out.append(
                Alert(
                    account_id=account_id,
                    severity="warn",
                    title=f"{scope.upper()} DD NEAR LIMIT",
                    body=f"{account_id}: {scope} drawdown {dd:.2f}% >= safety margin {near:.2f}%",
                    key=near_key,
                )
            )
        return out


@dataclass
class MonthlyREvaluator:
    """Stateful monthly-R alert: fire once when R goes negative; re-arm when positive."""

    _fired: set[str] = field(default_factory=set)

    def evaluate(self, account_id: str, monthly_r: float) -> list[Alert]:
        key = f"{account_id}:monthly_r"
        if monthly_r >= 0.0:
            self._fired.discard(key)
            return []
        if key in self._fired:
            return []
        self._fired.add(key)
        return [
            Alert(
                account_id=account_id,
                severity="warn",
                title="MONTHLY R NEGATIVE",
                body=f"{account_id}: month-to-date R {monthly_r:+.2f} is negative (alert only — not stopped)",
                key=key,
            )
        ]


class AlertMonitorWinglet(BaseWinglet):
    """Subscribes account.state.** + emits notify.send on DD near/hit (decision #3).

    Thresholds come from ComplianceRules (safety margin = NEAR, max = HIT). Monthly-R
    alerting is opt-in via an injected lookup + an external periodic trigger (the
    winglet exposes `check_monthly_r()` so a scheduler/caller drives cadence — no
    hard journals coupling here).
    """

    name = "alert-monitor"

    def __init__(
        self,
        *,
        rules: ComplianceRules,
        monthly_r_lookup: Callable[[str], float] | None = None,
        bus_url: str = "ws://127.0.0.1:7777",
    ) -> None:
        super().__init__(bus_url=bus_url)
        self._dd = DrawdownEvaluator(
            thresholds=_DDThresholds(
                daily_near=rules.safety_margin_daily_dd_pct,
                daily_hit=rules.max_daily_dd_pct,
                total_near=rules.safety_margin_total_dd_pct,
                total_hit=rules.max_total_dd_pct,
            )
        )
        self._monthly = MonthlyREvaluator()
        self._monthly_r_lookup = monthly_r_lookup
        self._known_accounts: set[str] = set()

    async def on_start(self) -> None:
        await self.subscribe("account.state.**")
        # V1 B: push trade open/close as INFO alerts (the operator wants to know when the
        # platform actually trades; v2 strats trade ~1-3x/mo so this is not noisy).
        await self.subscribe("strategy.trade_opened.**")
        await self.subscribe("strategy.trade_closed.**")

    async def on_stop(self) -> None:
        pass

    async def on_message(self, envelope: MessageEnvelope) -> None:
        topic = envelope.topic
        if topic.startswith("account.state."):
            await self._handle_account_state(envelope.payload)
        elif topic.startswith("strategy.trade_opened."):
            await self._handle_trade_opened(envelope.payload)
        elif topic.startswith("strategy.trade_closed."):
            await self._handle_trade_closed(envelope.payload)

    async def _handle_account_state(self, p: dict) -> None:
        account_id = p.get("account_id")
        if not account_id:
            return
        self._known_accounts.add(account_id)
        alerts = self._dd.evaluate(
            account_id,
            float(p.get("dd_today_pct", 0.0) or 0.0),
            float(p.get("dd_total_pct", 0.0) or 0.0),
        )
        for a in alerts:
            await self._emit(a)

    async def _handle_trade_opened(self, p: dict) -> None:
        # Skip the state-recovery republish (boot rebuild, not a NEW fill) — else every
        # restart would spuriously re-alert each open trade.
        if p.get("recovered"):
            return
        iid = p.get("instance_id", "?")
        instr = p.get("instrument", "?")
        direction = str(p.get("direction", "")).upper()
        body = (
            f"{iid} · {p.get('lots', '?')} lots @ {p.get('fill_price', '?')} · "
            f"SL {p.get('stop_price', '?')} TP {p.get('target_price', '?')} "
            f"(RR {p.get('rr_at_entry', '?')})"
        )
        await self._emit_info(f"Trade opened — {instr} {direction}".strip(), body)

    async def _handle_trade_closed(self, p: dict) -> None:
        iid = p.get("instance_id", "?")
        instr = p.get("instrument", "?")
        reason = p.get("exit_reason", "closed")
        r = p.get("r_multiple")
        pnl = p.get("pnl_usd")
        r_s = f"{r:+.2f}R" if isinstance(r, (int, float)) else "?R"
        pnl_s = f"${pnl:+.0f}" if isinstance(pnl, (int, float)) else "?"
        body = f"{iid} · {r_s} · P&L {pnl_s} @ {p.get('exit_price', '?')}"
        await self._emit_info(f"Trade closed — {instr} {reason}", body)

    async def _emit_info(self, title: str, body: str) -> None:
        with contextlib.suppress(Exception):
            await self.publish(
                "notify.send",
                # Explicit channels: trade INFO should reach Telegram too (the operator wants
                # fills pushed), without routing ALL info severity to Telegram.
                {
                    "severity": "info",
                    "title": title,
                    "body": body,
                    "source": "alert-monitor",
                    "channels": ["ui_toast", "telegram"],
                },
            )
        _log.info("alert: [info] %s — %s", title, body)

    async def check_monthly_r(self) -> None:
        """Run the monthly-R check across known accounts. Caller drives cadence."""
        if self._monthly_r_lookup is None:
            return
        for account_id in list(self._known_accounts):
            try:
                r = self._monthly_r_lookup(account_id)
            except Exception as e:  # noqa: BLE001
                _log.warning("monthly_r_lookup failed for %s: %s", account_id, e)
                continue
            for a in self._monthly.evaluate(account_id, r):
                await self._emit(a)

    async def _emit(self, alert: Alert) -> None:
        with contextlib.suppress(Exception):
            await self.publish(
                "notify.send",
                {
                    "severity": alert.severity,
                    "title": alert.title,
                    "body": alert.body,
                    "source": "alert-monitor",
                },
            )
        _log.info("alert: [%s] %s — %s", alert.severity, alert.title, alert.body)
