"""Command parser + handler tests."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from db.base import AnalyticsBase, JournalsBase, PlatformBase, create_engine_for_db
from db.models import (
    AccountStateSnapshot,
    AuditFinding,
    DailyAccountSummary,
    Position,
)
from modules.telegram_bot import (
    CommandContext,
    parse_command,
)
from modules.telegram_bot.commands import (
    HandlerResult,
    default_registry,
    handle_close,
    handle_findings,
    handle_help,
    handle_kill_all,
    handle_positions,
    handle_resume,
    handle_status,
    handle_today,
)

# ---------- Parser ----------


class TestParseCommand:
    def test_simple_slash_command(self) -> None:
        p = parse_command("/status")
        assert p is not None
        assert p.command == "status"
        assert p.args == []

    def test_with_args(self) -> None:
        p = parse_command("/close 12345 CONFIRM")
        assert p is not None
        assert p.command == "close"
        assert p.args == ["12345", "CONFIRM"]

    def test_strips_botname_suffix(self) -> None:
        p = parse_command("/status@my_desk_bot")
        assert p is not None
        assert p.command == "status"

    def test_non_command_returns_none(self) -> None:
        assert parse_command("hello") is None
        assert parse_command("") is None
        assert parse_command("   ") is None

    def test_lowercase(self) -> None:
        p = parse_command("/STATUS")
        assert p is not None
        assert p.command == "status"


# ---------- Fixtures ----------


@pytest.fixture
def engines(tmp_path: Path):
    p = create_engine_for_db(tmp_path / "platform.db")
    j = create_engine_for_db(tmp_path / "journals.db")
    a = create_engine_for_db(tmp_path / "analytics.db")
    PlatformBase.metadata.create_all(p)
    JournalsBase.metadata.create_all(j)
    AnalyticsBase.metadata.create_all(a)
    yield p, j, a
    p.dispose()
    j.dispose()
    a.dispose()


def _ctx(
    cmd: str,
    *,
    engines,
    args: list[str] | None = None,
    crisis: bool = False,
    chat_request=None,
) -> CommandContext:
    from modules.telegram_bot.commands import ParsedCommand

    p, j, a = engines
    return CommandContext(
        user_id=1,
        chat_id=1,
        bot_name="test_bot",
        parsed=ParsedCommand(command=cmd, args=args or [], raw_text=f"/{cmd}"),
        platform_engine=p,
        journals_engine=j,
        analytics_engine=a,
        modules_online=10,
        modules_total=15,
        crisis_active=crisis,
        chat_request=chat_request,
    )


# ---------- Read-only handlers ----------


@pytest.mark.asyncio
async def test_handle_help(engines) -> None:
    result = await handle_help(_ctx("help", engines=engines))
    assert result.reply is not None
    assert "/status" in result.reply
    assert "/kill_all" in result.reply


@pytest.mark.asyncio
async def test_handle_status_no_accounts(engines) -> None:
    result = await handle_status(_ctx("status", engines=engines))
    assert result.reply is not None
    assert "10/15" in result.reply
    assert "no account state" in result.reply


@pytest.mark.asyncio
async def test_handle_status_with_accounts(engines) -> None:
    _, _, a = engines
    with Session(a) as s:
        s.add(
            AccountStateSnapshot(
                account_id="paper_demo1",
                ts_utc=datetime(2026, 5, 13, 10, tzinfo=UTC),
                balance=10000.0,
                equity=10100.0,
                floating_pnl_usd=100.0,
                day_start_balance=10000.0,
                day_start_equity=10000.0,
                peak_equity_today=10100.0,
                peak_equity_all_time=10100.0,
                dd_today_pct=0.0,
                open_positions_count=1,
            )
        )
        s.commit()
    result = await handle_status(_ctx("status", engines=engines))
    assert result.reply is not None
    assert "paper" in result.reply  # escaped account_id includes 'paper'


@pytest.mark.asyncio
async def test_handle_status_shows_crisis(engines) -> None:
    result = await handle_status(_ctx("status", engines=engines, crisis=True))
    assert result.reply is not None
    assert "CRISIS" in result.reply


@pytest.mark.asyncio
async def test_handle_positions_empty(engines) -> None:
    result = await handle_positions(_ctx("positions", engines=engines))
    assert result.reply is not None
    assert "none" in result.reply


@pytest.mark.asyncio
async def test_handle_positions_with_data(engines) -> None:
    _, j, _ = engines
    with Session(j) as s:
        s.add(
            Position(
                position_id=12345,
                account_id="demo1",
                instrument="AUDUSD",
                direction="long",
                size_current_lots=0.1,
                entry_price_avg=0.65,
                current_price=0.651,
                unrealized_pnl_usd=10.0,
            )
        )
        s.commit()
    result = await handle_positions(_ctx("positions", engines=engines))
    assert result.reply is not None
    assert "12345" in result.reply


@pytest.mark.asyncio
async def test_handle_findings(engines) -> None:
    _, _, a = engines
    with Session(a) as s:
        s.add(
            AuditFinding(
                source_module="strategy-grouping",
                severity="warn",
                category="same_instrument_concentration",
                subject_type="account",
                subject_id="demo1",
                message="3 instances on demo1",
                context_json={},
                status="open",
            )
        )
        s.commit()
    result = await handle_findings(_ctx("findings", engines=engines))
    assert result.reply is not None
    assert "warn" in result.reply
    assert "strategy" in result.reply  # source_module


@pytest.mark.asyncio
async def test_handle_today(engines) -> None:
    _, _, a = engines
    today = datetime.now(tz=UTC).date()
    with Session(a) as s:
        s.add(
            DailyAccountSummary(
                account_id="demo1",
                date=today,
                opening_balance=10000.0,
                closing_balance=10100.0,
                high_water_mark=10150.0,
                low_water_mark=9990.0,
                max_drawdown_today_pct=1.0,
                trades_count=3,
                realized_pnl_usd=100.0,
                total_volume_lots=0.3,
            )
        )
        s.commit()
    result = await handle_today(_ctx("today", engines=engines))
    assert result.reply is not None
    assert "demo1" in result.reply


# ---------- Action handlers ----------


@pytest.mark.asyncio
async def test_kill_all_requires_confirm(engines) -> None:
    result = await handle_kill_all(_ctx("kill_all", engines=engines, args=[]))
    assert result.bus_action is None
    assert "Confirm required" in (result.reply or "")


@pytest.mark.asyncio
async def test_kill_all_wrong_token(engines) -> None:
    result = await handle_kill_all(_ctx("kill_all", engines=engines, args=["YES"]))
    assert result.bus_action is None


@pytest.mark.asyncio
async def test_kill_all_correct_token_publishes(engines) -> None:
    result = await handle_kill_all(_ctx("kill_all", engines=engines, args=["CONFIRM"]))
    assert result.bus_action is not None
    assert result.bus_action.topic == "crisis.trigger"
    assert result.bus_action.payload["mode"] == "kill_all"
    assert result.bus_action.payload["confirmed"] is True
    assert "published" in (result.reply or "")


@pytest.mark.asyncio
async def test_resume_correct_token(engines) -> None:
    result = await handle_resume(_ctx("resume", engines=engines, args=["RESUME"]))
    assert result.bus_action is not None
    assert result.bus_action.topic == "crisis.clear"
    assert result.bus_action.payload["confirm_token"] == "RESUME"


@pytest.mark.asyncio
async def test_resume_wrong_token(engines) -> None:
    result = await handle_resume(_ctx("resume", engines=engines, args=["YES"]))
    assert result.bus_action is None


@pytest.mark.asyncio
async def test_close_requires_ticket_and_confirm(engines) -> None:
    # Missing args
    r1 = await handle_close(_ctx("close", engines=engines, args=[]))
    assert r1.bus_action is None
    # Non-numeric ticket
    r2 = await handle_close(_ctx("close", engines=engines, args=["abc", "CONFIRM"]))
    assert r2.bus_action is None
    # Wrong token
    r3 = await handle_close(_ctx("close", engines=engines, args=["12345", "NO"]))
    assert r3.bus_action is None


@pytest.mark.asyncio
async def test_close_correct(engines) -> None:
    result = await handle_close(_ctx("close", engines=engines, args=["12345", "CONFIRM"]))
    assert result.bus_action is not None
    assert result.bus_action.topic == "strategy.close_position_request.12345"
    assert result.bus_action.payload["ticket"] == 12345


# ---------- Chat passthrough ----------


@pytest.mark.asyncio
async def test_ask_without_args_returns_usage(engines) -> None:
    from modules.telegram_bot.commands import handle_ask

    result = await handle_ask(_ctx("ask", engines=engines, args=[]))
    assert result.bus_action is None
    assert "Usage" in (result.reply or "")


@pytest.mark.asyncio
async def test_ask_without_chat_request_callable(engines) -> None:
    from modules.telegram_bot.commands import handle_ask

    result = await handle_ask(_ctx("ask", engines=engines, args=["wat", "is", "de", "status?"]))
    assert result.bus_action is None
    assert "not available" in (result.reply or "")


@pytest.mark.asyncio
async def test_ask_with_chat_request(engines) -> None:
    from modules.telegram_bot.commands import handle_ask

    async def fake_chat_request(corr_id: str, payload: dict) -> dict:
        assert payload["message"] == "wat is de status?"
        return {"ok": True, "response": "alle modules draaien"}

    ctx = _ctx(
        "ask",
        engines=engines,
        args=["wat", "is", "de", "status?"],
        chat_request=fake_chat_request,
    )
    result = await handle_ask(ctx)
    assert result.reply is not None
    assert "modules" in result.reply


# ---------- Registry ----------


def test_default_registry_has_all_mvp_commands() -> None:
    reg = default_registry()
    for cmd in (
        "help",
        "status",
        "positions",
        "findings",
        "today",
        "kill_all",
        "resume",
        "close",
        "ask",
    ):
        assert reg.get(cmd) is not None, f"Missing command: {cmd}"


def test_unknown_command_returns_none() -> None:
    reg = default_registry()
    assert reg.get("garbage") is None
    assert reg.get("yolo_kill") is None


# Suppress unused import warning
_ = HandlerResult
