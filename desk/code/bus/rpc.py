"""Canonical command/response contract for the desk bus.

Every command is a normal request envelope with a top-level ``correlation_id``.
The handler MUST reply on ``<request_topic>.response`` with the same
``correlation_id`` on the envelope, and a payload of one of two shapes::

    {"ok": true,  "result": <any>, "correlation_id": <id>, "applied_at": <iso>}
    {"ok": false, "error": {"code": <str>, "message": <str>, "detail": <any>},
     "correlation_id": <id>, "applied_at": <iso>}

This is the ONLY request/response convention on the bus. Queries (analytics)
use the same shape: request ``analytics.request.<query>``, reply
``analytics.request.<query>.response``.

Why a helper module: the two ad-hoc conventions that grew historically (reply
topic suffixed with the correlation id, and payload-only correlation) caused a
real timeout bug. One place to build and parse replies keeps clients and
handlers honest.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

REPLY_SUFFIX = ".response"

# Error codes used by the platform. Keep them stable: the UI shows them and
# tests assert on them.
ERR_TIMEOUT = "timeout"
ERR_NO_SUBSCRIBER = "no_subscriber"
ERR_NOT_CONNECTED = "not_connected"
ERR_BUS_CLOSED = "bus_closed"
ERR_BAD_REQUEST = "bad_request"
ERR_NOT_FOUND = "not_found"
ERR_DENIED = "denied"
ERR_INTERNAL = "internal"


def reply_topic(request_topic: str) -> str:
    """The single canonical reply topic for a command topic."""
    return f"{request_topic}{REPLY_SUFFIX}"


def is_reply_topic(topic: str) -> bool:
    return topic.endswith(REPLY_SUFFIX)


def _now_iso() -> str:
    return datetime.now(tz=UTC).isoformat()


def error_body(
    code: str,
    message: str,
    *,
    detail: Any = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {"code": code, "message": message}
    if detail is not None:
        body["detail"] = detail
    return body


def ok_payload(
    result: Any = None,
    *,
    correlation_id: str | None = None,
    applied_at: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "ok": True,
        "result": result,
        "applied_at": applied_at or _now_iso(),
    }
    if correlation_id is not None:
        payload["correlation_id"] = correlation_id
    return payload


def error_payload(
    code: str,
    message: str,
    *,
    detail: Any = None,
    correlation_id: str | None = None,
    applied_at: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "ok": False,
        "error": error_body(code, message, detail=detail),
        "applied_at": applied_at or _now_iso(),
    }
    if correlation_id is not None:
        payload["correlation_id"] = correlation_id
    return payload


@dataclass(frozen=True)
class CommandResult:
    """Client-side view of a command reply."""

    ok: bool
    result: Any = None
    error: dict[str, Any] | None = None
    applied_at: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def code(self) -> str | None:
        return (self.error or {}).get("code")

    @property
    def message(self) -> str | None:
        return (self.error or {}).get("message")

    def raise_for_error(self) -> Any:
        """Return ``result`` or raise ``CommandError`` carrying the error body."""
        if self.ok:
            return self.result
        raise CommandError.from_error(self.error or {}, raw=self.raw)


class CommandError(Exception):
    """Raised by ``CommandResult.raise_for_error()``."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        detail: Any = None,
        raw: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.detail = detail
        self.raw = raw or {}

    @classmethod
    def from_error(
        cls, error: dict[str, Any], *, raw: dict[str, Any] | None = None
    ) -> CommandError:
        return cls(
            code=str(error.get("code") or ERR_INTERNAL),
            message=str(error.get("message") or "unknown error"),
            detail=error.get("detail"),
            raw=raw,
        )

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> CommandError:
        error = payload.get("error")
        if not isinstance(error, dict):
            error = {
                "code": ERR_INTERNAL,
                "message": str(payload.get("message") or "unknown error"),
            }
        return cls.from_error(error, raw=payload)


class CommandRejected(Exception):
    """Raised inside a command handler to answer the caller with a specific code.

    Handlers that use ``BaseWinglet.run_command`` raise this instead of returning
    a sentinel, so "rejected" can never be confused with "nothing happened".
    """

    def __init__(self, code: str, message: str, *, detail: Any = None) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.detail = detail


def parse_reply(payload: dict[str, Any]) -> CommandResult:
    """Turn a reply payload into a ``CommandResult``.

    Tolerates legacy payloads that only carry ``status``/``message`` so a
    half-migrated handler can never produce a silent success.
    """
    if "ok" in payload:
        ok = bool(payload.get("ok"))
        return CommandResult(
            ok=ok,
            result=payload.get("result"),
            error=payload.get("error") if isinstance(payload.get("error"), dict) else None,
            applied_at=payload.get("applied_at"),
            raw=payload,
        )
    # Legacy shape: {"status": "ok" | <error code>, "message": ...}
    status = payload.get("status")
    if status == "ok":
        return CommandResult(ok=True, result=payload, applied_at=None, raw=payload)
    return CommandResult(
        ok=False,
        error={
            "code": str(status or ERR_INTERNAL),
            "message": str(payload.get("message") or "unknown error"),
        },
        raw=payload,
    )


__all__ = [
    "ERR_BAD_REQUEST",
    "ERR_BUS_CLOSED",
    "ERR_DENIED",
    "ERR_INTERNAL",
    "ERR_NOT_CONNECTED",
    "ERR_NOT_FOUND",
    "ERR_NO_SUBSCRIBER",
    "ERR_TIMEOUT",
    "CommandError",
    "CommandRejected",
    "CommandResult",
    "REPLY_SUFFIX",
    "error_body",
    "error_payload",
    "is_reply_topic",
    "ok_payload",
    "parse_reply",
    "reply_topic",
]
