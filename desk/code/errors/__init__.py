"""Error taxonomy + retry primitives. Doctrine §16."""

from .idempotency import IdempotencyKey, idempotency_check
from .retry import with_retry
from .taxonomy import (
    ConfigError,
    DeskError,
    ErrorCategory,
    ObservabilityError,
    PersistentError,
    ProgrammingBug,
    SafetyCriticalError,
    Severity,
    TransientError,
)

__all__ = [
    "ConfigError",
    "DeskError",
    "ErrorCategory",
    "IdempotencyKey",
    "ObservabilityError",
    "PersistentError",
    "ProgrammingBug",
    "SafetyCriticalError",
    "Severity",
    "TransientError",
    "idempotency_check",
    "with_retry",
]
