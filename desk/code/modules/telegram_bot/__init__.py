"""telegram-bot — bidirectional Telegram channel.

Per Phase 6c kickoff 2026-05-13:
  - HTTP polling (getUpdates) via httpx — no third-party library
  - Whitelisting via telegram_admin_user_id from DPAPI credentials.db
  - MarkdownV2 outbound formatting
  - Dual-token confirm for action commands
  - Unknown commands silently ignored + log finding (anti-spam)

Submodules:
  client      — TelegramClient (async httpx wrapper)
  formatter   — MarkdownV2 escape helpers
  commands    — CommandRegistry + per-command handlers
  winglet     — TelegramBotWinglet (bus interface + polling loop)
"""

from .client import TelegramApiError, TelegramClient
from .commands import (
    CommandContext,
    CommandRegistry,
    ParsedCommand,
    parse_command,
)
from .formatter import escape_md2, format_positions, format_status
from .winglet import TelegramBotWinglet

__all__ = [
    "CommandContext",
    "CommandRegistry",
    "ParsedCommand",
    "TelegramApiError",
    "TelegramBotWinglet",
    "TelegramClient",
    "escape_md2",
    "format_positions",
    "format_status",
    "parse_command",
]
