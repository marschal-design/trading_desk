# V17 SOL Liquidity Sweep Reversion

Mechanical multi-TF reversal strategy. M5 primary execution, 1H for sweep + FVG detection, 4H for HTF bias. SOL/USD only — generalization to BTC/ETH fails per research.

**Template version**: 1.1.0 (literal port of the research implementation, 2026-05-28).
v1.0.0 used platform helpers but failed reconciliation; v1.1.0 ports the research code
directly (inline LiquiditySweepDetector / HtfBiasFilter / BalanceShiftDetector5M classes).
See BACKTEST_RESULTS.md for reconciliation findings.

**Ship status**: V17 config locked. Research baseline +39.7R / 5y but contains lookahead bias (research's `detect_fvg_in_window` reads next H1 bar before it closes). Reconciliation against our port shows ~18% trade frequency (~10 trades / 5y) with +1.39R / 5y at 60% WR — **realistic live expectations significantly lower than research baseline**. See BACKTEST_RESULTS.md §"Reconciliation findings" for details.

**Pilot target**: IC Markets demo, ~2 trades/year, positive R. Minimum 6 months of demo data before meaningful evaluation due to low frequency.

## Thesis

V17 trades a **local sweep reversal** when the higher-timeframe trend supports the reversal direction (or is flat). The setup chain:

1. Price wicks beyond a 1H swing extreme (liquidity grab), then closes back inside within 2 bars — a *sweep*
2. A 1H Fair Value Gap forms aligned with the sweep direction, overlapping the sweep zone ≥50% — confirms institutional displacement
3. M5 Break of Structure (BOS) confirms the local reversal with anti-pattern filters (displacement ≥1.0×ATR, range ≤2.0×ATR, body ≥0.5 beyond)
4. HTF bias filter (4H EMA(50) slope) blocks if strongly opposing
5. Entry MARKET, SL at BOS displacement extreme ± 0.2×ATR(5M), partial 50% at TP1 (nearest 1H liquidity) + BE move, TP2 at nearest 4H liquidity

The edge: liquidity sweeps that fail to follow through ARE institutional reversal patterns, and stacking 3 ATR-aware filters (allow_flat HTF bias + -1.5R loss cap + skip_hours_utc) cleans noise without filtering signal.

## Validation

| Metric | V17 baseline (5y SOL) |
| --- | --- |
| Total R | +39.7 |
| Trade count | 55 |
| Win rate | 74.5% |
| Avg R / trade | +0.723 |
| OOS avg R | +0.883 |
| Max DD | 3.7R |
| Sharpe | 9.22 |
| Rolling 6mo positive | 87% |
| Per-year R | +7.9 |

Methodology: walk-forward with 80/20 in-sample / out-of-sample splits and 12 folds on a
locked configuration. Data: 5y Binance M1, 2021-02 → 2026-03. Generalization to BTC/ETH
**failed out-of-sample**, V17 is SOL-only.

See `docs/BACKTEST_RESULTS.md` for the full method, metrics and — importantly — the
reconciliation findings that supersede the baseline below.

## Links

- **Deployment**: `docs/DEPLOYMENT_NOTES.md` (this template)
- **Skill / Claude context**: `docs/SKILL.md` (V17 is mechanical, `claude_consults` disabled)
- **Config**: `module.json` + `default_config.json` (template root)
- **Writing your own**: [docs/strategies.md](../../../../docs/strategies.md) and
  [STRATEGY_TEMPLATE_GUIDE.md](../../../code/docs/STRATEGY_TEMPLATE_GUIDE.md)

## Quick reference

- **Magic**: 17001
- **Template version**: 1.1.0 (literal port)
- **Instruments**: SOLUSD (canonical; broker symbol resolved via `symbol_catalog`)
- **Timeframes**: M5 (primary), H1 (sweep+FVG), H4 (HTF bias)
- **Order types**: MARKET only
- **Risk per trade**: 1% (platform-level, overrideable per instance)
- **Claude consults**: explicit disabled — future `v17-sol-claude/` = new sibling template
- **Helpers used**: 3 (atr_helper 1.0.0, partial_exit_helper 1.0.0, risk_calculator 1.0.0). The 5 detection helpers (swing_tracker, bos_detector, fvg_detector, liquidity_sweep_detector, htf_bias_calculator) intentionally NOT used — replaced with inline classes literal-ported from research for exact semantic match.
- **Compliance**: FTMO-strict default (weekend close, news 70/30 min, DD safety 4.5%/9.5%) — discipline-trained on demo, broker-irrelevant on IC Markets but kept on for future live consistency
