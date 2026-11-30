"""Command parser + handler registry.

Each command has:
  - name (e.g. 'status', 'kill_all')
  - read_only vs action
  - required confirm-token (action only)
  - handler that returns either a string (send to chat) or
    a (string, BusAction) tuple (also publish to bus)

The winglet wires per-command handlers with a CommandContext.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from datetime import date as date_cls
from typing import TYPE_CHECKING, Any

from sqlalchemy import desc, select
from sqlalchemy.orm import Session

from db.models import (
    AuditFinding,
    DailyAccountSummary,
    Position,
)

from . import formatter as fmt

if TYPE_CHECKING:
    from sqlalchemy.engine import Engine

_log = logging.getLogger(__name__)


# ---------- Parsed input ----------


@dataclass(frozen=True)
class ParsedCommand:
    """Tokens extracted from a Telegram message body."""

    command: str  # e.g. 'status', 'kill_all' (without leading slash)
    args: list[str]
    raw_text: str


def parse_command(text: str) -> ParsedCommand | None:
    """Parse `/<command> arg1 arg2 ...`. Returns None if not a command."""
    text = (text or "").strip()
    if not text.startswith("/"):
        return None
    parts = text[1:].split()
    if not parts:
        return None
    cmd = parts[0].lower()
    # Telegram appends `@botname` to commands in groups — strip it
    if "@" in cmd:
        cmd = cmd.split("@", 1)[0]
    return ParsedCommand(command=cmd, args=parts[1:], raw_text=text)


# ---------- Bus action returned by action handlers ----------


@dataclass(frozen=True)
class BusAction:
    topic: str
    payload: dict


@dataclass(frozen=True)
class HandlerResult:
    """What a handler returns. `reply` may be None for silent commands.
    `bus_action` if set, the winglet publishes after the reply send.
    """

    reply: str | None
    bus_action: BusAction | None = None


# ---------- Context passed to handlers ----------


@dataclass
class CommandContext:
    """All deps a handler may need. Winglet constructs per-message."""

    user_id: int
    chat_id: int
    bot_name: str
    parsed: ParsedCommand
    # Read access
    platform_engine: Engine
    journals_engine: Engine
    analytics_engine: Engine
    # Modules online (from busStore-equivalent on platform side)
    modules_online: int
    modules_total: int
    crisis_active: bool
    # Chat passthrough — async request/response over bus
    chat_request: Callable[[str, dict], Awaitable[dict]] | None = None


# ---------- Handler signature ----------

Handler = Callable[[CommandContext], Awaitable[HandlerResult]]


# ---------- Registry ----------


class CommandRegistry:
    """Maps command name → handler. Pre-populated with MVP commands."""

    def __init__(self) -> None:
        self._handlers: dict[str, Handler] = {}

    def register(self, name: str, handler: Handler) -> None:
        self._handlers[name] = handler

    def get(self, name: str) -> Handler | None:
        return self._handlers.get(name)

    def known_commands(self) -> list[str]:
        return sorted(self._handlers.keys())


# ---------- Read-only handlers ----------


async def handle_help(ctx: CommandContext) -> HandlerResult:
    return HandlerResult(reply=fmt.format_help())


async def handle_status(ctx: CommandContext) -> HandlerResult:
    # Account state read from analytics.account_state_snapshots — latest per account.
    #
    # Paper accounts naturally absent here per Phase 6e.1 paper-as-statistics
    # decision: nothing in production writes AccountStateSnapshot rows for paper
    # account_ids (no balance/equity to track — paper is per-strategy R stats).
    # The Strategy Manager tab + `strategy_stats` analytics query is the canonical
    # surface for paper performance. Demo + live accounts continue to work as
    # before (broker bridge feeds AccountStateProvider → snapshot writes).
    from db.models import AccountStateSnapshot

    with Session(ctx.analytics_engine) as s:
        rows = (
            s.execute(select(AccountStateSnapshot).order_by(desc(AccountStateSnapshot.ts_utc)))
            .scalars()
            .all()
        )
    latest_per_acct: dict[str, AccountStateSnapshot] = {}
    for r in rows:
        if r.account_id not in latest_per_acct:
            latest_per_acct[r.account_id] = r

    accounts_payload = [
        {
            "account_id": r.account_id,
            "balance": r.balance,
            "equity": r.equity,
            "dd_today_pct": r.dd_today_pct,
            "open_positions_count": r.open_positions_count,
        }
        for r in latest_per_acct.values()
    ]
    return HandlerResult(
        reply=fmt.format_status(
            bot_name=ctx.bot_name,
            modules_online=ctx.modules_online,
            modules_total=ctx.modules_total,
            accounts=accounts_payload,
            crisis_active=ctx.crisis_active,
        )
    )


async def handle_positions(ctx: CommandContext) -> HandlerResult:
    with Session(ctx.journals_engine) as s:
        rows = s.execute(select(Position)).scalars().all()
    payload = [
        {
            "ticket": r.position_id,
            "instrument": r.instrument,
            "direction": r.direction,
            "size": r.size_current_lots,
            "unrealized_pnl_usd": r.unrealized_pnl_usd,
        }
        for r in rows
    ]
    return HandlerResult(reply=fmt.format_positions(payload))


async def handle_findings(ctx: CommandContext) -> HandlerResult:
    with Session(ctx.analytics_engine) as s:
        rows = (
            s.execute(
                select(AuditFinding)
                .where(AuditFinding.status == "open")
                .order_by(desc(AuditFinding.ts_utc))
                .limit(10)
            )
            .scalars()
            .all()
        )
    payload = [
        {
            "ts_utc": r.ts_utc,
            "severity": r.severity,
            "source_module": r.source_module,
            "message": r.message,
        }
        for r in rows
    ]
    return HandlerResult(reply=fmt.format_findings(payload))


async def handle_today(ctx: CommandContext) -> HandlerResult:
    today = datetime.now(tz=UTC).date()
    cutoff = today - timedelta(days=1)  # today + yesterday for context
    with Session(ctx.analytics_engine) as s:
        rows = (
            s.execute(
                select(DailyAccountSummary)
                .where(DailyAccountSummary.date >= cutoff)
                .order_by(desc(DailyAccountSummary.date), DailyAccountSummary.account_id)
            )
            .scalars()
            .all()
        )
    payload = [
        {
            "account_id": r.account_id,
            "date": r.date,
            "trades_count": r.trades_count,
            "realized_pnl_usd": r.realized_pnl_usd,
            "max_drawdown_today_pct": r.max_drawdown_today_pct,
        }
        for r in rows
    ]
    # silence unused-import if today never used elsewhere
    _ = date_cls
    return HandlerResult(reply=fmt.format_today(payload))


# ---------- Action handlers (dual-token) ----------


def _require_token(ctx: CommandContext, expected: str) -> str | None:
    """Return error reply if token missing/wrong, else None (ok-to-proceed)."""
    if not ctx.parsed.args or ctx.parsed.args[0].upper() != expected:
        return (
            fmt.bold("Confirm required")
            + f"\nUsage: {fmt.code(f'/{ctx.parsed.command} {expected}')}"
        )
    return None


async def handle_kill_all(ctx: CommandContext) -> HandlerResult:
    err = _require_token(ctx, "CONFIRM")
    if err:
        return HandlerResult(reply=err)
    return HandlerResult(
        reply=fmt.bold("CRISIS_KILL_ALL published") + "\nAll positions closing.",
        bus_action=BusAction(
            topic="crisis.trigger",
            payload={
                "mode": "kill_all",
                "reason": "telegram /kill_all",
                "confirmed": True,
                "source": "telegram",
                "user_id": ctx.user_id,
            },
        ),
    )


async def handle_resume(ctx: CommandContext) -> HandlerResult:
    err = _require_token(ctx, "RESUME")
    if err:
        return HandlerResult(reply=err)
    return HandlerResult(
        reply=fmt.bold("Crisis cleared") + "\nTrading resumed.",
        bus_action=BusAction(
            topic="crisis.clear",
            payload={
                "confirm_token": "RESUME",
                "source": "telegram",
                "user_id": ctx.user_id,
            },
        ),
    )


async def handle_close(ctx: CommandContext) -> HandlerResult:
    # Expects: /close <ticket> CONFIRM
    if len(ctx.parsed.args) < 2:
        return HandlerResult(reply=fmt.bold("Usage") + f"\n{fmt.code('/close <ticket> CONFIRM')}")
    raw_ticket = ctx.parsed.args[0]
    if not raw_ticket.isdigit():
        return HandlerResult(reply=fmt.bold("Invalid ticket") + f"\nGot: {fmt.code(raw_ticket)}")
    if ctx.parsed.args[1].upper() != "CONFIRM":
        return HandlerResult(
            reply=fmt.bold("Confirm required") + f"\nUsage: {fmt.code('/close <ticket> CONFIRM')}"
        )
    ticket = int(raw_ticket)
    return HandlerResult(
        reply=fmt.bold("Close requested") + f"\nTicket {fmt.code(str(ticket))}",
        bus_action=BusAction(
            topic=f"strategy.close_position_request.{ticket}",
            payload={"ticket": ticket, "source": "telegram", "user_id": ctx.user_id},
        ),
    )


# ---------- Chat passthrough ----------


async def handle_ask(ctx: CommandContext) -> HandlerResult:
    if not ctx.parsed.args:
        return HandlerResult(reply=fmt.bold("Usage") + f"\n{fmt.code('/ask <your question>')}")
    if ctx.chat_request is None:
        return HandlerResult(
            reply=fmt.bold("Chat gateway not available") + "\nclaude-cli-admin not wired."
        )
    question = " ".join(ctx.parsed.args)
    correlation_id = uuid.uuid4().hex[:12]
    try:
        response = await ctx.chat_request(
            correlation_id,
            {"message": question, "timeout_s": 60.0},
        )
    except Exception as e:  # noqa: BLE001
        return HandlerResult(reply=fmt.bold("Chat error") + f"\n{fmt.escape_md2(str(e))}")

    if not response.get("ok"):
        return HandlerResult(
            reply=fmt.bold("Chat failed")
            + f"\n{fmt.escape_md2(str(response.get('error', 'unknown')))}"
        )
    text = str(response.get("response", ""))
    # Treat as plain text; escape MarkdownV2 specials defensively.
    text = "_empty response_" if not text else fmt.escape_md2(text)
    return HandlerResult(reply=text)


# ---------- Default registry ----------


def default_registry() -> CommandRegistry:
    reg = CommandRegistry()
    reg.register("help", handle_help)
    reg.register("status", handle_status)
    reg.register("positions", handle_positions)
    reg.register("findings", handle_findings)
    reg.register("today", handle_today)
    reg.register("kill_all", handle_kill_all)
    reg.register("resume", handle_resume)
    reg.register("close", handle_close)
    reg.register("ask", handle_ask)
    return reg


# Silence unused import warnings for symbols re-exported elsewhere
_ = Any
