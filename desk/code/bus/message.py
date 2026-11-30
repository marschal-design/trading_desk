"""Bus message envelope. Topic-based routing + JSON payload."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


def _utc_now() -> datetime:
    return datetime.now(tz=UTC)


def _new_message_id() -> str:
    return str(uuid.uuid4())


class MessageEnvelope(BaseModel):
    """Standard wrapper for every bus message.

    `topic` uses dotted hierarchy (e.g. "logs.metrics", "trade.entry",
    "crisis.activated"). Subscribers can match exact topic or wildcard.
    """

    model_config = ConfigDict(frozen=True)

    message_id: str = Field(default_factory=_new_message_id)
    topic: str
    sender: str  # winglet name, e.g. "logging-module"
    ts_utc: datetime = Field(default_factory=_utc_now)
    payload: dict[str, Any] = Field(default_factory=dict)
    # Links related messages (e.g. consult triple). For commands this is the
    # request id returned on the reply envelope (see bus/rpc.py).
    correlation_id: str | None = None
    # Optional caller-supplied key the bus uses to de-duplicate retries of the
    # same command: a duplicate within the TTL gets the cached reply instead of
    # being delivered to the handler a second time.
    idempotency_key: str | None = None

    def to_json(self) -> str:
        return self.model_dump_json()

    @classmethod
    def from_json(cls, raw: str) -> MessageEnvelope:
        return cls.model_validate_json(raw)


# Convenience alias for callers
BusMessage = MessageEnvelope


def topic_matches(pattern: str, topic: str) -> bool:
    """Glob-style topic matching.

    "logs.*"           matches "logs.metrics", "logs.events" but NOT "logs.metrics.detail"
    "logs.**"          matches "logs.metrics", "logs.metrics.detail" (multi-segment)
    "logs.metrics"     exact match only
    "*"                matches any single-segment topic
    "**"               matches anything
    """
    pat_parts = pattern.split(".")
    topic_parts = topic.split(".")

    return _match(pat_parts, topic_parts)


def _match(pat: list[str], topic: list[str]) -> bool:
    """Iterative glob match: `*` = exactly one segment, `**` = zero or more.

    Iterative (single backtrack point) instead of recursive over every tail: the
    recursive version was exponential for patterns like `**.**.**` and ran inside
    the server's fan-out loop for every published message (audit L1).
    """
    i = j = 0
    star = -1
    resume = 0
    while j < len(topic):
        if i < len(pat) and (pat[i] == "*" or pat[i] == topic[j]):
            i += 1
            j += 1
        elif i < len(pat) and pat[i] == "**":
            star = i
            resume = j
            i += 1
        elif star != -1:
            # Let the last `**` swallow one more segment and retry.
            i = star + 1
            resume += 1
            j = resume
        else:
            return False
    while i < len(pat) and pat[i] == "**":
        i += 1
    return i == len(pat)


__all__ = [
    "BusMessage",
    "MessageEnvelope",
    "topic_matches",
]
