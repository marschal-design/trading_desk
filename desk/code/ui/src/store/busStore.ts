// busStore — central Zustand store that ingests bus events and routes them
// to feature-specific slices.
//
// Slices:
//   - moduleStatus  : winglet.<name>.online/offline/heartbeat
//   - logFeed       : curated LIVE activity (winglet online/offline + strategy
//                     spawn/trade events + news) — heartbeats excluded (too noisy).
//                     NOTE: nothing publishes `logs.event` today, so the feed is
//                     built from real action topics, not that dead topic.
//   - accountStates : account.state.<account_id>
//   - crisis        : crisis.<mode> / crisis.cleared
//   - busConnection : connection status + reconnect attempts

import { create } from "zustand";
import {
  busCall,
  busSubscribe,
  busUnsubscribe,
  getBusStatus,
  onBusEvent,
  onBusStatus,
  type BusStatus,
} from "../ipc/client";
import { useEffect } from "react";

const MAX_LOG_LINES = 500;
const MAX_ALERTS = 200;

export interface ModuleStatus {
  name: string;
  online: boolean;
  lastHeartbeatTs: number | null;
  lastState: string | null;
}

export interface LogLine {
  ts: number;
  topic: string;
  payload: Record<string, unknown>;
}

export interface AccountState {
  accountId: string;
  ts: string;
  balance: number;
  equity: number;
  floatingPnlUsd: number;
  ddTodayPct: number;
  ddTotalPct: number;
  initialBalance: number;
  peakEquityAllTime: number;
  openPositionsCount: number;
  openPositionsLots?: number;
  margin?: number;
  freeMargin?: number;
  marginLevelPct?: number;
  openPositions?: OpenPosition[];
}

export interface OpenPosition {
  accountId: string;
  instanceId?: string;
  ticket: number;
  instrument: string;
  direction: string;
  lots: number;
  entryPrice: number;
  currentPrice: number;
  stopPrice: number;
  targetPrice: number;
  unrealizedPnlUsd: number;
  currentR: number;
  pctToSl: number;
  pctToTp: number;
}

export interface Alert {
  ts: number; // arrival time (ms) — raw notify.send has no ts; ui_toast carries ts_utc
  severity: string; // info | warning | critical
  title: string;
  body: string;
  source: string;
}

export interface BusStoreState {
  modules: Record<string, ModuleStatus>;
  logLines: LogLine[];
  accountStates: Record<string, AccountState>;
  alerts: Alert[];
  crisisActive: boolean;
  crisisMode: string | null;
  // Bus connection (drives the status banner + reconnect-refetch). reconnectEpoch
  // increments on every transition INTO "connected" so query-driven views can
  // refetch after a brain restart without a UI restart.
  busStatus: BusStatus;
  reconnectEpoch: number;

  // Internal
  ingestBusEvent: (topic: string, payload: Record<string, unknown>) => void;
  setBusStatus: (status: BusStatus) => void;
  // P5: seed an account snapshot from a pulled account_health query, ONLY if no live
  // account.state event has populated it yet (a live per-bar update always wins).
  seedAccountState: (snap: AccountState) => void;
}

