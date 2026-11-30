# V17 SOL Liquidity Sweep Reversion — Skill / Claude context

V17 is mechanical: `claude_consults` is `enabled=false` in `module.json`. This file is the
Claude-readable summary of the strategy — thesis, mechanics, expected behaviour and where to
be suspicious. Nothing here authorises a runtime override.

## Thesis

*Liquidity sweep + close back inside + FVG confirmation + BOS = institutional reversal
pattern.* V17 trades that reversal when the higher timeframe does not strongly oppose it.

## Mechanics

Pipeline state machine: `idle → sweep_seen → fvg_pending → bs_pending → in_position`.

1. **1H sweep detection** — wick beyond a swing ≥0.3×ATR(1H), close back inside within a
   2-bar window
2. **HTF bias filter** — 4H EMA(50), 4-bar slope, `allow_flat` mode (blocks only when
   |slope| > 1.5% *and* opposing)
3. **1H FVG** — 3-bar pattern, ≥0.5×ATR(1H) height, ≥50% overlap with the sweep zone,
   aligned direction
4. **5M BOS** — close beyond the local swing plus anti-pattern filters (displacement
   ≥1.0×ATR(5M), range ≤2.0×ATR(5M), body ≥0.5 beyond)
5. **Entry gates** — `skip_hours_utc`, cooldown, lots from risk%
6. **Order** — MARKET; SL at the BOS displacement ± 0.2×ATR(5M); TP1 = nearest H1
   liquidity (≥1.0R); TP2 = nearest H4 liquidity (fallback 2.5R)
7. **Manage** — partial 50% at TP1 + move to break-even; time stop at 24 M5 bars;
   24-bar cooldown after a loss

## Expected behavior in regimes

- **Strong trend (one-direction)**: the HTF filter blocks counter-trend sweeps;
  trend-aligned sweeps still trade. Lower frequency.
- **Range / chop**: the most active regime — sweeps and reversals are frequent.
- **High volatility (gap risk)**: the stop is more likely to be exceeded on a gap-through.
  `loss_cap_r=-1.5` is a research accounting cap and is **not** enforced live.

## Red flags

Anti-patterns that the research surfaced — do not "fix" the strategy by adding them back:

- An `MIN_RR ≥ 1.5` filter: counterintuitive, but it kills the out-of-sample result
  (three earlier variants failed that way)
- Day-of-week filters: overfit and never persistent (one variant collapsed out-of-sample)
- Generalizing the config to BTC/ETH: fails out-of-sample; V17 is SOL-only

In a live or demo run, be suspicious if:

- trade count diverges >10% from expectation (roughly two trades per year — see
  `BACKTEST_RESULTS.md` for why this is far below the headline)
- win rate drops below 60% over a 20+ trade window
- cost exceeds 0.3R per trade (suggests the broker spread does not match the 12 bps
  baseline)

## Decision authority

**None — V17 is mechanical.** The entry/exit pipeline is deterministic logic. Configuration
changes require a new template version with re-validation; there is no runtime override.

A Claude-augmented variant would be a *new sibling template* with `claude_consults:
enabled=true`, documenting its own decision authority. This one is mechanical by design.

## Conservative bias

`loss_cap_r=-1.5` (research accounting cap, not live-enforced) plus FTMO-strict compliance
gates (weekend close, news 70/30, drawdown safety) bias the strategy toward caution. If
anything looks ambiguous: skip the trade. The cooldown after every loss prevents tilt-style
re-entries.

## See also

- `docs/BACKTEST_RESULTS.md` — baseline, reconciliation findings and tolerance bands
- `docs/DEPLOYMENT_NOTES.md` — operational specifics
- `docs/README.md` — thesis, validation table and quick reference
