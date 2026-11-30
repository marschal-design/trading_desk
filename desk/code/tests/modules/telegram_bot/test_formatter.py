"""MarkdownV2 formatter tests."""

from __future__ import annotations

from datetime import UTC, date, datetime

from modules.telegram_bot import escape_md2, format_positions, format_status
from modules.telegram_bot.formatter import (
    bold,
    code,
    format_findings,
    format_help,
    format_today,
)


class TestEscape:
    def test_escapes_all_specials(self) -> None:
        # All MarkdownV2 specials in one string
        src = "_*[]()~`>#+-=|{}.!"
        out = escape_md2(src)
        # Every char prefixed with \
        for ch in src:
            assert f"\\{ch}" in out

    def test_plain_text_passes_through(self) -> None:
        assert escape_md2("hello world") == "hello world"

    def test_empty(self) -> None:
        assert escape_md2("") == ""
        assert escape_md2(None) == ""  # type: ignore[arg-type]


class TestWrappers:
    def test_bold_escapes_inside(self) -> None:
        out = bold("a.b")
        assert out == "*a\\.b*"

    def test_code_escapes_backticks_only(self) -> None:
        out = code("x`y")
        assert "\\`" in out
        # Dots inside code should NOT be escaped
        assert code("a.b") == "`a.b`"


class TestFormatStatus:
    def test_no_accounts(self) -> None:
        s = format_status(
            bot_name="test_bot",
            modules_online=10,
            modules_total=15,
            accounts=[],
            crisis_active=False,
        )
        assert "10/15" in s
        assert "no account state" in s

    def test_with_accounts(self) -> None:
        s = format_status(
            bot_name="test_bot",
            modules_online=15,
            modules_total=15,
            accounts=[
                {
                    "account_id": "paper_demo1",
                    "balance": 10000.50,
                    "equity": 10100.25,
                    "dd_today_pct": 0.5,
                    "open_positions_count": 2,
                }
            ],
            crisis_active=False,
        )
        # Account ID + numbers wrapped in `code()` — backticks suppress
        # the normal MarkdownV2 escaping for content inside.
        assert "`paper_demo1`" in s
        assert "`10000.50`" in s

    def test_crisis_banner(self) -> None:
        s = format_status(
            bot_name="b",
            modules_online=0,
            modules_total=15,
            accounts=[],
            crisis_active=True,
        )
        assert "CRISIS" in s


class TestFormatPositions:
    def test_empty(self) -> None:
        assert "none" in format_positions([])

    def test_with_positions(self) -> None:
        s = format_positions(
            [
                {
                    "ticket": 12345,
                    "instrument": "AUDUSD",
                    "direction": "long",
                    "size": 0.10,
                    "unrealized_pnl_usd": 25.50,
                },
                {
                    "ticket": 12346,
                    "instrument": "EURUSD",
                    "direction": "short",
                    "size": 0.20,
                    "unrealized_pnl_usd": -8.75,
                },
            ]
        )
        assert "`12345`" in s
        assert "`AUDUSD`" in s
        assert "`+25.50`" in s  # in code → no dot escape needed
        assert "`-8.75`" in s


class TestFormatFindings:
    def test_empty(self) -> None:
        assert "none" in format_findings([])

    def test_with_finding(self) -> None:
        s = format_findings(
            [
                {
                    "ts_utc": datetime(2026, 5, 13, 10, 30, tzinfo=UTC),
                    "severity": "critical",
                    "source_module": "strategy-grouping",
                    "message": "DD budget exceeded on demo1",
                }
            ]
        )
        assert "critical" in s
        assert "strategy" in s
        assert "DD" in s


class TestFormatToday:
    def test_empty(self) -> None:
        assert "no daily" in format_today([])

    def test_with_summary(self) -> None:
        s = format_today(
            [
                {
                    "account_id": "demo1",
                    "date": date(2026, 5, 13),
                    "trades_count": 3,
                    "realized_pnl_usd": 25.50,
                    "max_drawdown_today_pct": 1.5,
                }
            ]
        )
        assert "`demo1`" in s
        assert "2026" in s
        assert "`+25.50`" in s


class TestFormatHelp:
    def test_lists_all_commands(self) -> None:
        s = format_help()
        for cmd in (
            "/help",
            "/status",
            "/positions",
            "/findings",
            "/today",
            "/kill_all",
            "/resume",
            "/close",
            "/ask",
        ):
            # Each command appears inside an escape — search for the command text
            assert cmd.replace(".", "\\.").replace("_", "\\_") in s or cmd in s
