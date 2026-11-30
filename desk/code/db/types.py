"""Exact money storage on SQLite.

SQLite has no DECIMAL: a `Float` column stores a binary float, so `SUM(pnl_usd)` over
thousands of trades accumulates representation error and two views of the same money
can disagree in the last digits. Money columns therefore store **integer micro-units**
(1e-6 of the account currency) while the platform keeps reading and writing floats:
each write is quantized once, and aggregation in SQL is exact.

Micro-units rather than cents on purpose — broker commissions and swap can carry more
than two decimals, and rounding those on the way in would destroy information the
broker actually sent.

Ratios, prices, lots and percentages stay `Float`: they are not sums of money, and the
conversion would add risk without removing any drift.
"""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from sqlalchemy import Integer
from sqlalchemy.engine.interfaces import Dialect
from sqlalchemy.types import TypeDecorator

MICROS_PER_UNIT = 1_000_000


class UsdMicros(TypeDecorator):
    """INTEGER micro-units in SQLite, float in Python.

    `123.45` is stored as `123450000`; reading it back yields `123.45` again. The
    quantization is HALF_UP so an existing float like `1.005` lands on the cent a
    human would expect rather than on the binary-float neighbour.
    """

    impl = Integer
    cache_ok = True

    def process_bind_param(self, value: Any, dialect: Dialect) -> int | None:
        if value is None:
            return None
        quantity = (
            value.scaleb(6)
            if isinstance(value, Decimal)
            # str() of a float is the shortest exact round-trip repr, so 0.1 becomes
            # Decimal("0.1") — not 0.1000000000000000055511151231257827.
            else Decimal(str(value)).scaleb(6)
        )
        return int(quantity.to_integral_value(rounding=ROUND_HALF_UP))

    def process_result_value(self, value: Any, dialect: Dialect) -> float | None:
        if value is None:
            return None
        return int(value) / MICROS_PER_UNIT


__all__ = ["MICROS_PER_UNIT", "UsdMicros"]
