"""Trailing-stop computations. Pure functions."""

from __future__ import annotations

from typing import Literal


def compute_atr_trail(
    *,
    direction: Literal["long", "short"],
    current_price: float,
    current_sl: float,
    atr: float,
    multiplier: float = 3.0,
) -> float:
    """ATR-based trailing stop.

    Long: new SL = current_price - multiplier * ATR. Returned SL is never
          lower than current_sl (monotonic tighten).
    Short: new SL = current_price + multiplier * ATR. Never higher than current.

    Args:
        direction: position direction
        current_price: latest close
        current_sl: current stop price
        atr: ATR at this point
        multiplier: ATR multiplier (default 3.0 Wilder)

    Returns:
        New SL price (== current_sl if proposed trail is worse).

    Raises:
        ValueError: atr <= 0 or multiplier < 0.
    """
    if atr <= 0:
        raise ValueError(f"atr must be > 0, got {atr}")
    if multiplier < 0:
        raise ValueError(f"multiplier must be >= 0, got {multiplier}")
    if direction == "long":
        proposed = current_price - multiplier * atr
        return max(current_sl, proposed)
    if direction == "short":
        proposed = current_price + multiplier * atr
        return min(current_sl, proposed)
    raise ValueError(f"direction must be long/short, got {direction!r}")


def compute_fixed_pip_trail(
    *,
    direction: Literal["long", "short"],
    current_price: float,
    current_sl: float,
    pip_size: float,
    pip_distance: float,
) -> float:
    """Fixed-distance trailing stop.

    Long: new SL = current_price - pip_distance * pip_size. Monotonic.
    Short: mirror.

    Args:
        direction: position direction
        current_price: latest close
        current_sl: current stop price
        pip_size: 0.0001 for AUDUSD, 0.01 for XAUUSD, etc.
        pip_distance: how many pips behind price the SL should sit

    Returns:
        New SL price (monotonic — never moves against position).
    """
    if pip_size <= 0:
        raise ValueError(f"pip_size must be > 0, got {pip_size}")
    if pip_distance < 0:
        raise ValueError(f"pip_distance must be >= 0, got {pip_distance}")
    delta = pip_distance * pip_size
    if direction == "long":
        return max(current_sl, current_price - delta)
    if direction == "short":
        return min(current_sl, current_price + delta)
    raise ValueError(f"direction must be long/short, got {direction!r}")


def compute_chandelier_trail(
    *,
    direction: Literal["long", "short"],
    highest_high: float,
    lowest_low: float,
    atr: float,
    multiplier: float = 3.0,
    current_sl: float,
) -> float:
    """Chandelier exit — Charles LeBeau's trailing-stop method.

    Long: SL = highest_high_since_entry - multiplier * ATR
    Short: SL = lowest_low_since_entry + multiplier * ATR

    The proposed SL is clamped to `current_sl` so the stop only ever
    TIGHTENS. Without this clamp an ATR spike on a high-volatility bar
    would move the chandelier stop backwards (loosen it) — violating the
    "never move SL backwards" contract shared by `compute_atr_trail`.

    Args:
        direction: position direction
        highest_high: rolling high since entry (long uses this)
        lowest_low: rolling low since entry (short uses this)
        atr: ATR at this point
        multiplier: ATR multiplier (default 3.0)
        current_sl: current stop price (for the monotonic clamp)

    Returns:
        New chandelier SL price (never looser than current_sl).
    """
    if atr <= 0:
        raise ValueError(f"atr must be > 0, got {atr}")
    if multiplier < 0:
        raise ValueError(f"multiplier must be >= 0, got {multiplier}")
    if direction == "long":
        proposed = highest_high - multiplier * atr
        return max(current_sl, proposed)
    if direction == "short":
        proposed = lowest_low + multiplier * atr
        return min(current_sl, proposed)
    raise ValueError(f"direction must be long/short, got {direction!r}")
