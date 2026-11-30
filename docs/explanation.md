# How Desk works

Desk runs trading strategies against MetaTrader 5 accounts on a single machine. The
interesting part is not that it places orders — it is *where the decision to refuse one
lives*, and what happens when a component is wrong, restarted or compromised.

## The one idea

> A strategy is a guest. It can propose an order; it cannot make one happen.

Everything below follows from that sentence. The strategy computes signals — that is the
part where your edge lives and where the platform should stay out of the way. Sizing,
compliance and execution are the platform's job, and they are placed *between* the
strategy and the broker.

This is a deliberate inversion of how most retail trading bots work, where the bot holds
the API keys and sends orders itself. That design is simple until the bot has a bug, a
stale config, or a bad day — and then nothing stands between it and the account.

## The path of one order

```
 strategy code            handle                   executor                 broker
 ─────────────            ──────                   ────────                 ──────
 place_order(...)   →   size from risk %     →   verify the ticket    →   order_send
                        run the gate             re-check geometry
                        sign the order           margin check
                        publish on the bus
```

1. **The strategy calls `place_order`** with an instrument, a direction, a stop and a
   target. It may pass `lots`, but in the operator brain the platform replaces that with
   its own risk-based size.
2. **The handle sizes and gates.** Sizing is `risk% × a fixed notional base ÷ stop
   distance`, so per-trade risk does not drift as the account moves. The gate then answers
   one question: may this order be opened *right now*, for this account? Its reasons are
   boring and specific — drawdown budget, news window, weekend close, crisis lock, open
   risk budget, spread, stale quote.
3. **The handle signs the order.** It publishes a bus signal carrying a *gate ticket*: an
   HMAC over the exact order (account, instance, strategy, magic, instrument, side, lots,
   stop, target, ticket id, expiry), keyed with a secret generated once per brain boot.
4. **The executor is the last gate, not a router.** Paper fills are simulated in-process;
   real orders go out from one subprocess per demo/live account. Both verify the ticket
   before doing anything, and the real executor additionally rejects impossible geometry
   (zero/inverted stops, unknown direction, unaffordable size) and refuses an order whose
   ticket does not match the payload it is about to send.

The ticket is why "a strategy cannot bypass the gate" is a property rather than a hope.
Without it, anything on the local bus could publish an order and the executor would have
no way to tell whether a gate ever ran. See
[security-model.md](security-model.md#what-a-gate-ticket-proves-and-what-it-does-not) for
the limits of that guarantee.

## Where things run

| Process | Contains | Why separate |
|---|---|---|
| **brain** | bus, gate, orchestrator, every strategy, paper trader, analytics, news, logging | one place that owns the state and the decisions |
| **execution subprocess** (one per demo/live account) | MT5 connection + broker bridge | MT5 allows one initialisation per process; a hang here cannot take the brain down |
| **cockpit** | Electron window, React UI | purely a display and command surface — closing it must not stop trading |

Strategies run *inside* the brain, one asyncio task each. That is a deliberate trade: it
makes state recovery and the gate direct function calls instead of network round-trips, and
it keeps the gate on the path a strategy cannot route around. It is **not** a sandbox: a
strategy is a guest by contract, not by isolation, so one that blocks the event loop is a
bug the platform cannot contain — documented, not hidden.

## The bus

Everything that moves between those processes goes over a WebSocket on `127.0.0.1:7777`.
It is a topic-based pub/sub with three conventions that matter:

- **Commands answer.** `<topic>` request → `<topic>.response` with `{ok, result|error}`,
  a correlation id and an `applied_at` timestamp. A caller never has to guess whether
  something happened.
- **No subscriber is an answer.** A command with nobody listening fails fast with
  `no_subscriber` instead of hanging until a timeout.
- **Retries are safe when the caller says so.** An `idempotency_key` makes a retry return
  the cached reply instead of executing twice, with a deadline so a handler that never
  answers cannot block the key forever.

The full topic list is [BUS_TOPICS.md](../desk/code/docs/BUS_TOPICS.md).

## Paper, demo, live — and why paper is honest

The same order path is used three ways:

- **Paper** simulates fills inside the brain, at the next bar's open plus configured
  slippage and commission. There is no broker, so you can evaluate a strategy's *edge*
  before spending weeks on a demo account.
- **Demo** sends real orders to a broker's demo server. Slippage, spread and rejections are
  the broker's, not a model's.
- **Live** is the same path as demo, on a funded account.

The UI keeps them apart on purpose: paper rows are labelled "statistics only", because a
promising paper curve is a statement about the strategy, not about money. Analytics only
describes instances that actually traded; it never declares a strategy good or bad — that
judgement stays with you.

## Crisis handling

There is exactly one crisis path. `crisis.trigger` writes a lockfile, emits the activation
event, flattens positions and disarms the executors. `crisis.clear` (token `RESUME`) is the
only way back. The lockfile is the source of truth, so a restart during a crisis comes up
locked instead of forgetting; clearing requires typing a token in the cockpit, not clicking
OK on a dialog.

The point is not drama, it is that the "stop everything" button and the "start everything"
button must not be equally easy to hit by accident.

## Data

Six SQLite files, each with its own schema version and forward-only migration steps: platform
(accounts, strategies, instances), journals (trades, legs, positions), analytics (snapshots,
daily summaries, scorecards), logs (events, the hash-chained audit trail), cache (Claude
consult cache), credentials (DPAPI-encrypted secrets).

Money is stored as integer micro-units rather than floats, so `SUM(pnl)` is exact instead of
drifting; ratios, prices and lots stay floats because they are not sums of money. The
migration that introduced this rebuilds the affected tables with foreign keys off, checks
integrity before committing, and is a no-op the second time.

## Readiness, in one sentence

A process that answers on the bus is not a process that is ready: `system.status` carries
`boot_complete`, which the entry point sets only after its whole composition has
subscribed — so `desk start` hands over to a working platform instead of a half-subscribed
one.

## What this design costs

Being honest about the trade-offs:

- **One machine, one user.** No remote access, no multi-user, no bus authentication. If
  someone can run code as your Windows user, they are inside the trust boundary by
  definition.
- **Latency over throughput.** Signals hop through a local bus and a ticket check before
  an order leaves. That is microseconds-to-milliseconds, irrelevant for the timeframes
  Desk targets (M15 and up) and worth the auditability.
- **Windows.** MT5, DPAPI and the packaged cockpit are Windows-first. The Python side is
  portable; the execution path is not.
- **Explicitly unfinished:** limit/stop entries work on paper only, the build is unsigned,
  and the bus has no process identity. [roadmap.md](roadmap.md) lists these as gaps rather
  than painting over them.
