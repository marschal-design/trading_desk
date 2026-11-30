"""Jitter randomness check. Doctrine §16.3 — ±20% jitter."""

from __future__ import annotations

from errors.retry import RetryPolicy, _backoff_seconds


def test_backoff_zero_when_base_zero() -> None:
    policy = RetryPolicy(max_retries=0, backoff_base_s=0)
    assert _backoff_seconds(0, policy) == 0.0


def test_backoff_grows_exponentially() -> None:
    policy = RetryPolicy(max_retries=3, backoff_base_s=1.0, jitter_pct=0.0)
    assert _backoff_seconds(0, policy) == 1.0
    assert _backoff_seconds(1, policy) == 2.0
    assert _backoff_seconds(2, policy) == 4.0
    assert _backoff_seconds(3, policy) == 8.0


def test_jitter_within_band() -> None:
    policy = RetryPolicy(max_retries=3, backoff_base_s=10.0, jitter_pct=0.20)
    samples = [_backoff_seconds(0, policy) for _ in range(200)]

    # base = 10. jitter band = ±2 → samples in [8, 12]
    assert all(8.0 <= s <= 12.0 for s in samples)

    # check we actually jitter (not stuck at base)
    assert min(samples) < 10.0
    assert max(samples) > 10.0


def test_jitter_zero_pct_is_deterministic() -> None:
    policy = RetryPolicy(max_retries=3, backoff_base_s=5.0, jitter_pct=0.0)
    assert _backoff_seconds(0, policy) == 5.0
    assert _backoff_seconds(1, policy) == 10.0
