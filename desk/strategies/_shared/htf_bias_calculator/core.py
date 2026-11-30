"""Higher-timeframe bias calculator with 3 modes. Pure functions.

Reproduces V17 SOL `htf_bias_mode` semantics so the platform strategy
matches the research backtest 1:1 on the bias-filter step.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from modules.candle_importer.models import Bar

BiasMode = Literal["strict", "allow_flat", "disabled"]


@dataclass(frozen=True)
class BiasResult:
    """Result of an HTF bias computation."""

    score: float  # percent change over lookback (positive = up, negative = down)
    lookback_bars: int
    # Categorical interpretation given the score and the strict threshold
    direction: Literal["up", "down", "flat"]


def compute_htf_bias(
    bars: Sequence[Bar],
    lookback: int = 20,
    flat_threshold: float = 0.005,
    ema_period: int | None = None,
) -> BiasResult:
    """Compute HTF bias from the last `lookback` bars.

    Two computation modes:

    Raw mode (ema_period=None, default):
        score = (close_now - close_lookback_ago) / close_lookback_ago
        Direct close-to-close percent change.

    EMA-smoothed mode (ema_period=N):
        Compute EMA(N) of close series with adjust=False semantics
        (matches pandas `ewm(span=N, adjust=False).mean()`), then:
        score = (ema_now - ema_lookback_ago) / ema_lookback_ago
        Smoothed slope — V17 SOL Liquidity Sweep Reversion uses this with
        ema_period=50, lookback=4 on H4 bars (HTF_BIAS_EMA_PERIOD=50,
        HTF_BIAS_SLOPE_LOOKBACK=4 in research strategy.py:482-510).

    Args:
        bars: chronological HTF bars (e.g. H1, H4). For raw mode need >= lookback+1;
              for EMA mode need >= ema_period + lookback for proper warm-up.
        lookback: how many bars back to anchor the trend score (default 20).
        flat_threshold: |score| at or below this counts as "flat" (default 0.5%).
        ema_period: when set, compute EMA(ema_period) of close and use slope of
                    EMA instead of raw close. V17 uses 50.

    Returns:
        BiasResult with raw score + categorical direction.

    Raises:
        ValueError: if lookback < 1, ema_period < 1 (when set), not enough bars,
                    or the anchor value is 0.
    """
    if lookback < 1:
        raise ValueError(f"lookback must be >= 1, got {lookback}")

    if ema_period is None:
        # ---- Raw close mode (1.0.0 / 1.1.0 behavior) ----
        if len(bars) < lookback + 1:
            raise ValueError(
                f"need at least {lookback + 1} bars for lookback={lookback}, got {len(bars)}"
            )
        value_now = bars[-1].close
        value_ago = bars[-1 - lookback].close
    else:
        # ---- EMA-smoothed mode (1.2.0, V17 semantics) ----
        if ema_period < 1:
            raise ValueError(f"ema_period must be >= 1 when set, got {ema_period}")
        if len(bars) < ema_period + lookback:
            raise ValueError(
                f"need at least {ema_period + lookback} bars for ema_period={ema_period} "
                f"+ lookback={lookback}, got {len(bars)}"
            )
        ema_series = _compute_ema_series([b.close for b in bars], ema_period)
        value_now = ema_series[-1]
        value_ago = ema_series[-1 - lookback]

    if value_ago == 0:
        raise ValueError("anchor value is 0; cannot compute percent change")
    score = (value_now - value_ago) / value_ago
    if score > flat_threshold:
        direction = "up"
    elif score < -flat_threshold:
        direction = "down"
    else:
        direction = "flat"
    return BiasResult(score=score, lookback_bars=lookback, direction=direction)


def _compute_ema_series(values: list[float], period: int) -> list[float]:
    """EMA with `adjust=False` semantics — matches pandas
    `ewm(span=period, adjust=False).mean()` byte-for-byte.

    Seed = first value. Subsequent: ema_i = alpha*value_i + (1-alpha)*ema_{i-1}
    where alpha = 2 / (period + 1).

    Pure function. Used internally by compute_htf_bias when ema_period is set.
    """
    if not values:
        return []
    alpha = 2.0 / (period + 1)
    out = [values[0]]
    for v in values[1:]:
        out.append(alpha * v + (1.0 - alpha) * out[-1])
    return out


def allow_trade(
    bias: BiasResult,
    proposed_direction: Literal["long", "short"],
    mode: BiasMode = "strict",
    allow_flat_block_threshold: float = 0.015,
) -> bool:
    """Decide whether the proposed trade direction is permitted by the HTF bias.

    Mirrors the V17 SOL Liquidity Sweep Reversion semantics (the same logic the
    template carries inline).
    V17 trades a LOCAL sweep reversal but only when the HIGHER-TF trend
    supports the reversal direction — i.e. block when HTF strongly moves
    *against* the proposed direction (the local sweep was just a pullback
    in the bigger trend going the other way).

    Strict (V17 baseline before sub-7g optimization):
        - Block when proposed direction OPPOSES the HTF slope:
          * proposed=short AND HTF=up → BLOCK (sweep up was pullback in uptrend)
          * proposed=long  AND HTF=down → BLOCK (sweep down was pullback in downtrend)
        - Otherwise ALLOW (including flat HTF — strict mode in V17 research
          does NOT block on flat; the `flat_threshold` in compute_htf_bias
          (default 0.5%) is what defines flat, so a strict mode that also
          blocked flat would be over-tight).

    Allow_flat (V17 ship config — looser than strict):
        - Block only when HTF moves STRONGLY against the proposed direction
          AND |score| > allow_flat_block_threshold (default 1.5%, matching
          research V17's `diff_pct > 0.015` / `diff_pct < -0.015` gates).
        - Otherwise ALLOW (incl. flat, mildly opposing, aligned).

    Disabled:
        - Always allow (no filter)

    Args:
        bias: BiasResult from compute_htf_bias
        proposed_direction: the trade direction strategy wants to take
        mode: which of the 3 bias modes
        allow_flat_block_threshold: in allow_flat mode, only block when
                                    |score| exceeds this (default 1.5%)

    Returns:
        True if the trade is permitted, False if blocked.
    """
    if mode == "disabled":
        return True

    if mode == "strict":
        # Block ONLY when proposed direction opposes a non-flat HTF slope.
        # Flat HTF falls through to ALLOW (matches research V17 strict mode
        # which has no flat-block branch — see strategy.py:482-489).
        if bias.direction == "flat":
            return True
        return not (
            (proposed_direction == "short" and bias.direction == "up")
            or (proposed_direction == "long" and bias.direction == "down")
        )

    if mode == "allow_flat":
        # Looser threshold: only block when HTF moves STRONGLY against the
        # proposed direction. Below the threshold, allow (flat or mild).
        score_abs = abs(bias.score)
        if score_abs <= allow_flat_block_threshold:
            return True  # flat or mildly trending → allow
        # Strong slope — block if it OPPOSES the proposed direction
        return not (
            (proposed_direction == "short" and bias.direction == "up")
            or (proposed_direction == "long" and bias.direction == "down")
        )

    raise ValueError(f"Unknown bias mode: {mode!r}")
