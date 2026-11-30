"""Risk-to-lots conversion + margin computation. Pure functions with DI."""

from __future__ import annotations

from collections.abc import Callable

PipValueResolver = Callable[[str, str], float]
"""Resolves pip value in USD per lot for (broker, instrument).
Example: ('icmarkets', 'AUDUSD') → 10.0 (USD per pip per 1.0 lot)."""

LeverageResolver = Callable[[str, str], float]
"""Resolves max leverage for (broker, instrument).
Example: ('icmarkets', 'AUDUSD') → 500.0."""


def compute_lots_for_risk(
    *,
    risk_usd: float,
    sl_pips: float,
    instrument: str,
    broker: str,
    pip_value_fn: PipValueResolver,
    min_lots: float = 0.01,
    max_lots: float = 100.0,
    lot_step: float = 0.01,
) -> float:
    """Compute lot size such that `sl_pips` of adverse movement costs `risk_usd`.

    Formula: lots = risk_usd / (sl_pips × pip_value_per_lot).

    Output is clamped to `[min_lots, max_lots]` and rounded DOWN to the
    nearest `lot_step` (never over-risk by rounding up).

    Args:
        risk_usd: dollar amount risked on this trade (must be > 0)
        sl_pips: distance from entry to stop in pips (must be > 0)
        instrument: symbol (e.g. "AUDUSD", "XAUUSD", "SOLUSD")
        broker: broker key (e.g. "icmarkets", "ftmo", "pepperstone")
        pip_value_fn: resolver for pip value per lot in USD
        min_lots: broker-minimum tradable size
        max_lots: upper safety cap (raises if computed > max_lots? No — clamps)
        lot_step: increment (typically 0.01 for major brokers)

    Returns:
        Lots, rounded down to lot_step, clamped to [min_lots, max_lots].

    Raises:
        ValueError: if risk_usd <= 0, sl_pips <= 0, or pip_value <= 0
    """
    if risk_usd <= 0:
        raise ValueError(f"risk_usd must be > 0, got {risk_usd}")
    if sl_pips <= 0:
        raise ValueError(f"sl_pips must be > 0, got {sl_pips}")
    pip_value = pip_value_fn(broker, instrument)
    if pip_value <= 0:
        raise ValueError(
            f"pip_value resolver returned non-positive value {pip_value} for"
            f" ({broker}, {instrument})"
        )

    raw_lots = risk_usd / (sl_pips * pip_value)
    # Round DOWN to step (never over-risk)
    stepped = (int(raw_lots / lot_step)) * lot_step
    # Clamp
    clamped = max(min_lots, min(max_lots, stepped))
    # Normalize float precision (avoid 0.030000000004)
    return round(clamped, _decimals_for(lot_step))


def compute_margin_required(
    *,
    lots: float,
    instrument: str,
    broker: str,
    price: float,
    leverage_fn: LeverageResolver,
    contract_size: float = 100_000.0,
) -> float:
    """Compute margin (USD) required for `lots` of `instrument` at `price`.

    Formula: margin = lots × contract_size × price / leverage.

    Default contract_size = 100k (FX major standard lot). For crypto CFDs,
    metals, indices: caller passes correct contract_size (e.g. SOLUSD on
    IC Markets CFD = 1 lot is typically 100 SOL, depends on broker spec).

    Args:
        lots: position size in lots
        instrument: symbol
        broker: broker key
        price: current market price
        leverage_fn: resolver returning max leverage for the pair
        contract_size: units per 1.0 lot (default 100k for FX major)

    Returns:
        Margin required in USD.

    Raises:
        ValueError: on non-positive inputs or leverage <= 0.
    """
    if lots <= 0:
        raise ValueError(f"lots must be > 0, got {lots}")
    if price <= 0:
        raise ValueError(f"price must be > 0, got {price}")
    if contract_size <= 0:
        raise ValueError(f"contract_size must be > 0, got {contract_size}")
    leverage = leverage_fn(broker, instrument)
    if leverage <= 0:
        raise ValueError(
            f"leverage resolver returned non-positive value {leverage} for"
            f" ({broker}, {instrument})"
        )
    return lots * contract_size * price / leverage


def _decimals_for(step: float) -> int:
    """Number of decimal places implied by a lot step (e.g. 0.01 → 2)."""
    s = f"{step:.10f}".rstrip("0")
    if "." not in s:
        return 0
    return len(s.split(".", 1)[1])
