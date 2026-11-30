# V2 BTC Simpel — Skill / Claude context

This is the Claude-readable summary of the strategy: thesis, mechanics, variants and where
to be suspicious. The template is mechanical (`claude_consults` disabled) — nothing here
authorises a runtime override.

- **Strategy logic**: `../strategy.py` (inline `IncrementalSwingBos`, day classifier,
  Order Block detection)
- **Mechanism + variants**: `README.md`
- **Reconciliation + numbers**: `BACKTEST_RESULTS.md`
- **Deploy**: `DEPLOYMENT_NOTES.md`

## Thesis

A break of structure on BTC 15M marks a directional impulse; the retracement of that impulse
into a Fibonacci zone that also contains an Order Block is where the move resumes with a
tight, structurally anchored stop.

## Mechanics

Per detected BOS:

1. Compute the fib levels (impulse start + impulse extreme after the BOS).
2. Wait `fib0_confirm_candles` for the fib-0 confirmation.
3. Find the best 15M Order Block inside the fib entry zone around `entry_fib`.
4. Arm; on OB touch → MARKET entry. Stop is OB-anchored (structural); target is
   fill-anchored at 2R.
5. The day classifier (intraday bull / bear / chop) gates direction; a chop day skips
   everything.
6. Exit: target, stop, or a 96-bar time stop. V10 takes no partial and does not move to
   break-even.

## Decision authority

**None — mechanical.** The entry pipeline is deterministic. Changing a structural constant
means a new template version with re-validation, not an override.

## Variants

Seven configurations ship as `instance_overrides` of this one template (see `README.md`).
They differ only in `entry_fib`, `ob_mode`, `atr_pct_min`, `fib0_confirm_candles` and
whether H1 confluence is required. V10 is the default anchor.

Two cautions that are easy to get wrong:

- **V10 / V10c5 / VHTF are ~0.9 correlated.** Running all three is not diversification, it
  is the same trade three times.
- **V15's headline depends on a risk-shrink assumption.** Read the caveat before using it.

## Conservative bias

The day classifier refuses chop days outright, the stop is structural rather than a fixed
distance, and the platform's compliance gate (news window, weekend, drawdown) sits in front
of every entry. When a setup is ambiguous, the intended behaviour is to skip it.
