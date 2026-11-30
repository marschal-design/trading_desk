// Electron main process — owns the bus client + window lifecycle.
//
// Architecture (Phase 6 kickoff 2026-05-11):
//   - Main process holds the BusClient (WebSocket to localhost:7777)
//   - Renderer is sandboxed (Chromium); communicates via contextBridge
//   - All bus publishes/subscribes route through main → typed IPC channels
//   - DB reads also route through main (Phase 6c+: direct SQLAlchemy calls
//     via a Python sidecar; Phase 6b uses bus request/response only)

import { app, BrowserWindow, ipcMain } from "electron";
import { join } from "path";
import { existsSync, mkdirSync, appendFileSync } from "fs";
import { spawn } from "child_process";
import { createConnection } from "net";
import { BusBridge } from "./bus-bridge";
import type { BusStatus, RestartResult } from "./protocol";

// __dirname = <repo>/desk/code/ui/dist-electron/electron (run + dev mode).
const DESK_ROOT = join(__dirname, "..", "..", "..", "..");
const DESK_CODE = join(DESK_ROOT, "code");
const REPO_ROOT = join(DESK_ROOT, "..");
const LOG_DIR = join(DESK_ROOT, "state", "logs");

function mainLog(msg: string): void {
  try {
    mkdirSync(LOG_DIR, { recursive: true });
    appendFileSync(
      join(LOG_DIR, "electron_main.log"),
      `[${new Date().toISOString()}] ${msg}\n`
    );
  } catch {
    // never crash the main process over logging
  }
}

// Two ways to run the bundled renderer without a vite dev-server:
//   - a packaged app (electron-builder), OR
//   - DESK_UI_MODE=run (non-packaged "reliable" path: vite build → loadFile).
// Everything else (dev) loads the vite hot-reload server.
const RUN_MODE = process.env.DESK_UI_MODE === "run";
const isDev = !app.isPackaged && !RUN_MODE;
const DEV_URL = "http://localhost:5173";

let mainWindow: BrowserWindow | null = null;
let busBridge: BusBridge | null = null;
// Last known connection state — the renderer PULLS this on mount (bus:get-status)
// so it can't miss the one-shot "connected" event if the bridge connects first.
let lastBusStatus: BusStatus = "disconnected";

// Topics the renderer may publish/call. The preload runs with the app's full bus
// credentials, so a renderer that ends up on a foreign page must still be unable to
// drive the platform outside this list (audit H13).
const PUBLISH_TOPIC_PATTERNS: RegExp[] = [
  /^analytics\.request\.[a-z0-9_]+$/,
  /^news\.request\.[a-z0-9_]+$/,
  /^strategy\.(spawn_request|despawn_request|rescan_templates|start_request|stop_request|pause_request|resume_request|close_request|modify_request|cancel_order_request)(\.[A-Za-z0-9_.-]+)?$/,
  /^config\.(set_account|set_instance_risk)(\.[A-Za-z0-9_.-]+)?$/,
  /^cred\.(store|revoke|list|has_active)$/,
  /^crisis\.(trigger|clear)$/,
  /^winglet\.[A-Za-z0-9_.-]+\.restart$/,
  /^system\.(status|shutdown)$/,
];

function publishTopicAllowed(topic: unknown): boolean {
  return (
    typeof topic === "string" &&
    topic.length > 0 &&
    topic.length <= 256 &&
    PUBLISH_TOPIC_PATTERNS.some((re) => re.test(topic))
  );
}

function subscribePatternAllowed(pattern: unknown): boolean {
  return (
    typeof pattern === "string" &&
    pattern.length > 0 &&
    pattern.length <= 256 &&
    !pattern.startsWith("_control")
  );
}

