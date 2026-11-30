# V2 BTC Simpel

BOS + Fib retrace + Order Block **mother strategy** on BTC 15M. A literal port of the
research implementation that produced it — the entries were reconciled bar-for-bar against
the research ground truth, and the divergences that remain are exit-model differences, not
logic differences (see `BACKTEST_RESULTS.md`).

## One template, N instances (Model B)

This template is the V2 mother codebase. The 7 research variants are **config
overrides** (`bucket_b_overrideable`), NOT separate templates:

| Instance | entry_fib | ob_mode | atr_pct_min | fib0_conf | htf | Backtest %/mo |
|---|---|---|---|---|---|---|
| **V10** (default) | 0.71 | with_ob | — | 4 | no | +0.96% |
| V10c5 | 0.71 | with_ob | — | 5 | no | +1.14% |
| V11 | 0.60 | with_ob | — | 4 | no | +0.92% |
| V12 | 0.71 | with_ob | 0.005 | 4 | no | +0.92% |
| V13 | 0.85 | with_ob | — | 4 | no | +0.84% |
| V15 | 0.71 | bos_only_wider_sl | 0.005 | 4 | no | +2.46% ⚠ risk-shrink |
| VHTF | 0.71 | with_ob | — | 4 | **yes** | +0.88% (lookahead-fixed) |

Spawn each as an instance with `instance_overrides` for its row above. `default_config.json`
ships V10. Correlation note: V10/V10c5/VHTF are ~0.9 correlated (the same edge stacked);
real diversification comes from V11/V13, or from a different instrument entirely.

## Mechanism (per detected BOS)

1. Compute fib levels (impulse_start + impulse_extreme after BOS).
2. Wait `fib0_confirm_candles` for fib_0 confirmation.
3. Find best 15M Order Block in the fib entry zone (around `entry_fib`).
4. Arm; on OB touch → MARKET entry. SL = OB-anchored (strategic); TP = fill-anchored 2R.
5. Day classifier (intraday bull/bear/chop) gates direction; chop-day skips all.
6. Exit: TP / SL / time-stop (96 bars). V10 = no partial/BE.

## TF usage

- **M15** primary (signal pipeline + fills)
- **D1** day classifier ATR reference (causally clean — strictly prior days)
- **H1** only for VHTF (1H BOS confluence; consumes last CLOSED 1H bar)

## Port notes (vs the research code)

- **IncrementalSwingBos**: a bar-at-a-time port of the research's batch swing/BOS
  precompute, verified bit-exact over 70k bars — the single biggest port risk.
- **Follow-through window clamped** to closed bars (the research version could read the
  forming bar; benign for the confirmation counts this template uses).
- **Closed-1H fix**: the research `floor("1h")` read the forming 1H bar (lookahead); this
  template consumes only closed 1H bars.
- **gap_past_sl**: when the fill gaps past the OB-anchored stop, the position is closed
  immediately (research rejected these at fill time; we are live-correct instead).
- **long_only** is baked into the strategy, where the research applied it post-hoc.

## Reconciliation

Entry-exact against the research ground truth across V10/V11/V12/V13: zero divergence, zero
direction mismatches. See `BACKTEST_RESULTS.md` for the R-delta analysis.

Status: `register_template` → **ready**. Template tests pass.
