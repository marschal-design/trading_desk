"""Tests for errors.idempotency. Doctrine §16.3."""

from __future__ import annotations

import threading

import pytest

from errors.idempotency import IdempotencyKey, idempotency_check, reset_default_registry


@pytest.fixture(autouse=True)
def _clean_registry():
    reset_default_registry()
    yield
    reset_default_registry()


def test_first_call_returns_true() -> None:
    assert idempotency_check("op-1") is True


def test_duplicate_call_returns_false() -> None:
    assert idempotency_check("op-1") is True
    assert idempotency_check("op-1") is False


def test_different_keys_independent() -> None:
    assert idempotency_check("op-A") is True
    assert idempotency_check("op-B") is True
    assert idempotency_check("op-A") is False
    assert idempotency_check("op-B") is False


def test_idempotency_key_wrapper() -> None:
    key = IdempotencyKey("op-X")
    assert idempotency_check(key) is True
    assert idempotency_check(key) is False


def test_thread_safe_under_contention() -> None:
    """100 threads racing on same key — exactly one should win."""
    results = []
    barrier = threading.Barrier(50)

    def worker() -> None:
        barrier.wait()
        results.append(idempotency_check("contested-key"))

    threads = [threading.Thread(target=worker) for _ in range(50)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    # exactly one True (the winner), 49 False
    assert sum(1 for r in results if r is True) == 1
    assert sum(1 for r in results if r is False) == 49


def test_reset_clears_state() -> None:
    idempotency_check("op-Z")
    reset_default_registry()
    assert idempotency_check("op-Z") is True
