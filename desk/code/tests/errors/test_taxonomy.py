"""Tests for errors.taxonomy. Doctrine §16.2."""

from __future__ import annotations

import pytest

from errors.taxonomy import (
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


class TestDeskErrorBase:
    def test_subclasses_have_correct_category(self) -> None:
        assert SafetyCriticalError.category is ErrorCategory.SAFETY_CRITICAL
        assert TransientError.category is ErrorCategory.RECOVERABLE_TRANSIENT
        assert PersistentError.category is ErrorCategory.RECOVERABLE_PERSISTENT
        assert ObservabilityError.category is ErrorCategory.OBSERVABILITY
        assert ConfigError.category is ErrorCategory.CONFIG
        assert ProgrammingBug.category is ErrorCategory.PROGRAMMING_BUG

    def test_subclasses_have_severity(self) -> None:
        assert SafetyCriticalError.severity is Severity.CRITICAL
        assert TransientError.severity is Severity.WARN
        assert PersistentError.severity is Severity.WARN
        assert ObservabilityError.severity is Severity.INFO
        assert ConfigError.severity is Severity.WARN
        assert ProgrammingBug.severity is Severity.CRITICAL

    def test_default_actionable_true(self) -> None:
        err = TransientError("network down")
        assert err.actionable is True

    def test_str_contains_category_and_severity(self) -> None:
        err = SafetyCriticalError("broker reject", context={"order_id": 42})
        s = str(err)
        assert "safety_critical" in s
        assert "critical" in s
        assert "broker reject" in s
        assert "order_id=42" in s

    def test_to_dict_serializable(self) -> None:
        cause = ValueError("bad input")
        err = ProgrammingBug.wrap(cause, context={"path": "/foo"})
        d = err.to_dict()
        assert d["category"] == "programming_bug"
        assert d["severity"] == "critical"
        assert d["context"] == {"path": "/foo"}
        assert d["cause_type"] == "ValueError"
        assert d["cause_message"] == "bad input"


class TestProgrammingBugWrap:
    def test_wrap_preserves_original_exception(self) -> None:
        original = KeyError("missing")
        wrapped = ProgrammingBug.wrap(original, context={"caller": "test"})
        assert wrapped.cause is original
        assert "KeyError" in wrapped.message
        assert wrapped.context == {"caller": "test"}

    def test_wrap_works_without_context(self) -> None:
        wrapped = ProgrammingBug.wrap(RuntimeError("oops"))
        assert wrapped.context == {}
        assert wrapped.cause is not None


class TestRaiseAndCatch:
    def test_can_raise_and_catch_subclass(self) -> None:
        with pytest.raises(SafetyCriticalError) as exc_info:
            raise SafetyCriticalError("compliance gate denied")
        assert exc_info.value.category is ErrorCategory.SAFETY_CRITICAL

    def test_can_catch_via_base(self) -> None:
        with pytest.raises(DeskError):
            raise TransientError("calendar API 503")

    def test_can_distinguish_categories_in_handler(self) -> None:
        for err_cls, expected in (
            (SafetyCriticalError, ErrorCategory.SAFETY_CRITICAL),
            (TransientError, ErrorCategory.RECOVERABLE_TRANSIENT),
            (ConfigError, ErrorCategory.CONFIG),
        ):
            try:
                raise err_cls("test")
            except DeskError as exc:
                assert exc.category is expected
