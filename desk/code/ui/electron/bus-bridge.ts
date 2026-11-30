// BusBridge — WebSocket client for the desk-platform bus, run in Electron main.
//
// Mirrors `desk/code/bus/client.py` API surface (subscribe / publish / call)
// using the same JSON envelope shape from `desk/code/bus/message.py`.
//
// Command/response contract (desk/code/bus/rpc.py): request topic X, reply on
// `X.response` with the same top-level correlation_id and `{ok, result|error}`.
// `call()` owns subscription refcounting so repeated queries never leak patterns.
//
// Reliability: publish fails loudly when offline (the renderer must not report
// success for a message that never left), the socket has a ping/pong watchdog
// to detect half-open connections, and reconnects back off exponentially.

import WebSocket from "ws";
import { randomUUID } from "crypto";

import type { BusError, BusStatus, CallResult, PublishResult } from "./protocol";

const NOT_CONNECTED: BusError = {
  code: "not_connected",
  message: "the desk UI is not connected to the bus",
};

const TIMEOUT_CODE = "timeout";
const BUS_CLOSED = "bus_closed";

interface MessageEnvelope {
  topic: string;
  sender: string;
  payload: Record<string, unknown>;
  correlation_id?: string;
  idempotency_key?: string;
  ts_utc?: string;
}

interface ControlFrame {
  type: "subscribe" | "unsubscribe";
  patterns: string[];
}

export interface BusBridgeOptions {
  busUrl: string;
  clientName: string;
  onEvent: (topic: string, payload: Record<string, unknown>) => void;
  /** Connection-state changes, so the renderer can show status + refetch on reconnect. */
  onStatus?: (status: BusStatus) => void;
  reconnectIntervalMs?: number;
  /** Ping interval for half-open detection (0 disables). */
  pingIntervalMs?: number;
}

interface PendingCall {
  replyTopic: string;
  resolve: (result: CallResult) => void;
  timer: NodeJS.Timeout;
}

export class BusBridge {
  private ws: WebSocket | null = null;
  private patterns: Map<string, number> = new Map();
  private pending: Map<string, PendingCall> = new Map();
  private closing = false;
  private reconnectTimer: NodeJS.Timeout | null = null;
  private reconnectAttempt = 0;
  private pingTimer: NodeJS.Timeout | null = null;
  private lastPong = 0;

  constructor(private options: BusBridgeOptions) {}

  async connect(): Promise<void> {
    // Resilient connect: never throws on initial failure. The UI must start
    // even if the bus is offline (dev workflow + crash recovery). On any
    // initial error we schedule a reconnect attempt and resolve quietly;
    // subscribers get queued events once the WS comes online.
    return new Promise((resolve) => {
      let settled = false;
      const ws = new WebSocket(this.options.busUrl);

      ws.on("open", () => {
        this.ws = ws;
        this.reconnectAttempt = 0;
        this.lastPong = Date.now();
        if (this.patterns.size > 0) {
          this.sendControl({
            type: "subscribe",
            patterns: Array.from(this.patterns.keys()),
          });
        }
        this.startPingWatchdog(ws);
        this.emitStatus("connected");
        if (!settled) {
          settled = true;
          resolve();
        }
      });

      ws.on("pong", () => {
        this.lastPong = Date.now();
      });

      ws.on("error", (err) => {
        // Suppress noisy unhandled rejection — log + schedule retry.
        // eslint-disable-next-line no-console
        console.warn(
          `[bus-bridge] connect to ${this.options.busUrl} failed: ${err.message ?? err}. Will retry.`
        );
        if (!settled) {
          settled = true;
          this.scheduleReconnect();
          resolve();
        }
      });

      ws.on("close", () => {
        this.stopPingWatchdog();
        if (this.ws === ws) {
          this.ws = null;
        }
        this.emitStatus("disconnected");
        if (!this.closing) {
          this.scheduleReconnect();
        }
      });

      ws.on("message", (data) => this.handleMessage(data));
    });
  }

  async publish(topic: string, payload: Record<string, unknown>): Promise<PublishResult> {
    if (!this.isOpen()) {
      return { ok: false, error: NOT_CONNECTED };
    }
    this.send({ topic, sender: this.options.clientName, payload });
    return { ok: true };
  }

  async subscribe(pattern: string): Promise<void> {
    const count = this.patterns.get(pattern) ?? 0;
    this.patterns.set(pattern, count + 1);
    if (count === 0) {
      this.sendControl({ type: "subscribe", patterns: [pattern] });
    }
  }

  async unsubscribe(pattern: string): Promise<void> {
    const count = this.patterns.get(pattern) ?? 0;
    if (count <= 1) {
      this.patterns.delete(pattern);
      this.sendControl({ type: "unsubscribe", patterns: [pattern] });
    } else {
      this.patterns.set(pattern, count - 1);
    }
  }

  /** Send a command and wait for its canonical `<topic>.response` reply. */
  async call(
    topic: string,
    payload: Record<string, unknown>,
    timeoutMs: number,
    idempotencyKey?: string
  ): Promise<CallResult> {
    if (!this.isOpen()) {
      return { ok: false, error: NOT_CONNECTED };
    }
    const replyTopic = `${topic}.response`;
    const correlationId = randomUUID();
    await this.subscribe(replyTopic);

    return new Promise<CallResult>((resolve) => {
      const timer = setTimeout(() => {
        this.pending.delete(correlationId);
        void this.unsubscribe(replyTopic);
        resolve({
          ok: false,
          error: {
            code: TIMEOUT_CODE,
            message: `no reply on ${replyTopic} within ${timeoutMs}ms`,
          },
        });
      }, timeoutMs);

      this.pending.set(correlationId, { replyTopic, resolve, timer });
      this.send({
        topic,
        sender: this.options.clientName,
        payload,
        correlation_id: correlationId,
        idempotency_key: idempotencyKey,
      });
    });
  }

