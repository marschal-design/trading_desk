"""@with_retry decorator. Doctrine §16.3.

Per-category retry policy with exponential backoff + ±20% jitter.
Zero retry on safety-critical paths (NEVER retry).
"""

from __future__ import annotations

import asyncio
import inspect
import random
import time
from collections.abc import Callable
from dataclasses import dataclass
from functools import wraps
from typing import TypeVar

from .taxonomy import (
    ConfigError,
    DeskError,
    ErrorCategory,
    PersistentError,
    ProgrammingBug,
    SafetyCriticalError,
    TransientError,
)

T = TypeVar("T")


@dataclass(frozen=True)
class RetryPolicy:
    max_retries: int
    backoff_base_s: float  # initial wait; doubled per attempt
    jitter_pct: float = 0.20


# Per category. Doctrine §16.3 table.
RETRY_POLICIES: dict[ErrorCategory, RetryPolicy] = {
    ErrorCategory.RECOVERABLE_TRANSIENT: RetryPolicy(max_retries=3, backoff_base_s=1.0),
    ErrorCategory.RECOVERABLE_PERSISTENT: RetryPolicy(max_retries=1, backoff_base_s=5.0),
    ErrorCategory.OBSERVABILITY: RetryPolicy(max_retries=0, backoff_base_s=0),
    ErrorCategory.SAFETY_CRITICAL: RetryPolicy(max_retries=0, backoff_base_s=0),
    ErrorCategory.CONFIG: RetryPolicy(max_retries=0, backoff_base_s=0),
    ErrorCategory.PROGRAMMING_BUG: RetryPolicy(max_retries=0, backoff_base_s=0),
}


def _backoff_seconds(attempt: int, policy: RetryPolicy) -> float:
    """Exponential backoff: base * 2^attempt, jittered ±jitter_pct."""
    if policy.backoff_base_s == 0:
        return 0.0
    base = policy.backoff_base_s * (2**attempt)
    jitter = base * policy.jitter_pct
    return base + random.uniform(-jitter, jitter)


def with_retry(
    *,
    category: ErrorCategory,
    policy: RetryPolicy | None = None,
) -> Callable[[Callable[..., T]], Callable[..., T]]:
    """Decorator: retry on category-matched DeskError, per RETRY_POLICIES.

    Safety-critical = zero retry by design (RETRY_POLICIES enforces).
    Idempotency check is the caller's responsibility — see idempotency.py.

    Works for sync and async functions. Falls through (re-raises) on
    non-DeskError exceptions; those should be wrapped via ProgrammingBug
    at the module boundary, not retried here.
    """
    effective_policy = policy or RETRY_POLICIES[category]

    def decorator(func: Callable[..., T]) -> Callable[..., T]:
        is_async = inspect.iscoroutinefunction(func)

        if is_async:

            @wraps(func)
            async def async_wrapper(*args, **kwargs):  # type: ignore[no-untyped-def]
                last_exc: DeskError | None = None
                for attempt in range(effective_policy.max_retries + 1):
                    try:
                        return await func(*args, **kwargs)
                    except DeskError as exc:
                        if exc.category != category:
                            raise
                        last_exc = exc
                        if attempt >= effective_policy.max_retries:
                            break
                        wait = _backoff_seconds(attempt, effective_policy)
                        if wait > 0:
                            await asyncio.sleep(wait)
                assert last_exc is not None
                raise last_exc

            return async_wrapper  # type: ignore[return-value]

        @wraps(func)
        def sync_wrapper(*args, **kwargs):  # type: ignore[no-untyped-def]
            last_exc: DeskError | None = None
            for attempt in range(effective_policy.max_retries + 1):
                try:
                    return func(*args, **kwargs)
                except DeskError as exc:
                    if exc.category != category:
                        raise
                    last_exc = exc
                    if attempt >= effective_policy.max_retries:
                        break
                    wait = _backoff_seconds(attempt, effective_policy)
                    if wait > 0:
                        time.sleep(wait)
            assert last_exc is not None
            raise last_exc

        return sync_wrapper  # type: ignore[return-value]

    return decorator


__all__ = [
    "RETRY_POLICIES",
    "RetryPolicy",
    "with_retry",
]


# Suppress the unused-import linting noise for re-exports below; these are
# imported here so callers can `from errors.retry import ConfigError, ...`
# without circular paths during early bootstrap. They remain canonical in
# taxonomy.py.
_ = (
    ConfigError,
    PersistentError,
    ProgrammingBug,
    SafetyCriticalError,
    TransientError,
)