export const useBusStore = create<BusStoreState>((set) => ({
  modules: {},
  logLines: [],
  accountStates: {},
  alerts: [],
  crisisActive: false,
  crisisMode: null,
  busStatus: "disconnected",
  reconnectEpoch: 0,

  setBusStatus: (status) =>
    set((state) => ({
      busStatus: status,
      reconnectEpoch:
        status === "connected" && state.busStatus !== "connected"
          ? state.reconnectEpoch + 1
          : state.reconnectEpoch,
    })),

  seedAccountState: (snap) =>
    set((state) =>
      state.accountStates[snap.accountId]
        ? state // a live event already populated it — don't clobber
        : { accountStates: { ...state.accountStates, [snap.accountId]: snap } }
    ),

  ingestBusEvent: (topic, payload) =>
    set((state) => {
      // 1. Winglet lifecycle: winglet.<name>.<event>
      if (topic.startsWith("winglet.")) {
        const parts = topic.split(".");
        if (parts.length >= 3) {
          const name = parts.slice(1, -1).join(".");
          const event = parts[parts.length - 1];
          const wasKnown = name in state.modules;
          const prev = state.modules[name] ?? {
            name,
            online: false,
            lastHeartbeatTs: null,
            lastState: null,
          };
          let next: ModuleStatus;
          if (event === "online") {
            next = { ...prev, online: true, lastState: "running" };
          } else if (event === "offline") {
            next = { ...prev, online: false, lastState: "stopped" };
          } else if (event === "heartbeat") {
            next = {
              ...prev,
              online: true,
              lastHeartbeatTs: Date.now(),
              lastState: (payload.state as string) ?? prev.lastState,
            };
          } else {
            return state;
          }
          const result: Partial<BusStoreState> = {
            modules: { ...state.modules, [name]: next },
          };
          // Surface meaningful module activity in System events. Online/offline always;
          // and the FIRST time we observe a module (incl. via its 5s heartbeat) we log a
          // synthetic "online" so a UI that connected AFTER boot still shows the running
          // modules within ~5s — not an empty feed. Subsequent heartbeats are NOT logged
          // (they would drown the feed).
          const firstSighting = !wasKnown && (event === "online" || event === "heartbeat");
          if (event === "online" || event === "offline" || firstSighting) {
            const logTopic =
              firstSighting && event === "heartbeat" ? `winglet.${name}.online` : topic;
            const logPayload =
              firstSighting && event === "heartbeat" ? { observed: "running" } : payload;
            result.logLines = [
              { ts: Date.now(), topic: logTopic, payload: logPayload },
              ...state.logLines,
            ].slice(0, MAX_LOG_LINES);
          }
          return result;
        }
        return state;
      }

      // 2. System-events feed — curated LIVE activity topics. (logs.event/.metrics
      //    kept for forward-compat, but nothing publishes them today.)
      if (
        topic.startsWith("logs.event") ||
        topic === "logs.metrics" ||
        topic.startsWith("strategy.spawn_completed.") ||
        topic.startsWith("strategy.trade_opened.") ||
        topic.startsWith("strategy.trade_closed.") ||
        topic.startsWith("strategy.trade_rejected.") ||
        topic.startsWith("news.event_imminent.")
      ) {
        const line: LogLine = { ts: Date.now(), topic, payload };
        const next = [line, ...state.logLines].slice(0, MAX_LOG_LINES);
        return { logLines: next };
      }

      // 3. Account state
      if (topic.startsWith("account.state.") && !topic.includes(".refresh.")) {
        const accountId = payload.account_id as string;
        if (!accountId) return state;
        const positions = (payload.open_positions as Record<string, unknown>[]) ?? [];
        const openPositionsLots = positions.reduce(
          (sum, p) => sum + (typeof p?.lots === "number" ? p.lots : 0),
          0
        );
        const openPositions: OpenPosition[] = positions.map((p) => ({
          accountId,
          instanceId: p.instance_id as string | undefined,
          ticket: p.ticket as number,
          instrument: p.instrument as string,
          direction: p.direction as string,
          lots: p.lots as number,
          entryPrice: p.entry_price as number,
          currentPrice: p.current_price as number,
          stopPrice: p.stop_price as number,
          targetPrice: p.target_price as number,
          unrealizedPnlUsd: p.unrealized_pnl_usd as number,
          currentR: p.current_r as number,
          pctToSl: p.pct_to_sl as number,
          pctToTp: p.pct_to_tp as number,
        }));
        const snap: AccountState = {
          accountId,
          ts: (payload.ts_utc as string) ?? new Date().toISOString(),
          balance: (payload.balance as number) ?? 0,
          equity: (payload.equity as number) ?? 0,
          floatingPnlUsd: (payload.floating_pnl_usd as number) ?? 0,
          ddTodayPct: (payload.dd_today_pct as number) ?? 0,
          ddTotalPct: (payload.dd_total_pct as number) ?? 0,
          initialBalance: (payload.initial_balance as number) ?? 0,
          peakEquityAllTime: (payload.peak_equity_all_time as number) ?? 0,
          openPositionsCount: (payload.open_positions_count as number) ?? 0,
          openPositionsLots,
          margin: (payload.margin as number) ?? 0,
          freeMargin: (payload.free_margin as number) ?? 0,
          marginLevelPct: (payload.margin_level_pct as number) ?? 0,
          openPositions,
        };
        return { accountStates: { ...state.accountStates, [accountId]: snap } };
      }

      // 3b. Alerts — raw notify.send (canonical, published in every brain).
      //     ui_toast (with ts_utc) is the delivered variant; we consume the
      //     source so gatekeeper alerts surface regardless of channel wiring.
      if (topic === "notify.send") {
        const alert: Alert = {
          ts:
            typeof payload.ts_utc === "string"
              ? Date.parse(payload.ts_utc as string)
              : Date.now(),
          severity: (payload.severity as string) ?? "info",
          title: (payload.title as string) ?? "",
          body: (payload.body as string) ?? "",
          source: (payload.source as string) ?? "",
        };
        const next = [alert, ...state.alerts].slice(0, MAX_ALERTS);
        return { alerts: next };
      }

      // 4. Crisis flag
      if (topic === "crisis.cleared") {
        return { crisisActive: false, crisisMode: null };
      }
      if (topic.startsWith("crisis.")) {
        // `crisis.activated` carries the mode in the payload; the topic segment is
        // the event name, not the mode (audit M22).
        const fromPayload = typeof payload.mode === "string" ? payload.mode : null;
        const mode = fromPayload ?? topic.split(".", 2)[1];
        return { crisisActive: true, crisisMode: mode };
      }

      return state;
    }),
}));

