# desk/code — the platform implementation

Python 3.12 + asyncio. This folder is the runnable platform: the WebSocket bus, the
winglets (modules), the SQLite layer, the operational scripts, and the Electron UI.

## Setup

The supported path is the wizard at the repository root:

```powershell
cd ..\..
powershell -ExecutionPolicy Bypass -File setup.ps1
```

Manual (if you already have Python 3.12 and `uv`):

```powershell
uv sync --extra dev
.venv\Scripts\python.exe -m pytest -q -m "not local_only"
```

## Run

```powershell
# Cockpit + brain (reuses a running brain; does not start a second one)
powershell -ExecutionPolicy Bypass -File scripts\run_ui.ps1 -Brain operator

# Brain only (paper pilot / unified operator)
.venv\Scripts\python.exe -u -m scripts.desk_run
.venv\Scripts\python.exe -u -m scripts.operator

# Register the bundled strategy templates (also happens automatically at brain start)
.venv\Scripts\python.exe -m scripts.first_run --brain operator
```

## Layout

```
code/
├── bus/              WebSocket bus: server, client, message envelope, rpc contract
├── modules/          the winglets + their domain logic (risk, compliance, execution, …)
├── winglets/         BaseWinglet: lifecycle, heartbeat, restart command, audit helper
├── db/               SQLAlchemy models + 6 SQLite DBs (run_db_root / operator_db_root)
├── errors/           DeskError taxonomy + retry decorators
├── audit/            hash-chain audit primitives
├── config/           4-layer Pydantic config schemas
├── security/         Windows DPAPI wrapper for credentials
├── analytics/        shared analytics queries
├── scripts/          entrypoints: brains, setup wizard, ops scripts
├── ui/               Electron main + React renderer (see ui/README.md)
├── tests/            pytest suite (mirrors the package layout)
├── docs/             architecture, bus topics, DB, logging, primitives, guides
└── setup_core.py     stdlib-only logic behind the setup wizard
```

## Tests and checks

```powershell
.venv\Scripts\python.exe -m pytest -q -m "not local_only"
.venv\Scripts\python.exe -m ruff check .

cd ui
npm run lint
npm test
npm run build:bundle
```

Markers: default = unit, `integration` = in-process integration, `local_only` = needs
real MT5 / a real Claude CLI (never run in CI).

## The one rule that matters

The bus speaks **one** command/reply contract (`bus/rpc.py`): request `<topic>`, reply
`<topic>.response` with `{ok, result|error}` and a top-level `correlation_id`.
If you add a command, add its reply. If you add a UI action, use `busCall()` and show
the real result. See [docs/BUS_TOPICS.md](docs/BUS_TOPICS.md).

## Docs

- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)
- [docs/BUS_TOPICS.md](docs/BUS_TOPICS.md)
- [docs/PLATFORM_PRIMITIVES.md](docs/PLATFORM_PRIMITIVES.md)
- [docs/DATABASE.md](docs/DATABASE.md)
- [../../docs/README.md](../../docs/README.md) — the documentation map
