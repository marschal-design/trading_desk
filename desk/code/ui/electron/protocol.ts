// Shared IPC/bus protocol types (used by main, preload and renderer).
//
// Kept dependency-free so it can be imported from the sandboxed preload build
// and from the renderer without pulling Electron or `ws` in.

export interface BusError {
  code: string;
  message: string;
  detail?: unknown;
}

/** Canonical command result (see desk/code/bus/rpc.py). */
export interface CallResult {
  ok: boolean;
  result?: unknown;
  error?: BusError;
}

export interface BusEvent {
  topic: string;
  payload: Record<string, unknown>;
}

export type BusStatus = "connected" | "reconnecting" | "disconnected";

/** `reconnect` = the bus was already up; the bridge only re-established its socket. */
export type BusRestartAction = "brain" | "setup" | "run_ui" | "reconnect" | "none";

export interface RestartResult {
  ok: boolean;
  action: BusRestartAction;
  /** True once the bus port accepted a connection (health gate). */
  ready: boolean;
  waitedMs: number;
  detail?: string;
}

export interface PublishResult {
  ok: boolean;
  error?: BusError;
}
