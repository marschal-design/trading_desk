import { beforeEach, describe, expect, it } from "vitest";
import { useBusStore } from "../src/store/busStore";

function freshState(): void {
  useBusStore.setState({
    modules: {},
    logLines: [],
    accountStates: {},
    alerts: [],
    crisisActive: false,
    crisisMode: null,
    busStatus: "disconnected",
    reconnectEpoch: 0,
  });
}

describe("busStore.ingestBusEvent", () => {
  beforeEach(freshState);

  it("marks module online on winglet.<name>.online", () => {
    useBusStore.getState().ingestBusEvent("winglet.logging-module.online", {
      state: "running",
    });
    const m = useBusStore.getState().modules["logging-module"];
    expect(m).toBeDefined();
    expect(m.online).toBe(true);
    expect(m.lastState).toBe("running");
  });

  it("marks module offline on .offline", () => {
    useBusStore.getState().ingestBusEvent("winglet.logging-module.online", {});
    useBusStore.getState().ingestBusEvent("winglet.logging-module.offline", {});
    const m = useBusStore.getState().modules["logging-module"];
    expect(m.online).toBe(false);
    expect(m.lastState).toBe("stopped");
  });

  it("updates heartbeat timestamp on .heartbeat", () => {
    useBusStore.getState().ingestBusEvent("winglet.x.heartbeat", { state: "running" });
    const m = useBusStore.getState().modules["x"];
    expect(m.online).toBe(true);
    expect(m.lastHeartbeatTs).not.toBeNull();
  });

  it("handles dotted module names (account-state-paper_demo1)", () => {
    useBusStore.getState().ingestBusEvent(
      "winglet.account-state-paper_demo1.online",
      {}
    );
    expect(useBusStore.getState().modules["account-state-paper_demo1"]).toBeDefined();
  });

  it("appends log lines and caps at MAX_LOG_LINES", () => {
    for (let i = 0; i < 510; i++) {
      useBusStore.getState().ingestBusEvent("logs.event", { i });
    }
    expect(useBusStore.getState().logLines.length).toBe(500);
    // newest first
    expect(useBusStore.getState().logLines[0].payload.i).toBe(509);
  });

  it("captures account.state.<id> as AccountState entry", () => {
    useBusStore.getState().ingestBusEvent("account.state.paper_demo1", {
      account_id: "paper_demo1",
      ts_utc: "2026-05-11T09:00:00+00:00",
      balance: 10000,
      equity: 10100,
      floating_pnl_usd: 100,
      dd_today_pct: 0.5,
      open_positions_count: 1,
    });
    const a = useBusStore.getState().accountStates["paper_demo1"];
    expect(a.balance).toBe(10000);
    expect(a.equity).toBe(10100);
    expect(a.openPositionsCount).toBe(1);
  });

  it("captures dd_total_pct + initial_balance on account.state", () => {
    useBusStore.getState().ingestBusEvent("account.state.ic_demo_5", {
      account_id: "ic_demo_5",
      ts_utc: "2026-06-04T09:00:00+00:00",
      balance: 100000,
      equity: 98000,
      dd_today_pct: 2.0,
      dd_total_pct: 2.0,
      initial_balance: 100000,
      peak_equity_all_time: 100000,
      open_positions_count: 2,
    });
    const a = useBusStore.getState().accountStates["ic_demo_5"];
    expect(a.ddTotalPct).toBe(2.0);
    expect(a.initialBalance).toBe(100000);
    expect(a.peakEquityAllTime).toBe(100000);
  });

  it("ignores account.state.refresh.<id> (not a snapshot)", () => {
    useBusStore.getState().ingestBusEvent("account.state.refresh.ic_demo_5", {});
    expect(useBusStore.getState().accountStates["ic_demo_5"]).toBeUndefined();
  });

  it("appends alerts on notify.send, newest first, capped", () => {
    for (let i = 0; i < 205; i++) {
      useBusStore.getState().ingestBusEvent("notify.send", {
        severity: i % 2 === 0 ? "critical" : "info",
        title: `alert ${i}`,
        body: "body",
        source: "risk-governor",
      });
    }
    const alerts = useBusStore.getState().alerts;
    expect(alerts.length).toBe(200); // capped at MAX_ALERTS
    expect(alerts[0].title).toBe("alert 204"); // newest first
    expect(alerts[0].severity).toBe("critical");
    expect(alerts[0].source).toBe("risk-governor");
  });

  it("setBusStatus tracks status + bumps reconnectEpoch on (re)connect", () => {
    const s = useBusStore.getState();
    expect(s.busStatus).toBe("disconnected");
    expect(s.reconnectEpoch).toBe(0);

    s.setBusStatus("connected"); // first connect → epoch 1
    expect(useBusStore.getState().busStatus).toBe("connected");
    expect(useBusStore.getState().reconnectEpoch).toBe(1);

    s.setBusStatus("connected"); // still connected → no bump
    expect(useBusStore.getState().reconnectEpoch).toBe(1);

    s.setBusStatus("reconnecting"); // dropped
    expect(useBusStore.getState().busStatus).toBe("reconnecting");
    expect(useBusStore.getState().reconnectEpoch).toBe(1);

    s.setBusStatus("connected"); // reconnect → epoch 2 (drives refetch)
    expect(useBusStore.getState().reconnectEpoch).toBe(2);
  });

  it("system-events feed: curated activity topics are logged", () => {
    useBusStore.getState().ingestBusEvent("strategy.spawn_completed.v17.acc1.run", { id: 1 });
    useBusStore.getState().ingestBusEvent("strategy.trade_opened.v17.acc1.run", { id: 2 });
    useBusStore.getState().ingestBusEvent("strategy.trade_closed.v17.acc1.run", { id: 3 });
    useBusStore.getState().ingestBusEvent("news.event_imminent.evt99", { id: 4 });
    const topics = useBusStore.getState().logLines.map((l) => l.topic);
    expect(topics).toContain("strategy.spawn_completed.v17.acc1.run");
    expect(topics).toContain("strategy.trade_opened.v17.acc1.run");
    expect(topics).toContain("strategy.trade_closed.v17.acc1.run");
    expect(topics).toContain("news.event_imminent.evt99");
  });

  it("first sighting of a module via heartbeat logs one synthetic online line", () => {
    useBusStore.getState().ingestBusEvent("winglet.strategy-orchestrator.heartbeat", {
      state: "running",
    });
    const lines = useBusStore.getState().logLines;
    expect(lines.length).toBe(1);
    expect(lines[0].topic).toBe("winglet.strategy-orchestrator.online");
  });

  it("subsequent heartbeats of a KNOWN module do NOT spam the feed", () => {
    useBusStore.getState().ingestBusEvent("winglet.x.heartbeat", { state: "running" });
    useBusStore.getState().ingestBusEvent("winglet.x.heartbeat", { state: "running" });
    useBusStore.getState().ingestBusEvent("winglet.x.heartbeat", { state: "running" });
    // module tracked, but only the FIRST sighting produced a log line
    expect(useBusStore.getState().logLines.length).toBe(1);
    expect(useBusStore.getState().modules["x"].online).toBe(true);
  });

  it("online/offline are always logged (not just first sighting)", () => {
    useBusStore.getState().ingestBusEvent("winglet.crisis-module.online", {});
    useBusStore.getState().ingestBusEvent("winglet.crisis-module.offline", {});
    const topics = useBusStore.getState().logLines.map((l) => l.topic);
    expect(topics).toContain("winglet.crisis-module.online");
    expect(topics).toContain("winglet.crisis-module.offline");
  });

  it("toggles crisisActive on crisis.kill_all and crisis.cleared", () => {
    useBusStore.getState().ingestBusEvent("crisis.kill_all", {});
    expect(useBusStore.getState().crisisActive).toBe(true);
    expect(useBusStore.getState().crisisMode).toBe("kill_all");
    useBusStore.getState().ingestBusEvent("crisis.cleared", {});
    expect(useBusStore.getState().crisisActive).toBe(false);
    expect(useBusStore.getState().crisisMode).toBeNull();
  });
});

describe("busStore.seedAccountState (P5 pull-on-mount)", () => {
  beforeEach(freshState);

  const snap = {
    accountId: "ic_demo_5", ts: "2026-06-05T09:00:00Z", balance: 100000, equity: 99500,
    floatingPnlUsd: -500, ddTodayPct: 0.5, ddTotalPct: 0.5, initialBalance: 100000,
    peakEquityAllTime: 100000, openPositionsCount: 1,
  };

  it("seeds an account when none present (idle account shows immediately)", () => {
    useBusStore.getState().seedAccountState(snap);
    expect(useBusStore.getState().accountStates["ic_demo_5"].equity).toBe(99500);
  });

  it("does NOT clobber a live account.state already populated", () => {
    // a live per-bar event arrives first
    useBusStore.getState().ingestBusEvent("account.state.ic_demo_5", {
      account_id: "ic_demo_5", equity: 98000,
    });
    // a later pulled seed must not overwrite the fresher live value
    useBusStore.getState().seedAccountState({ ...snap, equity: 99500 });
    expect(useBusStore.getState().accountStates["ic_demo_5"].equity).toBe(98000);
  });
});
