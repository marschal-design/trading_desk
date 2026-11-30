# desk-ui — Electron + React + TypeScript

UI for the desk platform. Renders 6 tabs against the WebSocket bus
(default `localhost:7777`, override with `DESK_BUS_URL` — e.g. `:7799` for the soak).
Home, Strategy Manager, Demo + Live (the risk/health cockpit), Calendar are live;
the connection banner shows bus state at-a-glance and the cockpit auto-refetches on reconnect.

## Architecture

- **Electron main** (`electron/main.ts`) — holds the BusClient + window lifecycle
- **Preload** (`electron/preload.ts`) — exposes `window.desk` API to renderer via
  `contextBridge` (renderer is sandboxed; no Node access)
- **Renderer** (`src/`) — React + React Router + Zustand store
- **State** flows: bus event → main process → IPC `bus:event` → renderer Zustand
  store → component re-render
- **Actions** flow: renderer button click → IPC `bus:publish` → main process →
  BusClient → WebSocket → backend winglet

## Prerequisites

- **Node.js ≥ 20** (LTS recommended)
- npm or pnpm

If Node is not installed: download LTS from https://nodejs.org/ — standard install
adds `node` + `npm` to PATH.

## Run — the launcher (recommended)

One reliable command brings up everything in order, idempotently:

```powershell
# from anywhere — run-mode (built bundle) + the OPERATOR brain on :7777 (paper + demo, the one to use)
powershell -ExecutionPolicy Bypass -File desk/code/scripts/run_ui.ps1 -Brain operator

powershell -ExecutionPolicy Bypass -File desk/code/scripts/run_ui.ps1                     # default brain = desk_run (legacy paper pilot)
powershell -ExecutionPolicy Bypass -File desk/code/scripts/run_ui.ps1 -Mode dev -Brain operator   # vite hot-reload (UI dev)
powershell -ExecutionPolicy Bypass -File desk/code/scripts/run_ui.ps1 -Brain soak        # observe the demo-only soak on :7799
powershell -ExecutionPolicy Bypass -File desk/code/scripts/run_ui.ps1 -Brain none -BusUrl ws://127.0.0.1:7799  # attach only
```

The brains: **`operator`** = the unified brain (paper + demo in one, `deployment/operator.json`) —
the one to use. `soak` = `acceptance_run --live` (demo-only). `desk_run` = legacy paper pilot.
PREREQ for operator/soak demo fills: the demo MT5 terminals up + logged in + AutoTrading on.

The launcher: preflights (Node ≥20, `npm ci` if needed) → ensures a **brain** is up on the
bus port (starts it DETACHED + independent if not — closing the UI never stops trading; it
will NOT start a second brain if the port is already listening) → builds the bundle (run) or
starts vite (dev) → launches Electron. `DESK_BUS_URL` selects which brain the cockpit observes.

## Two modes (why)

- **run** (default, reliable): `vite build` → Electron `loadFile(dist)` (set via
  `DESK_UI_MODE=run`). No vite process to babysit; vendors are bundled; survives restarts.
- **dev** (UI work): vite hot-reload server on `:5173`, Electron loads it.

## Manual (if you prefer separate terminals)

```bash
# Terminal 1 — a brain that HOSTS the bus + winglets (NOT bare `python -m bus.server`,
#   which gives an empty UI). desk_run = paper pilot on :7777 with the full cockpit wiring.
cd desk/code && .venv/Scripts/python.exe -m scripts.desk_run

# Terminal 2 — the UI (dev-mode needs BOTH of these; run-mode skips vite)
cd desk/code/ui && npm run dev          # vite :5173
cd desk/code/ui && npm run dev:electron # electron (loads :5173)
```

## Install

```bash
cd desk/code/ui && npm ci   # reproducible install from package-lock (~1-2 min first time)
```

## Tests

```bash
npm test                  # Vitest unit tests (busStore, components)
npm run test:e2e          # Playwright smoke (uses stubbed window.desk; no Electron)
npm run lint              # tsc --noEmit (type check only)
```

E2E smoke tests run against the Vite dev server with a stubbed `window.desk` so
they don't need Electron or the Python bus. Real-Electron e2e is in MUSTDO post-MVP.

## Folder map

```
electron/
  main.ts          — Electron app entry + IPC handlers
  preload.ts       — contextBridge → window.desk
  bus-bridge.ts    — WebSocket client wrapper for Electron main
src/
  main.tsx         — React entry point
  App.tsx          — Routes + global subscriptions
  ipc/client.ts    — Typed wrapper around window.desk
  store/busStore.ts — Zustand: ingests bus events, exposes slices
  components/      — Shared widgets (TabNav, LED, KillSwitch)
  pages/           — Per-tab pages (Home, StrategyManager, Demo/Live cockpit, Calendar live)
  styles/global.css — Dark mode theme
tests/             — Vitest + Playwright
```

## Bus topics this UI cares about

Subscribed at app boot via `useBusSubscriptions`:

- `winglet.**` — module status LEDs
- `logs.event` — live log feed
- `logs.metrics` — log health panel (Phase 6c)
- `account.state.**` — account cards
- `crisis.**` — crisis banner + lock state

Published on user actions:

- `crisis.kill_all` — management tab kill switch (dual-confirm gated)
- `winglet.<name>.restart` — per-module restart button

Future topics (Phase 6c+) added per BUS_TOPICS.md.
