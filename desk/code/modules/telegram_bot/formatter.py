"""MarkdownV2 escape helpers + outbound formatters.

Telegram MarkdownV2 needs these escaped EVERYWHERE (including inside
plain text): _ * [ ] ( ) ~ ` > # + - = | { } . !

For monospaced code blocks (```) and inline code (`), only ` and \\ need
to be escaped inside. We escape `escape_md2(...)` defensively for any
user-facing text we don't fully control (account_id, instrument, etc).
"""

from __future__ import annotations

from datetime import date, datetime

_MD2_SPECIALS = "_*[]()~`>#+-=|{}.!"
_MD2_TABLE = str.maketrans({c: f"\\{c}" for c in _MD2_SPECIALS})


def escape_md2(text: str) -> str:
    """Escape every MarkdownV2 special character in `text`."""
    if not text:
        return ""
    return text.translate(_MD2_TABLE)


def code(text: str) -> str:
    """Wrap as inline code (escape only backticks + backslashes inside)."""
    if not text:
        return ""
    safe = text.replace("\\", "\\\\").replace("`", "\\`")
    return f"`{safe}`"


def bold(text: str) -> str:
    """Bold-wrap escaped text."""
    return f"*{escape_md2(text)}*"


# ---------- High-level message formatters ----------


def format_status(
    *,
    bot_name: str,
    modules_online: int,
    modules_total: int,
    accounts: list[dict],
    crisis_active: bool,
) -> str:
    """`/status` response."""
    lines: list[str] = []
    lines.append(bold("Desk Platform Status"))
    lines.append("")
    lines.append(f"Bot: {code(bot_name)}")
    lines.append(f"Modules online: {modules_online}/{modules_total}")
    if crisis_active:
        lines.append(bold("CRISIS ACTIVE — trading paused"))
    if not accounts:
        lines.append("")
        lines.append("_no account state available_")
    else:
        lines.append("")
        lines.append(bold("Accounts"))
        for acc in accounts:
            balance_str = f"{acc['balance']:.2f}"
            equity_str = f"{acc['equity']:.2f}"
            dd_str = f"{acc['dd_today_pct']:.2f}%"
            lines.append(
                f"  {code(acc['account_id'])} "
                f"bal {code(balance_str)} "
                f"eq {code(equity_str)} "
                f"DD {code(dd_str)} "
                f"open {acc['open_positions_count']}"
            )
    return "\n".join(lines)


def format_positions(positions: list[dict]) -> str:
    """`/positions` response."""
    if not positions:
        return bold("Open positions") + "\n_none_"
    lines = [bold("Open positions")]
    for p in positions:
        unrealized = p.get("unrealized_pnl_usd", 0.0)
        sign = "+" if unrealized >= 0 else ""
        ticket_str = str(p.get("ticket", "?"))
        size_str = f"{p.get('size', 0):.2f}lot"
        pnl_str = f"{sign}{unrealized:.2f}"
        lines.append(
            f"  {code(ticket_str)} "
            f"{code(p.get('instrument', '?'))} "
            f"{code(p.get('direction', '?'))} "
            f"{code(size_str)} "
            f"PnL {code(pnl_str)}"
        )
    return "\n".join(lines)


def format_findings(findings: list[dict]) -> str:
    """`/findings` response — top open findings across all source modules."""
    if not findings:
        return bold("Open findings") + "\n_none_"
    lines = [bold("Open findings (top 10)")]
    for f in findings:
        ts = f.get("ts_utc")
        if isinstance(ts, datetime):
            ts_str = ts.strftime("%Y-%m-%d %H:%M")
        elif isinstance(ts, str):
            ts_str = ts[:16]
        else:
            ts_str = "?"
        msg = f.get("message", "")
        if len(msg) > 80:
            msg = msg[:77] + "..."
        lines.append(
            f"  {code(f.get('severity', '?'))} "
            f"{code(f.get('source_module', '?'))} "
            f"{escape_md2(ts_str)}\n"
            f"    {escape_md2(msg)}"
        )
    return "\n".join(lines)


def format_today(summary: list[dict]) -> str:
    """`/today` response — daily P&L per account."""
    if not summary:
        return bold("Today") + "\n_no daily summaries yet_"
    lines = [bold("Today's P&L")]
    for s in summary:
        pnl = s.get("realized_pnl_usd", 0.0)
        sign = "+" if pnl >= 0 else ""
        d = s.get("date")
        d_str = d.isoformat() if isinstance(d, date) else str(d)
        pnl_str = f"{sign}{pnl:.2f}"
        dd_str = f"{s.get('max_drawdown_today_pct', 0):.2f}%"
        lines.append(
            f"  {code(s.get('account_id', '?'))} "
            f"{code(d_str)} "
            f"trades {s.get('trades_count', 0)} "
            f"PnL {code(pnl_str)} "
            f"DD {code(dd_str)}"
        )
    return "\n".join(lines)


def format_help() -> str:
    """`/help` response — list of supported commands."""
    return "\n".join(
        [
            bold("Desk Platform Bot"),
            "",
            bold("Read-only commands"),
            f"  {code('/help')} — this message",
            f"  {code('/status')} — modules + accounts overview",
            f"  {code('/positions')} — open positions across accounts",
            f"  {code('/findings')} — top 10 open audit findings",
            f"  {code('/today')} — daily P&L per account",
            "",
            bold("Action commands (dual-token confirm)"),
            f"  {code('/kill_all CONFIRM')} — close all positions on all accounts",
            f"  {code('/resume RESUME')} — clear crisis lock",
            f"  {code('/close <ticket> CONFIRM')} — close specific position",
            "",
            bold("Chat"),
            f"  {code('/ask <question>')} — relay to Claude admin",
        ]
    )


def format_unknown_silent() -> None:
    """Unknown commands return None — caller does NOT respond.

    Anti-spam: prevents reflection loops if someone spoofs the bot.
    The non-event is logged as an info-finding instead.
    """
    return None
