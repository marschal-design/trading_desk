"""claude-cli-admin — background auditor + on-demand chat gateway.

Per Phase 5 kickoff (2026-05-11) MVP = 2 of 4 doctrine roles:
  ✅ Role 1: Periodic audit cycle (cron-style, configurable interval default 24h)
  ✅ Role 4: User chat gateway (subprocess `claude -p` with context injection)
  ⏳ Role 2: Background watchdog (real-time anomaly flagging) — post-MVP
  ⏳ Role 3: Spawn-on-crash (auto-open Claude window) — post-MVP

Both MVP roles use the `claude` CLI via subprocess (CLI-only, zero
credential management — user runs `claude /login` outside platform).
Per Stijn's Max-sub setup; no Anthropic API key path active.

Tier-L only (read-only audit + propose-only suggestions). Tier-M/H
elevation is post-MVP per PROJECT_STATUS scope.

Submodules:
  cli       — subprocess wrapper around `claude -p`
  audit     — AuditCycle runner + 6 MVP cross-checks (writes findings)
  chat      — UserChatGateway (one-shot Q&A; conversation history later)
"""

from .audit import (
    AuditCycle,
    CrossCheckName,
    CrossCheckResult,
)
from .chat import ChatTurn, UserChatGateway
from .cli import (
    ClaudeCliError,
    ClaudeCliResult,
    ClaudeCliRunner,
    check_claude_cli_available,
)
from .watchdog import AdminWatchdogWinglet
from .winglet import ClaudeCliAdminWinglet

__all__ = [
    "AdminWatchdogWinglet",
    "AuditCycle",
    "ChatTurn",
    "ClaudeCliAdminWinglet",
    "ClaudeCliError",
    "ClaudeCliResult",
    "ClaudeCliRunner",
    "CrossCheckName",
    "CrossCheckResult",
    "UserChatGateway",
    "check_claude_cli_available",
]
