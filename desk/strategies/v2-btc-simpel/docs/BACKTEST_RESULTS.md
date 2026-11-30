# V2 BTC Simpel — Backtest + Reconciliation Results

## Backtest baseline

24.3 months of BTC, 2024-04 → 2026-04 (Binance M1 → M15/D1). Engine cost 0 + a fixed
-0.10R per trade. All 7 variants reproduced bit-exact on that data.

| Variant | n | WR | total R | per-mo | skew |
|---|---|---|---|---|---|
| V10 | 47 | 48.9% | +23.27 | +0.96% | -0.04 |
| V10c5 | 46 | 52.2% | +27.81 | +1.14% | -0.17 |
| V11 | 54 | 42.6% | +22.32 | +0.92% | +1.64 |
| V12 | 23 | 65.2% | +22.45 | +0.92% | -0.85 |
| V13 | 36 | 47.2% | +20.42 | +0.84% | +1.68 |
| V15 | 33 | 63.6% | +59.77 | +2.46% ⚠ | +2.61 |
| VHTF | 39 | 51.3% | +24.02 | +0.99% → +0.88% lookahead-fixed | -0.07 |

V15's headline depends on a risk-shrink assumption; treat it as a caveat, not a target.

## Platform reconciliation (2026-05-29)

The platform port (`V2BtcSimpel` via `scripts/replay_strategy.py`, multi-timeframe) against
the research ground truth on the same data, comparison window `entry_bar_idx ≥ 100`.

| Variant | research n | platform n | entry matches | dir mismatch | research R | platform R |
|---|---|---|---|---|---|---|
| **V10** | 47 | 47 | **47/47** | 0 | +23.27 | +24.77 |
| V11 | 54 | 54 | **54/54** | 0 | +22.32 | +18.85 |
| V12 | 23 | 23 | **23/23** | 0 | +22.45 | +23.95 |
| V13 | 36 | 36 | **36/36** | 0 | +20.42 | +17.25 |

**Entry-exact across all variants: 0 research-only, 0 platform-only, 0 direction
mismatches, identical win rates.** Logic identity proven.

### R-delta interpretation

Entries + directions are identical; the R-delta is **exit-model calibration**, NOT logic
divergence. Two drivers:

1. **`loss_cap_r = -3.0`** — research clamps any trade's loss to -3.0R (a backtest gap
   accounting cap). The platform replay/PaperTrader does NOT clamp → shows true gap losses.
   This makes the platform R *lower* on variants with big losers (V11 -3.5R, V13 -3.2R,
   both right-tail skew). **The platform is more conservative/realistic here.**
2. **Intrabar SL/TP tie-break** — on a bar where both SL and TP are touched, research and
   the replay engine resolve it differently (no tick data resolves this). V10's entire
   +1.50R delta is ONE such trade in 2 years (46/47 trades match R within 0.05R).

Per the reconciliation methodology: trade count + direction strict (✅ exact); R-delta =
cost/exit-model drift → log + accept + tune post-pilot.

### gap_past_sl (structural place-at-signal vs decide-at-fill)

2 V10 cases (2024-08-12, 2025-03-10): price gapped between signal and fill past the OB-SL.
Research's `setup_trade` rejects at fill time (returns None). The platform places MARKET at
signal time, so the order fills — `_on_fill` then closes immediately (live-correct: already
past stop). Excluded from the reconciliation count (= research's rejection).

## Realistic expectations

Use the platform-reconciled numbers, not the research headlines. A portfolio of all
variants is correlation-inflated (V10/V10c5/VHTF ~0.9 correlated) and V15 carries a
risk-shrink caveat. An honest single-instance figure is V10 at ~+0.96%/month, and with the
platform's exit model the realised R may run slightly below research on right-tail variants
(there is no -3.0R clamp). Pilot on demo to calibrate.

## Reproduce

The reconciliation script that produced this table is not part of the published template:
it runs the private research implementation side by side, which does not ship here. The table
above is the evidence — entry-exact on every variant is what logic identity looks like.
