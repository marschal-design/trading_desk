# Desk

**A local-first, multi-account algorithmic trading platform for MetaTrader 5.**

Desk runs a risk-gated execution brain on your own machine, exposes it through a
local WebSocket bus, and gives you a desktop cockpit (Electron) to observe and
operate it. It is built for *discipline*: the platform — not the strategy — decides
whether an order may be placed.

> **Status: research / demo only.** The platform is built and heavily tested
> (1600+ Python tests, 85 UI tests), but the bundled strategies are research
> examples, not a track record. Desk has **no live trading history** and ships with
> no profitability claim. Read [the safety model](#the-safety-model-read-this) before
> pointing it at real money.

---

## What it is

| Layer | What it does |
|---|---|
| **Brain** | One process that hosts the bus and ~14 modules (winglets): logging, notification, crisis, credentials, risk/compliance gate, strategy orchestrator, paper trader, broker bridge, analytics, news, terminal manager, … |
| **Bus** | Localhost WebSocket pub/sub with a canonical command/reply contract (`bus/rpc.py`). |
| **Cockpit** | Electron + React desktop UI: Home, Strategy Manager, Analytics, Calendar, Demo/Live, Management. |
| **Setup** | `setup.ps1` → a tkinter wizard that installs the toolchain, vendored Node, Electron, and the 8 MT5 terminal slots. |

Strategies can also **consult Claude** — the way a trader asks for a second opinion, before
a setup or while a position is open. It is off unless you configure it, it needs the Claude
CLI, and it sits *beside* the order path rather than in it: the platform's gate still decides
whether an order may exist. Turning AI-assisted decision-making into a first-class part of
the strategy loop — not an optional extra — is the platform's next major direction; today it
is a supported feature, not the headline.

## What it looks like

| | |
|---|---|
| [![Overview](docs/screenshots/overview.png)](docs/screenshots/overview.png) | [![Analytics](docs/screenshots/analytics.png)](docs/screenshots/analytics.png) |
| **Overview** — what the accounts are worth, what is open, which instances run, what needs a decision. | **Analytics** — paper ("statistics only"), demo ("real broker fills") and live ("real money") kept strictly apart; "low sample" until there is enough to say anything. |
| [![Strategies](docs/screenshots/strategies.png)](docs/screenshots/strategies.png) | [![Demo account](docs/screenshots/demo.png)](docs/screenshots/demo.png) |
| **Strategies** — one instance with its own numbers and risk setting, plus the template folder the brain reads. | **A demo account** — risk measured against the profile's enforced caps, equity, and the fills with their exit reasons. |

*All four are captures of the cockpit running the built-in development harness
(`scripts/dev_runner.py`), which seeds `sample_*` accounts: the numbers are sample data, not
a track record. Nothing here is a performance claim.*

## The safety model (read this)

- **The platform is the gatekeeper.** In the operator brain, sizing is risk% × a fixed 100k
  base, enforced server-side: the strategy's `lots` is replaced by the platform's
  `RiskGovernor`, and the demo/live executor re-validates size and stop geometry before
  `order_send`. Every open carries a gate ticket — an HMAC over the exact order, minted by
  the handle that ran sizing and the compliance gate — so the executor refuses a signal
  that never passed the gate, was replayed with a different size, or has expired.
  Strategies cannot bypass it *through their handle*. The paper pilot
  (`desk_run`) is the exception on **sizing**: it runs the legacy pass-through (strategy
  lots are used as-is) so research strategies can be compared on their own sizing — use
  the operator brain (`operator`) when you want the platform to size every order.
- **Fail-closed.** A missing account state, a stale quote, a news window, a daily
  drawdown breach, or an active crisis lock blocks new entries.
- **One crisis path.** `crisis.trigger` writes the lockfile, emits the activation
  event, and flattens positions. `crisis.clear` (token `RESUME`) is the only way back.
- **Paper first.** A seeded `paper_1` account lets you exercise the whole loop with
  zero broker setup. Demo/live requires explicit credentials and terminal setup.
- **Local-only.** The bus listens on `127.0.0.1`, has no authentication, and must
  never be exposed to a network. See [SECURITY.md](SECURITY.md).
- **Known limit:** LIMIT/STOP entries work on paper accounts; demo/live rejects them
  (`unsupported_order_type`) because the broker seam has no pending orders yet. It
  refuses rather than filling at market. See the
  [template guide](desk/code/docs/STRATEGY_TEMPLATE_GUIDE.md#33-default_configjson-schema).

## Quickstart (Windows 10/11)

You need **Windows** and **Python 3.12**, and nothing else — no Node, no `uv`, no MT5 yet.
The wizard installs the rest.

```powershell
# 1. Python 3.12 (skip if `py -3.12 --version` already works)
winget install Python.Python.3.12
#    ...or https://www.python.org/downloads/ — tick "Add python.exe to PATH"

# 2. Get the code
git clone https://github.com/marschal-design/trading_desk.git desk
cd desk

# 3. Run the wizard
.\setup.cmd
```

`setup.cmd` exists because a `.ps1` has no file association on a stock Windows install:
typing `.\setup.ps1` outside PowerShell opens Notepad instead of running it. From
PowerShell, `powershell -ExecutionPolicy Bypass -File setup.ps1` works too.

### What the wizard asks you

It is a short, guided sequence — every step has a default and nothing is overwritten:

1. **"Desk setup"** — shows what is already installed (fresh, repair, or ready) and asks
   whether to refresh the dependencies. Say no if you are just re-running it.
2. **Where the MT5 terminals live** — pick a drive/folder. Desk keeps 8 separate portable
   terminals there, one per account slot.
3. **Dependencies** — installs `uv`, the Python packages, a vendored Node, `node_modules`
   and Electron, with a progress window. This is the slow step (a few minutes).
4. **"Do you already have MetaTrader 5?"** — *Yes* points it at your installation, *No*
   downloads the official installer and waits for you to finish it. Either way it is then
   cloned into the 8 slots; an existing terminal folder is never overwritten.
5. **"Setup complete"** — with three buttons: **Enable AutoTrading** (drives the demo
   terminals' UI), **Start the platform** (brain + cockpit, in the background), or
   **Finish**.

Everything the wizard decides is logged to `desk/state/logs/setup.log`.

### After the wizard

If you picked **Start the platform**, the cockpit window opens on its own. You do not need
MT5 or a broker account to use it:

- a paper account (`paper_1`) is seeded on first run, so you can exercise the whole loop
  without a broker;
- the bundled strategy templates are registered at brain start, so **Strategies** already
  lists them;
- **Strategies → Spawn instance** puts one of them on `paper_1`; paper fills appear on the
  next bar.

Demo/live comes later: **Management → Credentials** (DPAPI-encrypted, local) plus a
logged-in terminal. Nothing about that is required to explore the platform.

If something went wrong, the wizard's last dialog is a diagnostics overview, and
[docs/troubleshooting.md](docs/troubleshooting.md) starts with the failures people actually
hit.

Manual start (after setup):

```powershell
.\desk.cmd start --ui
```

`desk_run` (paper-only) and `operator` (paper + demo/live) are the two brains;
`run_ui.ps1` (dev launcher, rebuilds the renderer) reuses an already-running brain
instead of starting a second one.

### Run it in the background

Normal operation does not need an open terminal:

```powershell
.\desk.cmd start --brain operator --ui   # brain + cockpit, no console window
.\desk.cmd status                        # running? still answering? which pid?
.\desk.cmd logs -f                       # follow the brain log
.\desk.cmd stop                          # graceful shutdown (system.shutdown)
```

`--brain` defaults to the paper-only pilot (`desk_run`); `operator` is the brain that also
executes demo/live orders.

`desk.cmd` is the same entry point as `desk.ps1`, wrapped so it also works from
`cmd.exe`, Git Bash or the Run box — a `.ps1` has no file association on a stock
Windows install, so typing `.\desk.ps1 …` outside PowerShell opens Notepad instead of
running it. Use `.\desk.ps1 …` when you are already in PowerShell.

The supervisor records what it started in `desk/state/runtime.json` and confirms it
through the brain's own `system.status` answer — including `boot_complete`, so the
hand-off happens only once every module has subscribed. "Something is listening on the
port" is never mistaken for "the brain is up". See
[docs/operations.md](docs/operations.md#start-inspect-stop).

## Verify it yourself

```powershell
cd desk\code
.venv\Scripts\python.exe -m pytest -q -m "not local_only"
.venv\Scripts\python.exe -m scripts.first_run        # register bundled strategies
cd ui
npm run lint && npm test && npm run build:bundle
```

Expected: ~1600 Python tests pass (2 skipped), 85 UI tests pass, both type-checks
and the production build are clean.

## Repository map

```
.
├── docs/                 the documentation set — start at docs/README.md
├── .github/              CI (tests, types, lint) and issue templates
└── desk/
    ├── code/             Python platform + Electron UI
    │   ├── bus/          WebSocket bus + canonical command/reply contract
    │   ├── modules/      the winglets (risk, compliance, execution, analytics, news, …)
    │   ├── scripts/      brain entrypoints, setup wizard, operational scripts
    │   ├── ui/           Electron main + React renderer
    │   ├── tests/        pytest suite
    │   └── docs/         architecture, bus topics, database, primitives, template guide
    ├── strategies/       two worked examples + the shared helper library
    ├── compliance/       FTMO / crypto rule profiles
    └── deployment/       example brain manifests
```

## Documentation

Start at [docs/README.md](docs/README.md) for the map, then:

- [docs/explanation.md](docs/explanation.md) — how Desk works
- [docs/security-model.md](docs/security-model.md) — what is enforced before real money moves
- [docs/operations.md](docs/operations.md) — start, stop, back up, recover
- [docs/troubleshooting.md](docs/troubleshooting.md) — the failures you will actually hit
- [docs/strategies.md](docs/strategies.md) — writing and importing a strategy
- [desk/code/docs/ARCHITECTURE.md](desk/code/docs/ARCHITECTURE.md) — processes and module responsibilities
- [desk/code/docs/BUS_TOPICS.md](desk/code/docs/BUS_TOPICS.md) — the bus contract
- [desk/code/docs/STRATEGY_TEMPLATE_GUIDE.md](desk/code/docs/STRATEGY_TEMPLATE_GUIDE.md) — the full template contract
- [docs/roadmap.md](docs/roadmap.md) — what is still missing, honestly

## Disclaimer

Desk is software, not financial advice. Trading carries risk of loss. The bundled
strategies are research examples; backtests are not evidence of future results.
Run on demo accounts first, keep the platform's risk limits intact, and use your
own judgement.

**Machine-level scripts are opt-in.** Nothing in this repository reboots your PC,
changes your boot order, or stores a password unless you explicitly ask it to; see
[docs/operations.md](docs/operations.md#machine-maintenance).

## License

Desk is **source-available, not open source**. It ships under the
[PolyForm Perimeter License 1.0.1](LICENSE), which in plain terms means:

- **Use it for anything** — personal or company trading, research, teaching, modifying
  it, running it on as many accounts as you want.
- **Keep what you make.** Profits from your own trading are yours, and so are the
  changes you write.
- **Share it, with the notices.** You may redistribute it, changed or unchanged, as long
  as recipients also get the license and the `Required Notice` line — see
  [NOTICE](NOTICE).
- **Do not compete with it.** You may not ship it, or a work based on it, as a product
  that substitutes for Desk: no repackaging and reselling as-is, no folding it into a
  competing platform, no hosting it as a service that offers the same value.

Why that license, and what it does and does not permit, is in
[docs/faq.md](docs/faq.md#can-i-use-desk-commercially) and [LICENSE](LICENSE).
Brand names and logos are covered separately in [TRADEMARK.md](TRADEMARK.md).

## Contributing

Bug reports and fixes are welcome — see [CONTRIBUTING.md](CONTRIBUTING.md).
Contributions require agreeing to the [CLA](CLA.md) so the project can keep a single
licensing story.