async function createWindow(): Promise<void> {
  mainWindow = new BrowserWindow({
    width: 1400,
    height: 900,
    backgroundColor: "#0d1117",
    webPreferences: {
      preload: join(__dirname, "preload.js"),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
    },
  });

  if (isDev) {
    // Retry loadURL up to 30s — Vite dev server may not be ready yet when
    // dev:electron is started from a single-terminal flow. Without this the
    // window shows the Chromium "site can't be reached" page.
    const start = Date.now();
    const maxWaitMs = 30_000;
    while (true) {
      try {
        await mainWindow.loadURL(DEV_URL);
        break;
      } catch (err) {
        if (Date.now() - start > maxWaitMs) {
          // eslint-disable-next-line no-console
          console.warn(
            `[main] giving up loading ${DEV_URL} after ${maxWaitMs}ms — start Vite first (npm run dev).`
          );
          break;
        }
        await new Promise((r) => setTimeout(r, 500));
      }
    }
    mainWindow.webContents.openDevTools({ mode: "detach" });
  } else {
    // Built bundle. Packaged: dist sits next to dist-electron inside the asar
    // (__dirname=.../dist-electron/electron → ../dist). Non-packaged run-mode:
    // tsc output is <ui>/dist-electron/electron, vite output is <ui>/dist → ../../dist.
    const indexHtml = app.isPackaged
      ? join(__dirname, "..", "dist", "index.html")
      : join(__dirname, "..", "..", "dist", "index.html");
    await mainWindow.loadFile(indexHtml);
  }

  mainWindow.on("closed", () => {
    mainWindow = null;
  });

  // Navigation hardening: the preload — and therefore `window.desk` with full bus
  // access — is attached to the window, not to an origin. Keep the window on the
  // app's own URL and refuse to create additional windows.
  mainWindow.webContents.setWindowOpenHandler(({ url }) => {
    mainLog(`blocked window.open to ${url}`);
    return { action: "deny" };
  });
  mainWindow.webContents.on("will-navigate", (event, url) => {
    const allowedPrefix = isDev ? DEV_URL : "file://";
    if (!url.startsWith(allowedPrefix)) {
      event.preventDefault();
      mainLog(`blocked navigation to ${url}`);
    }
  });
  mainWindow.webContents.session.setPermissionRequestHandler((_wc, _permission, callback) => {
    callback(false);
  });
}

async function initBusBridge(): Promise<void> {
  const busUrl = process.env.DESK_BUS_URL ?? "ws://127.0.0.1:7777";
  busBridge = new BusBridge({
    busUrl,
    clientName: "ui-electron",
    onEvent: (topic, payload) => {
      // Forward every bus message to renderer
      if (mainWindow && !mainWindow.isDestroyed()) {
        mainWindow.webContents.send("bus:event", { topic, payload });
      }
    },
    onStatus: (status) => {
      // Connection-state → renderer (drives the status banner + reconnect-refetch)
      lastBusStatus = status;
      if (mainWindow && !mainWindow.isDestroyed()) {
        mainWindow.webContents.send("bus:status", { status });
      }
    },
  });
  await busBridge.connect();
}

function busPort(): number {
  try {
    const parsed = new URL(process.env.DESK_BUS_URL ?? "ws://127.0.0.1:7777");
    return Number(parsed.port) || 7777;
  } catch {
    return 7777;
  }
}

/** True when something is accepting TCP connections on the bus port. */
function probePort(port: number, timeoutMs = 600): Promise<boolean> {
  return new Promise((resolve) => {
    const socket = createConnection({ host: "127.0.0.1", port, timeout: timeoutMs });
    const done = (open: boolean): void => {
      socket.removeAllListeners();
      socket.destroy();
      resolve(open);
    };
    socket.once("connect", () => done(true));
    socket.once("timeout", () => done(false));
    socket.once("error", () => done(false));
  });
}

async function waitForPort(port: number, timeoutMs: number): Promise<boolean> {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    if (await probePort(port)) return true;
    await new Promise((r) => setTimeout(r, 500));
  }
  return probePort(port);
}

