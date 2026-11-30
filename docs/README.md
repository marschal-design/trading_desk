# Desk — documentation

Desk is a local-first platform for running multiple MetaTrader 5 strategies on multiple
accounts, with one process that is allowed to say "no". This folder is the public
documentation: what the platform guarantees, how it is put together, and where you will
get stuck.

If you only read one page, read [explanation.md](explanation.md). Everything else follows
from the idea on that page.

## Start here

| I want to… | Read |
|---|---|
| understand what Desk does and does not do | [explanation.md](explanation.md) |
| install it and see it run | [../README.md](../README.md#quickstart-windows-1011) |
| know what is enforced for real money | [security-model.md](security-model.md) |
| put my own strategy in | [strategies.md](strategies.md), then [STRATEGY_TEMPLATE_GUIDE.md](../desk/code/docs/STRATEGY_TEMPLATE_GUIDE.md) |
| fix something that broke | [troubleshooting.md](troubleshooting.md) |
| run it day to day, back it up, stop it safely | [operations.md](operations.md) |
| know what is still missing | [roadmap.md](roadmap.md) |
| plan machine / terminal layout | [infra.md](infra.md) |
| get a quick answer | [faq.md](faq.md) |

## How the pieces fit

```
   your machine, one user
   ┌──────────────────────────────────────────────────────────────┐
   │  cockpit (Electron)  ── WebSocket ──┐                        │
   │                                     │                        │
   │                        ┌────────────▼─────────────┐          │
   │                        │ bus  127.0.0.1:7777      │          │
   │                        └────────────┬─────────────┘          │
   │                                     │                        │
   │   ┌─────────────────────────────────▼──────────────────────┐ │
   │   │ brain (one process)                                    │ │
   │   │  orchestrator ── strategies (in-process) ── handles    │ │
   │   │  gate + sizing live in the handle, not in the strategy │ │
   │   │  paper trader (in-process)                             │ │
   │   └─────────────────────────────────┬──────────────────────┘ │
   │                                     │ one subprocess per     │
   │                        ┌────────────▼─────────────┐  demo/live│
   │                        │ broker bridge (MT5) ×N   │  account  │
   │                        └──────────────────────────┘           │
   └──────────────────────────────────────────────────────────────┘
```

## Reference (technical)

These are kept current because the code is the contract:

| Doc | Contents |
|---|---|
| [ARCHITECTURE.md](../desk/code/docs/ARCHITECTURE.md) | processes, modules, and the responsibilities between them |
| [BUS_TOPICS.md](../desk/code/docs/BUS_TOPICS.md) | every topic, payload, and the command/reply contract |
| [PLATFORM_PRIMITIVES.md](../desk/code/docs/PLATFORM_PRIMITIVES.md) | what a strategy may call: orders, events, news, spread, margin, consults |
| [STRATEGY_TEMPLATE_GUIDE.md](../desk/code/docs/STRATEGY_TEMPLATE_GUIDE.md) | the full contract for writing a strategy |
| [SHARED_LIBRARY_GUIDE.md](../desk/code/docs/SHARED_LIBRARY_GUIDE.md) | the helper library strategies import, and how it is versioned |
| [DATABASE.md](../desk/code/docs/DATABASE.md) | the six SQLite files, their tables, and the migration policy |

## Conventions used here

- **Paper** = simulated fills inside the brain. **Demo/live** = real orders at a broker,
  placed by a separate execution process.
- "The gate" is the compliance + risk layer that can refuse an order. It is always
  described as a *decision*, never as advice.
- Statements about safety are meant to be checkable in code. Where that is not possible —
  for example "the bus is not a trust boundary" — the limitation is written down instead
  of glossed over.
