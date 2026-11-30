"""6-category error taxonomy. Doctrine §16.2.

Every `raise` in the codebase MUST be a DeskError subclass. Native Python
errors (KeyError, NoneType, etc.) get caught at module boundary and wrapped
as ProgrammingBug.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Any


class ErrorCategory(StrEnum):
    """The 6 categories. See doctrine §16.2."""

    SAFETY_CRITICAL = "safety_critical"
    RECOVERABLE_TRANSIENT = "recoverable_transient"
    RECOVERABLE_PERSISTENT = "recoverable_persistent"
    OBSERVABILITY = "observability"
    CONFIG = "config"
    PROGRAMMING_BUG = "programming_bug"


class Severity(StrEnum):
    """4-tier severity for escalation matrix. Doctrine §16.5."""

    INFO = "info"
    WARN = "warn"
    CRITICAL = "critical"
    CATASTROPHIC = "catastrophic"


class DeskError(Exception):
    """Base class. Every error in desk/code/ subclasses this."""

    category: ErrorCategory
    severity: Severity
    actionable: bool = True

    def __init__(
        self,
        message: str,
        *,
        context: dict[str, Any] | None = None,
        cause: Exception | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.context: dict[str, Any] = context or {}
        self.cause = cause

    def __str__(self) -> str:
        base = f"[{self.category.value}/{self.severity.value}] {self.message}"
        if self.context:
            ctx = ", ".join(f"{k}={v!r}" for k, v in self.context.items())
            base += f" ({ctx})"
        return base

    def to_dict(self) -> dict[str, Any]:
        """For audit log payloads + structured logs."""
        return {
            "category": self.category.value,
            "severity": self.severity.value,
            "actionable": self.actionable,
            "message": self.message,
            "context": self.context,
            "cause_type": type(self.cause).__name__ if self.cause else None,
            "cause_message": str(self.cause) if self.cause else None,
        }


class SafetyCriticalError(DeskError):
    """Trade execution rejects, compliance gate denied, audit chain break,
    permission violation, live-vs-demo isolation breach.

    Action: fail-fast, halt strat, CRITICAL alert, NEVER retry.
    """

    category = ErrorCategory.SAFETY_CRITICAL
    severity = Severity.CRITICAL


class TransientError(DeskError):
    """Telegram timeout, calendar API 503, Claude SDK rate-limit.

    Action: retry with backoff (3 attempts, 1s/2s/4s + jitter).
    """

    category = ErrorCategory.RECOVERABLE_TRANSIENT
    severity = Severity.WARN


class PersistentError(DeskError):
    """DB lock contention, file system full, MT5 disconnect.

    Action: 1 retry, then escalate to circuit breaker.
    """

    category = ErrorCategory.RECOVERABLE_PERSISTENT
    severity = Severity.WARN


class ObservabilityError(DeskError):
    """Log write fail, metric calc fail.

    Action: degrade silently, internal counter, never block core flow.
    """

    category = ErrorCategory.OBSERVABILITY
    severity = Severity.INFO


class ConfigError(DeskError):
    """Schema validation fail, locked-field override attempt, drift detected.

    Action: fail-fast on validation, block-on-drift per layer (doctrine §15.5).
    """

    category = ErrorCategory.CONFIG
    severity = Severity.WARN


class ProgrammingBug(DeskError):
    """NoneType, AssertionError, KeyError caught at module boundary.

    Action: alert CRITICAL, capture stack + state snapshot, post-mortem trigger.
    """

    category = ErrorCategory.PROGRAMMING_BUG
    severity = Severity.CRITICAL

    @classmethod
    def wrap(cls, exc: Exception, *, context: dict[str, Any] | None = None) -> ProgrammingBug:
        """Wrap an unexpected native exception at a module boundary."""
        return cls(
            f"{type(exc).__name__}: {exc}",
            context=context,
            cause=exc,
        )
