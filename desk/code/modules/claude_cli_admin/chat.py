"""UserChatGateway — one-shot user Q&A via `claude -p`.

Phase 5 MVP scope: stateless single-prompt interaction. No conversation
memory across calls. Each turn is independently logged for audit.

Context injection: caller passes optional `context_blocks` (list of
strings) that get prepended to the prompt. Used for things like
"recent findings", "current instance status", etc. The gateway itself
does NOT compose context — that's the caller's job (claude-cli-admin
winglet wraps gateway + composes context from platform state).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime

from .cli import ClaudeCliResult, ClaudeCliRunner


@dataclass(frozen=True)
class ChatTurn:
    """Audit-friendly record of one user → Claude exchange."""

    ts_utc: datetime
    user_message_chars: int
    context_block_count: int
    response_chars: int
    duration_s: float
    returncode: int
    error: str | None = None
    response: str = field(default="", repr=False)


class UserChatGateway:
    """Thin wrapper that composes prompt + delegates to ClaudeCliRunner.

    Stateless apart from holding the runner. Each ask() is independent.
    """

    def __init__(self, runner: ClaudeCliRunner) -> None:
        self.runner = runner

    def ask(
        self,
        user_message: str,
        *,
        context_blocks: list[str] | None = None,
        timeout_s: float | None = None,
    ) -> ChatTurn:
        """One-shot ask. Returns ChatTurn with response + audit metadata."""
        prompt = self._compose_prompt(user_message, context_blocks or [])
        result: ClaudeCliResult = self.runner.run_prompt(prompt, timeout_s=timeout_s)
        return ChatTurn(
            ts_utc=datetime.now(tz=UTC),
            user_message_chars=len(user_message),
            context_block_count=len(context_blocks or []),
            response_chars=len(result.stdout),
            duration_s=result.duration_s,
            returncode=result.returncode,
            error=None if result.returncode == 0 else result.stderr[:512] or None,
            response=result.stdout,
        )

    @staticmethod
    def _compose_prompt(user_message: str, context_blocks: list[str]) -> str:
        if not context_blocks:
            return user_message
        parts = ["[Context]"]
        for i, block in enumerate(context_blocks, start=1):
            parts.append(f"--- block {i} ---")
            parts.append(block)
        parts.append("--- end context ---\n")
        parts.append("[User question]")
        parts.append(user_message)
        return "\n".join(parts)
