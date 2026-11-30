"""FrozenClock — convenience wrapper around freezegun for our tests.

Doctrine §14.3: time/timezone tests use freezegun. This module just
gives us a consistent way to reference it (and a UTC convenience
factory).
"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from datetime import UTC, datetime

import freezegun


@contextlib.contextmanager
def frozen_at(when: datetime) -> Iterator[None]:
    """Freeze datetime.now() at `when` for the duration of the block."""
    with freezegun.freeze_time(when):
        yield


def utc(year: int, month: int, day: int, hour: int = 0, minute: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=UTC)


__all__ = [
    "frozen_at",
    "utc",
]
