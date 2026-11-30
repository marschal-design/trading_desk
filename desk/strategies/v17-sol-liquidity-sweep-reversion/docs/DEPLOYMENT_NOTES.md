# V17 SOL Liquidity Sweep Reversion — Deployment Notes

Operational notes for running V17. For the platform side (terminals, accounts, boot,
backups) see [docs/infra.md](../../../../docs/infra.md) and
[docs/operations.md](../../../../docs/operations.md).

## Target deployment

- **Instrument**: SOLUSD (canonical name; the broker symbol is resolved through
  `symbol_catalog` — never hardcode the broker's spelling)
- **Account**: a demo account slot of your own; one instance per account
- **Timeframes needed from the candle importer**: M5 (primary), H1 (sweep + FVG),
  H4 (HTF bias)
- **Risk per trade**: 1% (`bucket_b.risk_per_trade_pct`, platform-level sizing — not in
  the template's `default_config.json`)
- **Single position** per instance (`max_concurrent_positions: 1`)
- **Template version**: 1.1.0. v1.0.0 used platform helpers but failed reconciliation due
  to subtle helper-API semantic divergence; v1.1.0 keeps the research code verbatim in
  inline classes.

## Realistic pilot expectations

Reconciliation against the research baseline surfaced lookahead bias in the research's FVG
detection (see `BACKTEST_RESULTS.md` § "Reconciliation findings"). The port correctly
excludes lookahead, so the realistic expectations are much lower than the headline:

| Metric | Research baseline | Realistic (v1.1.0 reconciliation) |
| --- | --- | --- |
| Trades / 5y | 55 | ~10 |
| Trades / year | ~11 | **~2** |
| Win rate | 74.5% | ~60% |
| Total R / 5y | +39.7 | +1.39 |
| Per-year R at 1% risk | +7.9 (~0.66%/month) | +0.28 (~0.02%/month) |

**Pilot evaluation window**: at ~2 trades/year, plan on **6 months minimum** for a first
data point and **24+ months** for statistical reliability. Calibrate success criteria
against the realistic column, never the headline.

## Pre-deployment checklist

1. `register_template` returns `status="ready"`.
2. `scripts/discover_symbols.py --account <account_id>` ran; the SOL mapping exists in
   `analytics.db.tradable_symbols.broker_names_json`.
3. The account row exists in `platform.db.accounts` and credentials are registered.
4. The terminal is logged in, connected, and AutoTrading is on.
5. Replay reconciliation passed: trade count match, R-delta within tolerance.
6. You signed off on the go decision yourself.

## Account types

- **Supported**: `demo`, `paper`.
- **Not supported in this template version**: `live`. Add `"live"` to
  `supported_account_types` only after the pilot has run unattended and stable for 6+
  months, and bump the template version when you do.
- **Multi-account roll-out**: if the pilot holds up, replicate with different settings
  (risk %, `skip_hours_utc`) per account. Each instance gets its own `instance_id` via the
  Model B naming (`<strategy_id>.<magic>.<account_id>.<run_tag>`).

## Kill switches

- **Crisis kill** (`crisis.trigger` → `crisis.kill_all`): V17's `kill()` closes the open
  position via `account.close_position(ticket, reason="crisis_kill")`, clears pending
  state and returns to `idle`. Covered by
  `tests/test_signals.py::TestStateMachineResets::test_kill_clears_position`.
- **Per-instance stop** (`strategy.despawn_request.<instance_id>` / the cockpit's Stop):
  the orchestrator stops dispatching candles; strategy state is preserved.
- **Compliance gate block** (`prop_demo_manager`): FTMO-strict rules apply by default. If
  daily drawdown, the weekend window or a news window blocks, `place_order` returns a
  `RejectedSignal` and the strategy clears its pending state.
- **Hard stop**: stop the platform processes and close the terminal. The position survives
  at the broker with its server-side SL/TP and needs a manual close.

Pilot stop conditions worth agreeing with yourself up front:

- account drawdown approaching the safety line (the compliance gate blocks new entries
  before that happens)
- three consecutive losses → review before continuing, not "one more trade"
- a state-machine phase that never advances → the watchdog should alert; treat it as a
  stop, not a wait

## News handling

- **Restriction window**: 70 min before and 30 min after restricted events (FTMO-strict
  defaults). New entries are blocked during the window; existing positions close 70 min
  before the event via the news dispatcher.
- **Event source**: the news importer polls the economic calendar and publishes
  `news.event_imminent`.
- **What counts as restricted**: SOL-specific crypto regulation news is rare, but
  USD-impact events (CPI, FOMC, NFP) move SOLUSD spreads. The restriction strings in the
  compliance profile are matched through `symbol_catalog.match_restriction_string()`.
- **Reconciliation note**: the research baseline has no news filter, so the platform will
  skip trades research would have taken. That is an accepted delta — log it and move on.

## State recovery

- **State file**: `<db root>/instances/<instance_id>/state.json`, written atomically via
  `save_state_atomic`.
- **Recovery on restart**: `_recover_state` loads the file and the strategy resumes
  mid-phase. `ticket_id` is preserved, so an open position is recovered correctly.
- **Buffer cap**: 200 M5 + 100 H1 + 80 H4 bars in state (~50 KB of JSON per instance).
- **Fallback**: if `state.json` is corrupt, the previous atomic snapshot is used and a
  warning is logged.

## Resource estimates

- **RAM**: ~50 MB per strategy instance (bar buffers + Python overhead)
- **CPU**: <1% baseline (event-driven); a ~50 ms spike on H1 bar close (sweep + FVG search)
- **Disk**: ~50 KB state per instance; journal rows grow negligibly at ~2 trades/year
- **Bus traffic**: well under 1 message/min average for a single instance

## Known failure modes

- **MT5 disconnect mid-session**: the terminal manager reconnects and missed candles are
  backfilled; a sweep that fired inside the gap may not get its FVG check.
- **AutoTrading off after a restart**: the order goes through and MT5 rejects it silently
  — nothing lands in the journal. Enable AutoTrading before expecting fills.
- **Stale symbol catalog**: if the broker symbol mapping is old, the strategy may look up
  the wrong symbol. Re-run `scripts/discover_symbols.py`.
- **Stale account snapshot**: account state older than 30 s blocks new entries. On a demo
  account with a 10 s poll this is low risk, but it does mean a missed trade.

## Post-pilot evaluation

After 30+ trades (~6 months at the expected frequency):

1. Net R against the realistic baseline, not the research headline
2. Win rate against ~60% (within ±10 pp)
3. Realised cost in bps against the 12 bps assumption — the most likely source of drift
4. How many restarts happened, and how many recovered cleanly
5. Compliance-gate trigger counts: did news/weekend/drawdown blocks fire as expected
6. Then, and only then, a decision about `"live"` and a template version bump
