# V2 BTC Simpel — Deployment Notes

For the platform side (terminals, accounts, boot, backups) see
[docs/infra.md](../../../../docs/infra.md) and
[docs/operations.md](../../../../docs/operations.md).

## Target deployment

- **Instrument**: BTCUSD (canonical; `symbol_catalog` maps it to the broker — never
  hardcode the broker's spelling).
- **Account**: a demo account slot of your own.
- **Timeframes needed from the candle importer**: M15 (primary), D1 (day classifier),
  H1 (VHTF instances only).
- **Risk**: 1% per trade (`bucket_b.risk_per_trade_pct`), platform-level sizing.
- **Single position** per instance (`max_concurrent_positions: 1`).

## Multi-instance (Model B)

One template, many instances. Each variant is an `instance_overrides` row:
`instance_id = v2-btc-simpel.<magic>.<account_id>.<run_tag>`, with a distinct magic and
run_tag. **Don't deploy all 7** — V10/V10c5/VHTF are ~0.9 correlated, so that is one edge
wearing three hats. A diverse slate is V10 (or V10c5) + V11 + V13. V15 carries a
risk-shrink caveat; deploy it only with your eyes open.

## Pre-deployment checklist

1. `register_template` → `status="ready"`.
2. `discover_symbols.py --account <account_id>` registers the BTCUSD broker mapping.
3. The account row exists in `platform.db.accounts` and credentials are registered.
4. The terminal is logged in and AutoTrading is on.
5. Per-instance `instance_overrides` rows exist for the variants you picked.

## Exit-model note (important for live calibration)

Reconciliation showed that the platform does not apply the research's `loss_cap_r=-3.0` gap
clamp. Live gap losses can therefore exceed -3.0R. That is correct — the clamp was a
backtest artifact — but it means realised R on the right-tail variants (V11/V13) may run
below the research baseline. Calibrate over the first 30 trades.

## Account types

- Supported: `demo`, `paper`. **Not** `live` — bump the template version and add `"live"`
  only after 6+ months of stable unattended demo running.

## Kill switches / news / state recovery

The same platform primitives as every template: crisis `kill()` closes the open position and
resets to idle; the FTMO-strict compliance gate (news window, weekend, drawdown) blocks new
entries; `state.json` is written atomically and recovery preserves `ticket_id`, so an open
position comes back correctly.

The day classifier needs ≥14 prior D1 bars plus today's M15 bars in the buffer
(automatic during warmup).
