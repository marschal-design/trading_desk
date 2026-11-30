# Architecture

Desk is one brain process, one execution process per demo/live account, and a cockpit that
is only a client. This page describes what lives where and why the lines are drawn there.
For the "why" behind the design, read [docs/explanation.md](../../../docs/explanation.md).

## Processes

```
cockpit (Electron)                     brain (python)                     execution (python) ×N
──────────────────                     ──────────────                     ────────────────────
renderer (React)                       BusServer :7777                    BrokerBridgeWinglet
  ↕ preload bridge (typed)               ├ logging / audit                  ├ MT5 connection
electron main (topic allow-list)  ────► ├ crisis / credentials             ├ arming gate
                                         ├ news / candles / account state  └ gate-ticket check
                                         ├ gate (PropDemoManager)
                                         ├ orchestrator + strategies
                                         ├ paper trader
                                         └ analytics / admin / telegram
```

- **The brain** owns state and decisions. Strategies run in-process as asyncio tasks, each
  with a `BusAccountHandle` that sizes orders and runs the gate.
- **An execution process** exists per demo/live account because MT5 allows one
  initialisation per process and because a hang must be contained. It is started and
  restarted by `ExecutionSupervisor`.
- **The cockpit** publishes commands and renders events. It has no database access and no
  broker access.

## Modules

Modules are "winglets": a small class with a lifecycle (`on_start`, `on_stop`), a bus
connection, and subscriptions. They are started in a fixed order (logging first, trading-side
last) and stopped in reverse.

| Area | Module | Responsibility |
|---|---|---|
| cross-cutting | `logging-module` | event + audit persistence, hash-chained trail |
| cross-cutting | `notification-module` | fan-out to channels; reports delivery failure |
| cross-cutting | `crisis-module` | one crisis path: lockfile, activation, clear |
| cross-cutting | `analytics-module` | read models for the cockpit (scorecards, equity, correlations) |
| shared | `credential-manager` | DPAPI-backed secrets; refuses access while a crisis lock exists |
| market data | `candle-importer` | MT5 live bridge → `candles.<instrument>.<timeframe>` |
| market data | `quote-importer` | synthetic quotes for paper spread checks |
| market data | `news-importer` | economic calendar, restriction windows, dispatch trail |
| accounts | `paper-trader` → `account.state` | publishes per-bar state for paper instances (statistics only) |
| accounts | `BrokerAccountStateWinglet` (subprocess) | publishes `account.state` for its demo/live account; the brain persists snapshots |
| accounts | `terminal_manager` (library) | launch / attach / log-in / monitor MT5 terminals — used by setup and the launcher, never composed as a winglet |
| trading | `strategy-orchestrator` | hosts strategies, routes events, owns per-instance state |
| trading | `prop-demo-manager` | the compliance gate (DD, news, weekend, crisis, open risk) |
| trading | `paper-trader` | paper fill engine (next bar open + costs) |
| trading | `paper-lifecycle-manager` | auto-spawn approved paper strategies at boot |
| trading | `broker-bridge` | demo/live executor (one process per account) |
| risk | `alert-monitor` | watches `account.state` for drawdown thresholds and raises notifications — it measures and alerts, it never judges or auto-stops |
| operations | `runtime-control` | `system.status` (pid, `boot_complete`), `system.shutdown` |
| optional | `claude-cli-admin`, `admin-watchdog`, `telegram-bot` | opt-in: chat gateway, audit cron, alerts |

The cockpit's status footer shows which of these are actually publishing, so a module that
is grey there is simply not composed in the brain that is running — the optional ones are
skipped when their config is absent.

`modules/account_state` also contains a legacy polling provider (`AccountStateProvider` +
its winglet). It is not composed by any brain: paper publishes its own state and the
execution subprocess publishes the broker's, so `account.state` has a single source per
account type.

## The order path

```
strategy.place_order(OrderRequest)
  └─ BusAccountHandle
       ├─ RiskGovernor: risk% × fixed base ÷ stop distance  (size)
       ├─ PropDemoManager: may I open this, right now?      (gate)
       ├─ spread / quote-staleness checks
       ├─ gate_ticket: HMAC over the exact order
       └─ publish strategy.signal.<strategy>.<instance>
            └─ executor (paper in-process | bridge subprocess)
                 ├─ verify gate_ticket (secret from this boot)
                 ├─ arming gate: is this instance armed for this account?
                 ├─ geometry + direction + margin validation
                 └─ fill (paper) or order_send (broker)
```

Everything that changes state publishes an event (`strategy.trade_opened`,
`strategy.trade_closed`, …) which the orchestrator routes back to the strategy as
`on_position_update`, so a strategy learns about its own fills from the same path in paper
and live.

## Topics and the command contract

`<topic>` request → `<topic>.response` with `{ok, result|error}`, a correlation id and
`applied_at`. Commands fail fast with `no_subscriber` instead of hanging; an
`idempotency_key` makes retries return the cached reply. The complete list, including the
gate-ticket payload, is in [BUS_TOPICS.md](BUS_TOPICS.md).

## Data

Six SQLite files, each versioned and migrated forward-only:

| File | Owns |
|---|---|
| `platform.db` | accounts, strategies, instances, overrides |
| `journals.db` | trades, legs, pending orders, position mirror |
| `analytics.db` | account snapshots, daily summaries, scorecards, dispatch trail |
| `logs.db` | events, hash-chained audit entries, economic events |
| `cache.db` | Claude consult cache |
| `credentials.db` | DPAPI-encrypted secrets (separate root) |

Money columns store integer micro-units (exact sums, float API). Schema details and the
migration policy are in [DATABASE.md](DATABASE.md).

## Extension points

- **A strategy** is a folder with `module.json`, `default_config.json` and a
  `StrategyBase` subclass. It talks to the platform only through its `AccountHandle`. See
  [STRATEGY_TEMPLATE_GUIDE.md](STRATEGY_TEMPLATE_GUIDE.md).
- **A module** is a `BaseWinglet` subclass started by `scripts/brain.py`. Adding one means
  a subscription set, a lifecycle, and audit lines for anything that changes state.
- **A broker** is a `BrokerClient` implementation; the bridge is written against that seam,
  not against MT5 directly.

## What the architecture deliberately does not do

- **No in-process trust between strategies and execution.** The gate lives in the handle,
  and a ticket proves it ran; the executor verifies rather than assumes.
- **No shared memory between processes.** All coordination is bus messages, which is what
  makes the cockpit a pure client and the execution processes replaceable.
- **No sandbox for strategy code.** Strategies are guests by contract, not by isolation.
  A strategy that blocks the event loop is a platform-wide stall — see
  [docs/roadmap.md](../../../docs/roadmap.md).
