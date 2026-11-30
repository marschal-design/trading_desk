// Preload script — exposes a typed, sandboxed API to the renderer.
//
// SECURITY: contextIsolation=true means the renderer cannot reach `process`,
// `require`, or Node globals directly. Everything passes through this bridge.
// Whitelist channel names + payload shapes here; never expose ipcRenderer raw.

import { contextBridge, ipcRenderer, IpcRendererEvent } from "electron";

import type {
  BusError,
  BusEvent,
  BusStatus,
  CallResult,
  PublishResult,
  RestartResult,
} from "./protocol";

export type {
  BusError,
  BusEvent,
  BusStatus,
  CallResult,
  PublishResult,
  RestartResult,
};

export interface DeskApi {
  busPublish: (topic: string, payload: unknown) => Promise<PublishResult>;
  busSubscribe: (pattern: string) => Promise<{ ok: boolean }>;
  busUnsubscribe: (pattern: string) => Promise<{ ok: boolean }>;
  busCall: (
    topic: string,
    payload: unknown,
    timeoutMs?: number,
    idempotencyKey?: string
  ) => Promise<CallResult>;
  busRestart: () => Promise<RestartResult>;
  onBusEvent: (handler: (event: BusEvent) => void) => () => void;
  onBusStatus: (handler: (status: BusStatus) => void) => () => void;
  getBusStatus: () => Promise<BusStatus>;
}

const api: DeskApi = {
  busPublish: (topic, payload) =>
    ipcRenderer.invoke("bus:publish", { topic, payload }),
  busSubscribe: (pattern) =>
    ipcRenderer.invoke("bus:subscribe", { pattern }),
  busUnsubscribe: (pattern) =>
    ipcRenderer.invoke("bus:unsubscribe", { pattern }),
  busCall: (topic, payload, timeoutMs, idempotencyKey) =>
    ipcRenderer.invoke("bus:call", { topic, payload, timeoutMs, idempotencyKey }),
  busRestart: () => ipcRenderer.invoke("bus:restart"),
  onBusEvent: (handler) => {
    const listener = (_event: IpcRendererEvent, data: BusEvent): void => handler(data);
    ipcRenderer.on("bus:event", listener);
    return () => ipcRenderer.removeListener("bus:event", listener);
  },
  onBusStatus: (handler) => {
    const listener = (_event: IpcRendererEvent, data: { status: BusStatus }): void =>
      handler(data.status);
    ipcRenderer.on("bus:status", listener);
    return () => ipcRenderer.removeListener("bus:status", listener);
  },
  getBusStatus: () => ipcRenderer.invoke("bus:get-status"),
};

contextBridge.exposeInMainWorld("desk", api);
