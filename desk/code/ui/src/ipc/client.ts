// Thin typed wrapper over the window.desk API exposed by preload.ts.
//
// Renderer code should ONLY import from here — never reach into window.desk
// directly. Keeps the IPC contract surface in one place + makes testing
// (with a mock implementation) easy.
//
// Browser-mode (no Electron) gracefully degrades: all calls become no-ops
// so the UI renders without crashing — useful for `npm run dev` previews.

import type {
  BusError,
  BusEvent,
  BusStatus,
  CallResult,
  DeskApi,
  PublishResult,
  RestartResult,
} from "../../electron/preload";

declare global {
  interface Window {
    desk?: DeskApi;
  }
}

let warnedNoElectron = false;

const NOT_IN_ELECTRON: BusError = {
  code: "not_running_in_electron",
  message: "window.desk is unavailable — run the Electron cockpit for bus access",
};

const NO_OP_API: DeskApi = {
  busPublish: async () => ({ ok: false, error: NOT_IN_ELECTRON }),
  busSubscribe: async () => ({ ok: false }),
  busUnsubscribe: async () => ({ ok: false }),
  busCall: async () => ({ ok: false, error: NOT_IN_ELECTRON }),
  busRestart: async () => ({ ok: false, action: "none", ready: false, waitedMs: 0 }),
  onBusEvent: () => () => undefined,
  onBusStatus: () => () => undefined,
  getBusStatus: async () => "disconnected",
};

function api(): DeskApi {
  if (typeof window !== "undefined" && window.desk) {
    return window.desk;
  }
  if (!warnedNoElectron) {
    warnedNoElectron = true;
    // eslint-disable-next-line no-console
    console.warn(
      "[desk-ui] window.desk not available — running in browser mode. " +
        "Bus calls are no-ops. Use `npm run dev:electron` for full IPC."
    );
  }
  return NO_OP_API;
}

/** True iff we're running inside Electron with the preload bridge loaded. */
export function isElectron(): boolean {
  return typeof window !== "undefined" && !!window.desk;
}

export async function busPublish(
  topic: string,
  payload: Record<string, unknown> = {}
): Promise<PublishResult> {
  return await api().busPublish(topic, payload);
}

export async function busSubscribe(pattern: string): Promise<void> {
  await api().busSubscribe(pattern);
}

/** Release one reference on a subscription pattern (pairs with `busSubscribe`). */
export async function busUnsubscribe(pattern: string): Promise<void> {
  await api().busUnsubscribe(pattern);
}

/**
 * Send a command and wait for its canonical `<topic>.response` reply.
 *
 * Never throws: a transport failure or timeout comes back as
 * `{ ok: false, error }` so the UI can show what actually happened.
 */
export async function busCall(
  topic: string,
  payload: Record<string, unknown> = {},
  timeoutMs = 5000,
  idempotencyKey?: string
): Promise<CallResult> {
  return await api().busCall(topic, payload, timeoutMs, idempotencyKey);
}

export function onBusEvent(handler: (event: BusEvent) => void): () => void {
  return api().onBusEvent(handler);
}

export function onBusStatus(handler: (status: BusStatus) => void): () => void {
  return api().onBusStatus(handler);
}

export function getBusStatus(): Promise<BusStatus> {
  return api().getBusStatus();
}

export type { BusError, BusEvent, BusStatus, CallResult, PublishResult, RestartResult };

/**
 * Re-open the bridge socket and, if the bus is down, start the brain.
 *
 * The result is health-gated: `ready` is only true once the bus port actually
 * accepted a connection, so the UI never reports "restarted" for a brain that
 * crashed on boot. Electron-only; a no-op result in browser mode.
 */
export async function busRestart(): Promise<RestartResult> {
  if (!isElectron()) {
    return {
      ok: false,
      action: "none",
      ready: false,
      waitedMs: 0,
      detail: "not running in Electron",
    };
  }
  return await api().busRestart();
}
