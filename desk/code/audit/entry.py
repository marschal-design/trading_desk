"""AuditEntry Pydantic model. Doctrine §13.3."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class ActionCategory(StrEnum):
    """Doctrine §13.3 catalog."""

    CONSULT = "consult"
    PERMISSION = "permission"
    CONFIG = "config"
    TRADE = "trade"
    SYSTEM = "system"
    CHAT = "chat"
    ELEVATION = "elevation"


class AuditSeverity(StrEnum):
    INFO = "info"
    WARN = "warn"
    CRITICAL = "critical"
    CATASTROPHIC = "catastrophic"


class Actor(StrEnum):
    """Who took the action. Used for audit attribution."""

    USER = "user"
    CLAUDE_RUNTIME = "claude_runtime"
    CLAUDE_CLI_ADMIN = "claude_cli_admin"
    AUDITOR = "auditor"
    SYSTEM = "system"


def _utc_now() -> datetime:
    return datetime.now(tz=UTC)


class AuditEntry(BaseModel):
    """Single immutable entry in the audit chain.

    `prev_hash` links to the previous entry's canonical hash. The entry's
    own `prev_hash` field is excluded when computing the hash that the
    NEXT entry will reference (see hash_chain.verify_chain).

    Field ordering matters for canonical_json determinism: Pydantic v2
    serializes in declared order, then canonical_json sorts keys, so
    we don't actually depend on declaration order — but keeping it
    sensible for readability of raw rows.
    """

    model_config = ConfigDict(frozen=True, str_strip_whitespace=False)

    ts_utc: datetime = Field(default_factory=_utc_now)
    action_category: ActionCategory
    action_type: str
    severity: AuditSeverity
    actor: Actor
    target: str | None = None
    context_json: dict[str, Any] = Field(default_factory=dict)
    correlation_id: str | None = None
    account_type: str | None = None  # demo / live / paper, denormalized for fast filter

    # Chain linkage
    prev_hash: str

    def to_chain_payload(self) -> dict[str, Any]:
        """Dict suitable for canonical_json hashing.

        Excludes prev_hash (which is what the NEXT entry uses, not part of
        this entry's own hash content). Datetime serialized as ISO string.
        """
        d = self.model_dump(mode="json", exclude={"prev_hash"})
        return d

    def with_prev_hash(self, prev_hash: str) -> AuditEntry:
        """Helper for builders: spawn a new entry pointing at given prev_hash."""
        return self.model_copy(update={"prev_hash": prev_hash})
