"""Idempotency check helpers. Doctrine §16.3.

Before any retry, the caller must verify the operation is either:
  (a) inherently idempotent (e.g. GET, DB write with UNIQUE constraint), or
  (b) safe to repeat by checking a correlation_id has not been processed yet.

This module provides `IdempotencyKey` (a wrapper) and `idempotency_check`
(an in-memory deduplicator). For DB-backed dedup, use a UNIQUE constraint
on correlation_id in the relevant table.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field


@dataclass(frozen=True)
class IdempotencyKey:
    """A key for deduplication. Use correlation_id from audit chain
    or a deterministic hash of the operation's inputs.
    """

    value: str

    @classmethod
    def from_str(cls, raw: str) -> IdempotencyKey:
        return cls(raw)


@dataclass
class _SeenRegistry:
    seen: set[str] = field(default_factory=set)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def check_and_set(self, key: str) -> bool:
        """Returns True if key is new (proceed). False if already seen (skip)."""
        with self.lock:
            if key in self.seen:
                return False
            self.seen.add(key)
            return True

    def clear(self) -> None:
        with self.lock:
            self.seen.clear()


_default_registry = _SeenRegistry()


def idempotency_check(
    key: IdempotencyKey | str,
    *,
    registry: _SeenRegistry | None = None,
) -> bool:
    """In-memory dedup. Returns True if op should proceed, False if duplicate.

    For production use cases that span process restart, back this with a DB
    UNIQUE constraint and call this only as the first-line cheap check.

    Note: registry argument exists primarily for testing; default is a
    process-wide singleton.
    """
    raw = key.value if isinstance(key, IdempotencyKey) else key
    return (registry or _default_registry).check_and_set(raw)


def reset_default_registry() -> None:
    """Test helper: clear the process-wide singleton between tests."""
    _default_registry.clear()


__all__ = [
    "IdempotencyKey",
    "idempotency_check",
    "reset_default_registry",
]


# Internal export for test fixture access
_INTERNAL_DEFAULT_REGISTRY = _default_registry  # noqa: F841 (used by tests)
