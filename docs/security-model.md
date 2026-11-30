# Security model

Desk places real orders on a real account, so the interesting question is not "is it
secure" but **which failures are contained, and which are not**. This page answers that
for the current release, and states the limits instead of implying there are none.

A note on scope: Desk is a **single-user, local-first, Windows** application. It is not a
server. If someone can run code as your Windows user, they are inside every boundary
described here by definition.

## Threat model

- One trusted user on one machine.
- The bus listens on `127.0.0.1` only and has **no authentication**. That is a design
  choice, not an oversight: a local-only bus that anything on the machine can talk to is
  not a trust boundary, so the executors must be suspicious of what arrives on it.
- Broker credentials are encrypted with Windows DPAPI (per user) and are not readable from
  the bus by default.
- You (not the platform) decide which accounts are reachable.

## What the platform enforces

Each line is a real code path, not a policy statement.

| Guarantee | Where it is enforced |
|---|---|
| Every entry is sized by the platform, not by the strategy | `RiskGovernor` in the strategy handle; the strategy's `lots` is replaced (operator brain) |
| Every entry passes the compliance gate | `PropDemoManager` decision in the handle, before anything is published |
| An entry that never passed the gate cannot execute | **Gate ticket**: HMAC over the exact order, verified by paper *and* demo/live executors |
| Unknown state denies | missing account snapshot, stale quote, unreadable journal, failed open-risk sum → refuse |
| Crisis is durable | `crisis.lock` is the source of truth, re-read per decision and at boot; clearing needs the `RESUME` token |
| A stale news calendar blocks entries | the news leg fails **closed** with `news_unavailable` after 15 minutes without a feed |
| Impossible orders never reach the broker | executor rejects non-positive/non-finite size, inverted stop/target, unknown direction, unaffordable margin |
| A restart cannot un-close a crisis, or re-close a position twice | lockfile at boot; news dispatch trail persisted before publishing |
| Rebooting is never silent about risk | preflight blocks on open trades, resting orders, an active crisis, or an unreadable journals DB |
| Destructive commands cannot escape the instance root | instance ids are validated; the despawn handler refuses paths outside `<db root>/instances` |
| The audit trail cannot silently drop rows | logging defaults a missing `action_category`; alert delivery reports failure and retries once for critical |
| The renderer cannot reach the network or arbitrary topics | Electron sandbox, `contextIsolation`, navigation/window/permission denial, topic allow-list in the preload bridge |

## What a gate ticket proves — and what it does not

A ticket is an HMAC over `account, instance, strategy, magic, instrument, side, lots, stop,
target, ticket id, issued_at, expires_at`, signed with a secret generated once per brain boot
(shared in-process with the paper engine and through `DESK_GATE_SECRET` with each execution
subprocess). Both executors refuse a signal without a valid, unexpired ticket that matches
the payload field for field — so a process that merely knows the topic name can no longer
order a size the platform never approved, and a valid ticket cannot be replayed with a
different size, side or stop.

It **does not** make the bus a trust boundary. A local process that can read the brain's
environment can mint its own tickets. What the ticket buys is that a strategy — the
component that is supposed to be a guest — cannot skip the gate, even if it publishes on
the bus directly. Process isolation is out of scope for a local single-user tool; the
roadmap lists what closing it would take.

## What is explicitly out of scope

- An attacker with your Windows account or local admin.
- Broker-side or MetaTrader-side compromise, and DPAPI itself.
- Multi-user machines, or any network exposure of the bus.
- Containment of a strategy that blocks the event loop (strategies run in-process; a bug
  there is a platform-wide stall, and recovery is a restart, not a sandbox).
- Pending (limit/stop) entries on demo/live — the executor refuses them rather than
  filling at market; see [roadmap.md](roadmap.md).

## Build provenance

The cockpit ships as an **unsigned** Electron build. Windows SmartScreen warns on first
launch until the binary earns reputation; that is expected. Signing proves who built a
binary — it does not add runtime safety, which is why the renderer is sandboxed either way.
Do not trust a release that claims to be signed unless you can inspect the certificate.

## Network egress

There is **no telemetry**. Outbound connections are only the ones you configure:

- the broker terminal (MT5) for market data and execution;
- optionally, a public economic calendar for news restrictions;
- optionally, a Telegram bot for alerts;
- optionally, the Claude CLI (`include_admin`), which sends the prompt plus the platform
  context the admin winglet composes to Anthropic under your own account. Disable
  `include_admin` if that egress is not acceptable.

## How this was audited

The platform went through a code-level audit before publication: 57 findings across
severity levels (6 critical, 16 high, 22 medium, 13 low), each with the evidence that
showed it, written against the *working tree* rather than `HEAD` because much of the
platform was uncommitted at the time.

Every critical and high finding is fixed, and the fixes are covered by regression tests.
The remaining deferred items are listed in [roadmap.md](roadmap.md) with the reason they
were deferred, so nothing was quietly dropped. Examples of what the audit found and fixed:

- the news gate silently **allowed** everything once a real calendar checker was wired
  (a truthiness bug on a result object);
- the crisis lock was honoured by credential access but **not** by the trading gate;
- the demo/live executor trusted the bus completely (this is what the gate ticket closes);
- a bus topic could delete an arbitrary directory (instance-id validation);
- a restart reset the account's drawdown reference, so a breached account looked healthy;
- the reboot preflight reported "safe" when the journals database was missing.

If you find something, [SECURITY.md](../SECURITY.md) says how to report it privately.