/**
 * One-time hook that wires the IPC bus event stream into the store +
 * sends default subscribe patterns on mount.
 */
export function useBusSubscriptions(): void {
  const ingest = useBusStore((s) => s.ingestBusEvent);
  const setBusStatus = useBusStore((s) => s.setBusStatus);
  useEffect(() => {
    const unsub = onBusEvent(({ topic, payload }) => {
      ingest(topic, payload);
    });
    const unsubStatus = onBusStatus((status) => setBusStatus(status));
    // PULL the current status on mount — closes the race where the bridge already
    // emitted "connected" before this listener registered (banner stuck red).
    void getBusStatus().then((s) => setBusStatus(s));
    // Default subscriptions for home + management tabs
    const patterns = [
      "winglet.**",
      "logs.event",
      "logs.metrics",
      "account.state.**",
      "crisis.**",
      "notify.send",
      // Curated activity for the System-events feed (live).
      "strategy.spawn_completed.**",
      "strategy.trade_opened.**",
      "strategy.trade_closed.**",
      "strategy.trade_rejected.**",
      "news.event_imminent.**",
    ];
    Promise.all(patterns.map((p) => busSubscribe(p).catch(() => undefined)));
    return () => {
      unsub();
      unsubStatus();
      // The bridge refcounts patterns; leaving them subscribed on every remount
      // grew the pattern set for the life of the session (audit L13).
      for (const p of patterns) {
        void busUnsubscribe(p).catch(() => undefined);
      }
    };
  }, [ingest, setBusStatus]);

  // P5: pull-on-connect — paper account.state is published per-bar, so an idle account
  // is invisible until the next bar. On every (re)connect, actively pull account_health
  // for each account + seed the store so accounts show IMMEDIATELY (a live event wins).
  const reconnectEpoch = useBusStore((s) => s.reconnectEpoch);
  const seedAccountState = useBusStore((s) => s.seedAccountState);
  useEffect(() => {
    if (reconnectEpoch === 0) return; // not connected yet
    let cancelled = false;
    void (async () => {
      const accResp = await busCall("analytics.request.accounts_list"
      );
      if (cancelled || !accResp.ok) return;
      const accounts = accResp.result as { account_id: string; initial_balance_usd: number | null }[];
      for (const a of accounts) {
        const h = await busCall("analytics.request.account_health",
          { account_id: a.account_id }
        );
        if (cancelled || !h.ok || !h.result) continue;
        const r = h.result as Record<string, number>;
        seedAccountState({
          accountId: a.account_id,
          ts: (r.ts_utc as unknown as string) ?? new Date().toISOString(),
          balance: r.balance ?? 0,
          equity: r.equity ?? 0,
          floatingPnlUsd: r.floating_pnl_usd ?? 0,
          ddTodayPct: r.dd_today_pct ?? 0,
          ddTotalPct: r.dd_total_pct ?? 0,
          initialBalance: a.initial_balance_usd ?? 0,
          peakEquityAllTime: r.peak_equity_all_time ?? 0,
          openPositionsCount: r.open_positions_count ?? 0,
          openPositionsLots: 0, // account_health has no per-position lots; live event wins
          margin: 0,
          freeMargin: 0,
          marginLevelPct: 0,
          openPositions: [],
        });
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [reconnectEpoch, seedAccountState]);
}