  async close(): Promise<void> {
    this.closing = true;
    this.stopPingWatchdog();
    if (this.reconnectTimer) {
      clearTimeout(this.reconnectTimer);
      this.reconnectTimer = null;
    }
    for (const pending of this.pending.values()) {
      clearTimeout(pending.timer);
      pending.resolve({
        ok: false,
        error: { code: BUS_CLOSED, message: "bus client closed" },
      });
    }
    this.pending.clear();
    if (this.ws) {
      const ws = this.ws;
      this.ws = null;
      ws.close();
    }
    this.emitStatus("disconnected");
  }

  // ---------- Internals ----------

  private isOpen(): boolean {
    return this.ws !== null && this.ws.readyState === WebSocket.OPEN;
  }

  private send(envelope: MessageEnvelope): void {
    if (!this.isOpen()) {
      return; // Callers that need certainty use publish()/call(), which check first.
    }
    this.ws!.send(JSON.stringify(envelope));
  }

  private sendControl(frame: ControlFrame): void {
    if (!this.ws || this.ws.readyState !== WebSocket.OPEN) {
      return;
    }
    // Topic format MUST match Python BusServer: `_control.{subscribe,unsubscribe}`
    // (single underscore + dot). The Python BusClient uses the same.
    // A double-underscore variant silently fails — the server treats it as a
    // normal publish, no one is subscribed to it, dropped on the floor.
    const envelope: MessageEnvelope = {
      topic: `_control.${frame.type}`,
      sender: this.options.clientName,
      payload: { patterns: frame.patterns },
    };
    this.ws.send(JSON.stringify(envelope));
  }

  private handleMessage(raw: WebSocket.RawData): void {
    let envelope: MessageEnvelope;
    try {
      envelope = JSON.parse(raw.toString()) as MessageEnvelope;
    } catch {
      return;
    }
    // Internal control echoes — ignore
    if (!envelope.topic || envelope.topic.startsWith("_control.")) {
      return;
    }
    // Match pending calls by the TOP-LEVEL envelope correlation_id AND the exact
    // reply topic, so an unrelated message with the same id can never resolve it.
    const correlationId = envelope.correlation_id;
    if (correlationId) {
      const pending = this.pending.get(correlationId);
      if (pending && envelope.topic === pending.replyTopic) {
        clearTimeout(pending.timer);
        this.pending.delete(correlationId);
        void this.unsubscribe(pending.replyTopic);
        pending.resolve(toCallResult(envelope.payload));
        return;
      }
    }
    // Generic broadcast
    this.options.onEvent(envelope.topic, envelope.payload ?? {});
  }

  private startPingWatchdog(ws: WebSocket): void {
    this.stopPingWatchdog();
    const interval = this.options.pingIntervalMs ?? 20_000;
    if (interval <= 0) return;
    this.pingTimer = setInterval(() => {
      if (ws.readyState !== WebSocket.OPEN) return;
      if (Date.now() - this.lastPong > interval * 2.5) {
        // eslint-disable-next-line no-console
        console.warn("[bus-bridge] no pong from the bus — terminating half-open socket");
        ws.terminate();
        return;
      }
      try {
        ws.ping();
      } catch {
        // The close handler will schedule the reconnect.
      }
    }, interval);
  }

  private stopPingWatchdog(): void {
    if (this.pingTimer) {
      clearInterval(this.pingTimer);
      this.pingTimer = null;
    }
  }

  private scheduleReconnect(): void {
    if (this.reconnectTimer || this.closing) return;
    this.emitStatus("reconnecting");
    const base = this.options.reconnectIntervalMs ?? 1000;
    const delay = Math.min(10_000, base * 2 ** Math.min(this.reconnectAttempt, 3));
    this.reconnectAttempt += 1;
    this.reconnectTimer = setTimeout(() => {
      this.reconnectTimer = null;
      this.connect().catch(() => this.scheduleReconnect());
    }, delay + Math.floor(Math.random() * 250));
  }

  private emitStatus(status: BusStatus): void {
    if (this.options.onStatus) {
      try {
        this.options.onStatus(status);
      } catch {
        /* never let a status listener break the bridge */
      }
    }
  }
}

/** Normalise a reply payload into a CallResult (legacy payloads stay usable). */
function toCallResult(payload: Record<string, unknown> | undefined): CallResult {
  const body = payload ?? {};
  if (body.ok === true) {
    return { ok: true, result: body.result };
  }
  if (body.ok === false) {
    const raw = body.error;
    if (raw && typeof raw === "object") {
      const err = raw as { code?: unknown; message?: unknown; detail?: unknown };
      return {
        ok: false,
        error: {
          code: String(err.code ?? "internal"),
          message: String(err.message ?? "command failed"),
          detail: err.detail,
        },
      };
    }
    return {
      ok: false,
      error: {
        code: "internal",
        message: String(raw ?? body.message ?? "command failed"),
      },
    };
  }
  // Legacy shape: the payload itself is the result.
  return { ok: true, result: body };
}