/**
 * Ready = the brain answers `system.status` with `boot_complete`.
 *
 * A listening port only proves something bound it; the brain starts answering while
 * its modules are still subscribing, which is how a fresh cockpit ended up with
 * "no subscriber" for the module it asked first. Older brains do not send the field,
 * so a missing `boot_complete` counts as ready.
 */
async function waitForReady(timeoutMs: number): Promise<boolean> {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    if (busBridge) {
      const res = await busBridge.call("system.status", {}, 2000);
      if (res.ok) {
        const answer = res.result as { boot_complete?: boolean } | null;
        if (answer?.boot_complete !== false) return true;
      }
    }
    await new Promise((r) => setTimeout(r, 300));
  }
  return false;
}

async function reconnectBridge(): Promise<void> {
  if (!busBridge) return;
  await busBridge.close();
  await busBridge.connect();
}

function wireIpc(): void {
  ipcMain.handle("bus:publish", async (_event, args: { topic: string; payload: unknown }) => {
    if (!busBridge) {
      return {
        ok: false,
        error: { code: "not_initialized", message: "BusBridge not initialized" },
      };
    }
    if (!publishTopicAllowed(args?.topic)) {
      return {
        ok: false,
        error: { code: "topic_not_allowed", message: `topic not allowed: ${String(args?.topic)}` },
      };
    }
    return await busBridge.publish(args.topic, args.payload as Record<string, unknown>);
  });

  ipcMain.handle("bus:subscribe", async (_event, args: { pattern: string }) => {
    if (!busBridge) throw new Error("BusBridge not initialized");
    if (!subscribePatternAllowed(args?.pattern)) {
      throw new Error(`pattern not allowed: ${String(args?.pattern)}`);
    }
    await busBridge.subscribe(args.pattern);
    return { ok: true };
  });

  ipcMain.handle("bus:unsubscribe", async (_event, args: { pattern: string }) => {
    if (!busBridge) throw new Error("BusBridge not initialized");
    if (!subscribePatternAllowed(args?.pattern)) {
      throw new Error(`pattern not allowed: ${String(args?.pattern)}`);
    }
    await busBridge.unsubscribe(args.pattern);
    return { ok: true };
  });

  ipcMain.handle("bus:get-status", () => lastBusStatus);

  // (Re)start the bus, with a real health gate.
  //
  //  1. If the bus port already accepts connections, only re-open the bridge
  //     socket ("reconnect"). No second brain, no wrong-brain guess.
  //  2. Otherwise spawn the brain that matches this machine: `operator` when
  //     credentials exist (paper + demo/live), else `desk_run` (paper-only).
  //  3. Wait until the port accepts a connection, then reconnect the bridge and
  //     report how long it took. `ok` means the bus is actually reachable.
  ipcMain.handle("bus:restart", async (): Promise<RestartResult> => {
    const started = Date.now();
    const port = busPort();
    if (await probePort(port)) {
      await reconnectBridge();
      // The port may belong to a brain that is still booting; wait for its own
      // readiness answer before telling the cockpit "the bus is up".
      const ready = await waitForReady(15_000);
      mainLog(
        `bus:restart — bus already listening on :${port}; bridge re-opened (ready=${ready})`
      );
      return {
        ok: ready,
        action: "reconnect",
        ready,
        waitedMs: Date.now() - started,
        detail: ready
          ? `bus already listening on :${port}`
          : `something is listening on :${port} but the brain did not report ready`,
      };
    }

    const venvPy = join(DESK_CODE, ".venv", "Scripts", "python.exe");
    const credentials = join(DESK_ROOT, "state", "dbs", "credentials.db");
    const setupPs1 = join(REPO_ROOT, "setup.ps1");
    const runUiPs1 = join(DESK_CODE, "scripts", "run_ui.ps1");

    mainLog(
      `bus:restart — deskCode=${DESK_CODE} repoRoot=${REPO_ROOT} ` +
        `venv=${existsSync(venvPy)} credentials=${existsSync(credentials)} ` +
        `setupPs1=${existsSync(setupPs1)} runUi=${existsSync(runUiPs1)}`
    );

    const spawnDetached = (cmd: string, args: string[], cwd: string): void => {
      const child = spawn(cmd, args, {
        cwd,
        detached: true,
        stdio: ["ignore", "pipe", "pipe"],
        windowsHide: true,
      });
      child.stdout?.on("data", (d: Buffer) => mainLog(`[${cmd} stdout] ${d.toString().trim()}`));
      child.stderr?.on("data", (d: Buffer) => mainLog(`[${cmd} stderr] ${d.toString().trim()}`));
      child.on("error", (e) => mainLog(`[${cmd} ERROR] ${e.message}`));
      child.on("exit", (code) => mainLog(`[${cmd} exit] ${code ?? "null"}`));
      child.unref();
    };

    let action: RestartResult["action"] = "none";
    let detail = "";
    if (existsSync(venvPy)) {
      const brain = existsSync(credentials) ? "operator" : "desk_run";
      const module = brain === "operator" ? "scripts.operator" : "scripts.desk_run";
      spawnDetached(venvPy, ["-u", "-m", module], DESK_CODE);
      action = "brain";
      detail = `spawned ${brain}`;
    } else if (existsSync(setupPs1)) {
      spawnDetached("powershell.exe", ["-ExecutionPolicy", "Bypass", "-File", setupPs1], REPO_ROOT);
      action = "setup";
      detail = "setup wizard launching";
    } else if (existsSync(runUiPs1)) {
      spawnDetached("powershell.exe", ["-ExecutionPolicy", "Bypass", "-File", runUiPs1], DESK_CODE);
      action = "run_ui";
      detail = "run_ui.ps1 launching";
    } else {
      return {
        ok: false,
        action,
        ready: false,
        waitedMs: Date.now() - started,
        detail: "nothing to spawn — start the brain manually (run_ui.ps1)",
      };
    }

    const portUp = await waitForPort(port, 60_000);
    if (portUp) await reconnectBridge();
    // Port open is not ready: wait for `system.status` with boot_complete, so the
    // cockpit's first query cannot race the modules that are still subscribing.
    const ready = portUp ? await waitForReady(45_000) : false;
    const waitedMs = Date.now() - started;
    mainLog(`bus:restart -> action=${action} ready=${ready} waitedMs=${waitedMs}`);
    return {
      ok: ready,
      action,
      ready,
      waitedMs,
      detail:
        detail +
        (ready
          ? `; bus ready on :${port}`
          : portUp
            ? `; port :${port} is open but the brain never reported ready`
            : `; bus did not come up on :${port} within 60s`),
    };
  });

  ipcMain.handle("bus:call", async (
    _event,
    args: { topic: string; payload: unknown; timeoutMs?: number; idempotencyKey?: string }
  ) => {
    if (!busBridge) {
      return {
        ok: false,
        error: { code: "not_initialized", message: "BusBridge not initialized" },
      };
    }
    if (!publishTopicAllowed(args?.topic)) {
      return {
        ok: false,
        error: { code: "topic_not_allowed", message: `topic not allowed: ${String(args?.topic)}` },
      };
    }
    return await busBridge.call(
      args.topic,
      args.payload as Record<string, unknown>,
      args.timeoutMs ?? 5000,
      args.idempotencyKey
    );
  });
}

app.whenReady().then(async () => {
  wireIpc();
  // Start bus connect in the background — bridge handles failure gracefully
  // with auto-reconnect. The window must open whether bus is up or not.
  initBusBridge().catch((err) => {
    // eslint-disable-next-line no-console
    console.warn(`[main] initBusBridge failed: ${err}`);
  });
  await createWindow();

  app.on("activate", () => {
    if (BrowserWindow.getAllWindows().length === 0) {
      createWindow();
    }
  });
});

app.on("window-all-closed", () => {
  if (process.platform !== "darwin") {
    app.quit();
  }
});

app.on("before-quit", async () => {
  if (busBridge) {
    await busBridge.close();
    busBridge = null;
  }
});
