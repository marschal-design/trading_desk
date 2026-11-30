"""RiskGovernor — the platform's authoritative position sizer (gatekeeper doctrine).

The platform — not the strategy — decides lot size, from risk-per-trade. This module is the
single sizing authority: given an account balance, a resolved risk%, and the entry/stop, it
returns the lots that put exactly `risk_pct` of balance at risk over the entry→stop distance,
or it REFUSES (fail closed) rather than ever over-risking the account.

Fail-closed cases (no lots returned):
  - unknown instrument (no spec) — never guess specs.
  - invalid inputs (balance/risk%/distance non-positive).
  - the risk-implied size is below the broker's volume_min — clamping UP to the minimum would
    over-risk, so we reject instead (the account can't take this trade within its risk budget).

Safe clamps (lots returned, never over-risk):
  - risk-implied size above volume_max → clamped DOWN to volume_max (under-risk, acceptable).
  - rounded DOWN to volume_step (never up).

Risk% precedence (resolve_risk_pct): most-specific set value wins (instance → template →
account), then clamped to the account CAP. With no explicit account cap, the platform default
(1%) is the cap — you must raise the account explicitly to allow more. See
desk/PHASE10_ACCOUNT_PROTECTION.md (D2).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from strategies._shared.risk_calculator import compute_lots_for_risk

from .instrument_specs import InstrumentSpecProvider, UnknownInstrumentError

_log = logging.getLogger(__name__)

PLATFORM_DEFAULT_RISK_PCT = 1.0
# Fixed notional that risk% is taken from (NOT live equity) — keeps per-trade risk
# constant as the account drifts. Default = the demo accounts' nominal size; a
# per-account override is a later sub-step. Stijn 2026-06-04: "moet gewoon vast zijn".
DEFAULT_RISK_BASE_USD = 100_000.0


def resolve_risk_pct(
    *,
    account_pct: float | None,
    template_pct: float | None,
    instance_pct: float | None,
    platform_default: float = PLATFORM_DEFAULT_RISK_PCT,
) -> float:
    """Resolve effective risk% with account-as-CAP precedence.

    Most-specific SET value wins (instance → template → account → platform_default), then
    clamped to the account cap. The account cap is `account_pct` if set, else `platform_default`
    — so absent an explicit account ceiling, risk can never exceed the platform default.
    """
    cap = account_pct if account_pct is not None else platform_default
    for candidate in (instance_pct, template_pct, account_pct, platform_default):
        if candidate is not None:
            chosen = candidate
            break
    return min(chosen, cap)


@dataclass(frozen=True)
class SizingResult:
    """Outcome of a sizing request. `ok` False → fail closed, `lots` is 0, see `reason`."""

    ok: bool
    lots: float
    reason: str | None  # None when ok; else: unknown_instrument | invalid_inputs | below_min_lots
    detail: str
    # Diagnostics (populated best-effort even on some rejects):
    risk_usd: float = 0.0  # intended USD at risk (balance × risk_pct/100)
    sl_pips: float = 0.0  # entry↔stop distance in tick units
    risk_implied_lots: float = 0.0  # raw lots before step/min/max handling
    risk_usd_at_lots: float = 0.0  # actual USD at risk at the returned lots

    @classmethod
    def reject(cls, reason: str, detail: str, **diag: float) -> SizingResult:
        return cls(ok=False, lots=0.0, reason=reason, detail=detail, **diag)


class RiskGovernor:
    """Authoritative sizer. Holds the spec provider; pure given its inputs (no I/O)."""

    def __init__(self, specs: InstrumentSpecProvider) -> None:
        self._specs = specs

    def risk_usd_for(
        self, *, broker: str, instrument: str, lots: float, entry: float, stop: float
    ) -> float | None:
        """USD risk of an already-sized order (lots over entry→stop), or None if the
        instrument has no spec. Used by the portfolio open-risk gate (#12)."""
        spec = self._specs.get(broker, instrument)
        if spec is None:
            return None
        return spec.loss_usd(price_move=abs(entry - stop), lots=lots)

    def size_order(
        self,
        *,
        broker: str,
        instrument: str,
        risk_base: float,
        risk_pct: float,
        entry: float,
        stop: float,
    ) -> SizingResult:
        """Lots for `risk_pct` of a FIXED `risk_base` over the entry→stop distance, or
        fail closed.

        `risk_base` is a fixed notional (the account's nominal size, e.g. 100k), NOT the
        live equity — so risk per trade stays constant regardless of profit/loss drift
        (prop convention; Stijn 2026-06-04). risk_usd = risk_base × risk_pct / 100.
        """
        try:
            spec = self._specs.require(broker, instrument)
        except UnknownInstrumentError as e:
            return SizingResult.reject("unknown_instrument", str(e))

        if risk_base <= 0 or risk_pct <= 0:
            return SizingResult.reject(
                "invalid_inputs", f"risk_base={risk_base} risk_pct={risk_pct} must be > 0"
            )
        distance = abs(entry - stop)
        if distance <= 0:
            return SizingResult.reject(
                "invalid_inputs", f"entry ({entry}) and stop ({stop}) must differ"
            )

        risk_usd = risk_base * risk_pct / 100.0
        sl_pips = distance / spec.tick_size
        # Raw, un-clamped size — the truth we measure the broker minimum against.
        risk_implied_lots = risk_usd / (sl_pips * spec.tick_value)
        diag = {
            "risk_usd": risk_usd,
            "sl_pips": sl_pips,
            "risk_implied_lots": risk_implied_lots,
        }

        # Fail closed: clamping UP to volume_min would over-risk the account.
        if risk_implied_lots < spec.volume_min:
            return SizingResult.reject(
                "below_min_lots",
                f"risk-implied {risk_implied_lots:.4f} lots < volume_min {spec.volume_min} "
                f"for {instrument} — would over-risk; reject",
                **diag,
            )

        lots = compute_lots_for_risk(
            risk_usd=risk_usd,
            sl_pips=sl_pips,
            instrument=instrument,
            broker=broker,
            pip_value_fn=self._specs.pip_value_fn(),
            min_lots=spec.volume_min,
            max_lots=spec.volume_max,
            lot_step=spec.volume_step,
        )
        if lots > risk_implied_lots:  # safety belt — should never happen (we round DOWN)
            _log.error(
                "sizing rounded UP (%.4f > %.4f) for %s — rejecting",
                lots,
                risk_implied_lots,
                instrument,
            )
            return SizingResult.reject("below_min_lots", "rounding would over-risk", **diag)

        risk_usd_at_lots = spec.loss_usd(price_move=distance, lots=lots)
        return SizingResult(
            ok=True,
            lots=lots,
            reason=None,
            detail=f"{lots} lots @ {risk_pct}% of {risk_base:.0f} base = ${risk_usd_at_lots:.2f} risk",
            risk_usd_at_lots=risk_usd_at_lots,
            **diag,
        )
