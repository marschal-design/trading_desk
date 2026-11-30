"""Tests for errors.retry. Doctrine §16.3 — retry policies + zero-retry on safety-critical."""

from __future__ import annotations

import asyncio

import pytest

from errors.retry import RETRY_POLICIES, with_retry
from errors.taxonomy import (
    ConfigError,
    ErrorCategory,
    ObservabilityError,
    PersistentError,
    ProgrammingBug,
    SafetyCriticalError,
    TransientError,
)


class _Counter:
    """Helper: track call count for retry assertions."""

    def __init__(self) -> None:
        self.n = 0

    def inc(self) -> int:
        self.n += 1
        return self.n


@pytest.fixture(autouse=True)
def fast_backoff(monkeypatch):
    """Globally zero out backoff sleep so tests are fast.

    We override RETRY_POLICIES backoff_base_s to 0 by patching `_backoff_seconds`.
    """
    from errors import retry as retry_mod

    monkeypatch.setattr(retry_mod, "_backoff_seconds", lambda *a, **kw: 0.0)


# -------- Per-category counts --------


class TestRetryCounts:
    def test_transient_retries_3_times(self) -> None:
        counter = _Counter()

        @with_retry(category=ErrorCategory.RECOVERABLE_TRANSIENT)
        def flaky() -> None:
            counter.inc()
            raise TransientError("network")

        with pytest.raises(TransientError):
            flaky()
        # initial + 3 retries = 4 total invocations
        assert counter.n == 4

    def test_persistent_retries_1_time(self) -> None:
        counter = _Counter()

        @with_retry(category=ErrorCategory.RECOVERABLE_PERSISTENT)
        def flaky() -> None:
            counter.inc()
            raise PersistentError("db lock")

        with pytest.raises(PersistentError):
            flaky()
        assert counter.n == 2  # initial + 1 retry

    def test_safety_critical_zero_retry(self) -> None:
        counter = _Counter()

        @with_retry(category=ErrorCategory.SAFETY_CRITICAL)
        def hard_fail() -> None:
            counter.inc()
            raise SafetyCriticalError("compliance gate")

        with pytest.raises(SafetyCriticalError):
            hard_fail()
        assert counter.n == 1  # NEVER retry

    def test_observability_zero_retry(self) -> None:
        counter = _Counter()

        @with_retry(category=ErrorCategory.OBSERVABILITY)
        def soft_fail() -> None:
            counter.inc()
            raise ObservabilityError("log write")

        with pytest.raises(ObservabilityError):
            soft_fail()
        assert counter.n == 1

    def test_config_zero_retry(self) -> None:
        counter = _Counter()

        @with_retry(category=ErrorCategory.CONFIG)
        def schema_fail() -> None:
            counter.inc()
            raise ConfigError("schema invalid")

        with pytest.raises(ConfigError):
            schema_fail()
        assert counter.n == 1

    def test_programming_bug_zero_retry(self) -> None:
        counter = _Counter()

        @with_retry(category=ErrorCategory.PROGRAMMING_BUG)
        def bug() -> None:
            counter.inc()
            raise ProgrammingBug("oops")

        with pytest.raises(ProgrammingBug):
            bug()
        assert counter.n == 1


# -------- Retry succeeds eventually --------


class TestRetrySuccess:
    def test_transient_succeeds_on_retry(self) -> None:
        counter = _Counter()

        @with_retry(category=ErrorCategory.RECOVERABLE_TRANSIENT)
        def flaky() -> str:
            n = counter.inc()
            if n < 3:
                raise TransientError("network")
            return "ok"

        result = flaky()
        assert result == "ok"
        assert counter.n == 3


# -------- Wrong category does not retry --------


class TestCategoryFiltering:
    def test_decorator_on_wrong_category_does_not_retry(self) -> None:
        """If the decorator is set to TRANSIENT but the function raises
        SAFETY_CRITICAL, it should propagate immediately without retrying.
        """
        counter = _Counter()

        @with_retry(category=ErrorCategory.RECOVERABLE_TRANSIENT)
        def hits_safety() -> None:
            counter.inc()
            raise SafetyCriticalError("wrong category to retry")

        with pytest.raises(SafetyCriticalError):
            hits_safety()
        assert counter.n == 1


# -------- Async support --------


class TestAsyncRetry:
    def test_async_transient_retries(self) -> None:
        counter = _Counter()

        @with_retry(category=ErrorCategory.RECOVERABLE_TRANSIENT)
        async def flaky() -> None:
            counter.inc()
            raise TransientError("async network")

        with pytest.raises(TransientError):
            asyncio.run(flaky())
        assert counter.n == 4  # initial + 3 retries

    def test_async_safety_critical_zero_retry(self) -> None:
        counter = _Counter()

        @with_retry(category=ErrorCategory.SAFETY_CRITICAL)
        async def hard_fail() -> None:
            counter.inc()
            raise SafetyCriticalError("async compliance")

        with pytest.raises(SafetyCriticalError):
            asyncio.run(hard_fail())
        assert counter.n == 1


# -------- Policy table sanity --------


class TestPoliciesTable:
    def test_all_categories_have_policy(self) -> None:
        for cat in ErrorCategory:
            assert cat in RETRY_POLICIES, f"missing policy for {cat}"

    def test_safety_critical_max_retries_zero(self) -> None:
        assert RETRY_POLICIES[ErrorCategory.SAFETY_CRITICAL].max_retries == 0

    def test_observability_max_retries_zero(self) -> None:
        assert RETRY_POLICIES[ErrorCategory.OBSERVABILITY].max_retries == 0

    def test_transient_max_retries_three(self) -> None:
        assert RETRY_POLICIES[ErrorCategory.RECOVERABLE_TRANSIENT].max_retries == 3
