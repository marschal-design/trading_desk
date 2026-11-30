"""Classical candle pattern detection. Pure functions."""

from __future__ import annotations

from typing import Literal

from modules.candle_importer.models import Bar


def _body(bar: Bar) -> float:
    """Absolute body size (|close - open|)."""
    return abs(bar.close - bar.open)


def _range(bar: Bar) -> float:
    """Bar range (high - low)."""
    return bar.high - bar.low


def _upper_wick(bar: Bar) -> float:
    """Length of upper wick."""
    return bar.high - max(bar.open, bar.close)


def _lower_wick(bar: Bar) -> float:
    """Length of lower wick."""
    return min(bar.open, bar.close) - bar.low


def is_engulfing(
    prev: Bar,
    cur: Bar,
    direction: Literal["bullish", "bearish", "auto"] = "auto",
) -> bool:
    """True if `cur` engulfs `prev`'s body.

    Bullish: prev bar is red (close < open), cur bar is green (close > open),
             cur.open <= prev.close AND cur.close >= prev.open.
    Bearish: mirror — prev green, cur red, cur.open >= prev.close AND
             cur.close <= prev.open.

    Args:
        prev: prior bar
        cur: current bar
        direction: "bullish" / "bearish" to filter; "auto" returns True for
                   either direction.

    Returns:
        True if engulfing pattern matches the requested direction.
    """
    prev_red = prev.close < prev.open
    prev_green = prev.close > prev.open
    cur_red = cur.close < cur.open
    cur_green = cur.close > cur.open

    bullish = (
        prev_red and cur_green
        and cur.open <= prev.close
        and cur.close >= prev.open
    )
    bearish = (
        prev_green and cur_red
        and cur.open >= prev.close
        and cur.close <= prev.open
    )

    if direction == "bullish":
        return bullish
    if direction == "bearish":
        return bearish
    return bullish or bearish


def is_pin_bar(bar: Bar, min_wick_ratio: float = 2.0) -> bool:
    """True if bar has one dominant wick at least `min_wick_ratio`× the body.

    A pin bar (a.k.a. hammer / hanging man / shooting star) has a long wick
    on one side and a small body. Direction is implicit from which wick is
    long (caller decides bullish vs bearish via wick position).

    Args:
        bar: candidate bar
        min_wick_ratio: minimum wick/body ratio for the dominant wick.
                        Default 2.0 = wick at least 2× body.

    Returns:
        True if the longer wick is >= min_wick_ratio × body.
    """
    body = _body(bar)
    if body == 0:
        # Doji — treat as not-a-pin-bar (use is_doji instead)
        return False
    upper = _upper_wick(bar)
    lower = _lower_wick(bar)
    dominant_wick = max(upper, lower)
    return dominant_wick >= min_wick_ratio * body


def is_doji(bar: Bar, max_body_ratio: float = 0.1) -> bool:
    """True if bar's body is very small relative to its range.

    Doji = indecision bar with open ≈ close. By default, body must be <= 10%
    of range.

    Args:
        bar: candidate
        max_body_ratio: maximum body/range ratio. Default 0.1 = body at most
                        10% of range.

    Returns:
        True if it's a doji.

    Note:
        Zero-range bars (high == low) are treated as doji.
    """
    rng = _range(bar)
    if rng == 0:
        return True
    return _body(bar) / rng <= max_body_ratio


def is_inside_bar(prev: Bar, cur: Bar) -> bool:
    """True if `cur` is entirely contained within `prev`'s high/low range.

    Inside bar = cur.high < prev.high AND cur.low > prev.low. Equal highs
    or equal lows do NOT count (strict containment).
    """
    return cur.high < prev.high and cur.low > prev.low


def is_marubozu(bar: Bar, max_wick_ratio: float = 0.05) -> bool:
    """True if bar has minimal wicks (essentially open-to-close move).

    Marubozu = body is nearly the full range. Both wicks must be at most
    `max_wick_ratio`× the range.

    Args:
        bar: candidate
        max_wick_ratio: maximum (wick/range) for both wicks. Default 0.05 =
                        each wick at most 5% of range.

    Returns:
        True if both wicks are within the threshold.
    """
    rng = _range(bar)
    if rng == 0:
        return False  # zero-range bar is a doji, not a marubozu
    upper = _upper_wick(bar)
    lower = _lower_wick(bar)
    return (upper / rng <= max_wick_ratio) and (lower / rng <= max_wick_ratio)
