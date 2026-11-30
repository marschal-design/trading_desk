import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { AccountDashboard } from "../src/components/AccountDashboard";
import { useBusStore } from "../src/store/busStore";

type Handler = (e: { topic: string; payload: Record<string, unknown> }) => void;

interface MockDesk {
  publishCalls: { topic: string; payload: unknown }[];
  emit: (topic: string, payload: Record<string, unknown>) => void;
}

interface Responses {
  accounts?: unknown[];
  trades?: unknown[] | ((payload: Record<string, unknown>) => unknown[]);
  equity?: unknown[];
  openRisk?: number;
  caps?: unknown;
}

function installMockDesk(resp: Responses): MockDesk {
  const calls: { topic: string; payload: unknown }[] = [];
  const handlers: Handler[] = [];

  (globalThis as unknown as { window: { desk: unknown } }).window.desk = {
    busPublish: async (topic: string, payload: unknown) => {
      calls.push({ topic, payload });
      return { ok: true };
    },
    busSubscribe: async () => ({ ok: true }),
    busCall: async (topic: string, rawPayload: unknown) => {
      const payload = (rawPayload ?? {}) as Record<string, unknown>;
      calls.push({ topic, payload });
      if (topic === "analytics.request.accounts_list") {
        return { ok: true, result: resp.accounts ?? [] };
      }
      if (topic === "analytics.request.trades_for_account") {
        const tradesResult =
          typeof resp.trades === "function" ? resp.trades(payload) : resp.trades ?? [];
        return { ok: true, result: tradesResult };
      }
      if (topic === "analytics.request.equity_curve") {
        return { ok: true, result: resp.equity ?? [] };
      }
      if (topic === "analytics.request.open_risk") {
        return {
          ok: true,
          result: { account_id: payload.account_id, open_risk_usd: resp.openRisk ?? 0 },
        };
      }
      if (topic === "analytics.request.compliance_caps") {
        return { ok: true, result: resp.caps ?? null };
      }
      return { ok: true, result: null };
    },
    onBusEvent: (h: Handler) => {
      handlers.push(h);
      return () => {
        const i = handlers.indexOf(h);
        if (i >= 0) handlers.splice(i, 1);
      };
    },
  };

  return {
    publishCalls: calls,
    emit: (topic, payload) => handlers.forEach((h) => h({ topic, payload })),
  };
}

function resetStore(): void {
  useBusStore.setState({
    modules: {},
    logLines: [],
    accountStates: {},
    alerts: [],
    crisisActive: false,
    crisisMode: null,
  });
}

const demoAccounts = [
  {
    account_id: "ftmo_demo_1",
    broker: "ftmo",
    account_type: "demo",
    status: "active",
    daily_dd_budget_pct: 5.0,
  },
  {
    account_id: "pepperstone_demo_1",
    broker: "pepperstone",
    account_type: "demo",
    status: "active",
    daily_dd_budget_pct: 5.0,
  },
];

const liveAccounts = [
  {
    account_id: "ftmo_live_1",
    broker: "ftmo",
    account_type: "live",
    status: "active",
    daily_dd_budget_pct: 2.0,
  },
];

const paperAccount = {
  account_id: "paper_demo1",
  broker: "paper",
  account_type: "paper",
  status: "active",
  daily_dd_budget_pct: 5.0,
};

const sampleTrades = Array.from({ length: 25 }, (_, i) => ({
  trade_id: `t-${i}`,
  instance_id: "dummy.9999.ftmo_demo_1.run1",
  account_id: "ftmo_demo_1",
  account_type: "demo",
  instrument: "AUDUSD",
  direction: i % 2 === 0 ? "long" : "short",
  entry_time: "2026-05-13T10:00:00.000Z",
  entry_price: 0.65,
  entry_size_lots: 0.1,
  stop_price: 0.649,
  target_price: 0.652,
  risk_at_entry_usd: 10.0,
  rr_at_entry: 2.0,
  exit_time: "2026-05-13T11:00:00.000Z",
  exit_price: 0.651,
  exit_reason: "tp_hit",
  r_multiple: 1.5,
  pnl_usd: i % 3 === 0 ? -8.5 : 15.0,
  status: "closed",
}));

function renderDash(
  filter: "paper" | "demo" | "live" = "demo",
  mode?: "live"
): void {
  render(
    <MemoryRouter>
      <AccountDashboard accountTypeFilter={filter} mode={mode} />
    </MemoryRouter>
  );
}

describe("AccountDashboard", () => {
  beforeEach(() => {
    resetStore();
  });

  afterEach(() => {
    cleanup();
  });

  it("filters accounts by account_type prop", async () => {
    installMockDesk({
      accounts: [...demoAccounts, ...liveAccounts, paperAccount],
      trades: [],
    });
    renderDash("demo");

    await waitFor(() => {
      const sel = screen.getByTestId("account-select") as HTMLSelectElement;
      const optionValues = Array.from(sel.options).map((o) => o.value);
      expect(optionValues).toContain("ftmo_demo_1");
      expect(optionValues).toContain("pepperstone_demo_1");
      expect(optionValues).not.toContain("ftmo_live_1");
      expect(optionValues).not.toContain("paper_demo1");
    });
  });

  it("queries trades for the initially selected account", async () => {
    const mock = installMockDesk({
      accounts: demoAccounts,
      trades: sampleTrades.slice(0, 3),
    });
    renderDash("demo");

    await waitFor(() => {
      const tradeCalls = mock.publishCalls.filter((c) =>
        c.topic.startsWith("analytics.request.trades_for_account")
      );
      expect(tradeCalls.length).toBeGreaterThanOrEqual(1);
      const lastCall = tradeCalls[tradeCalls.length - 1];
      expect((lastCall.payload as Record<string, unknown>).account_id).toBe(
        "ftmo_demo_1"
      );
    });
    await waitFor(() => {
      expect(screen.getByTestId("trade-row-t-0")).toBeInTheDocument();
    });
  });

  it("renders live equity snapshot from busStore when present", async () => {
    installMockDesk({ accounts: demoAccounts, trades: [] });
    // Pre-seed account state in the store
    useBusStore.setState({
      accountStates: {
        ftmo_demo_1: {
          accountId: "ftmo_demo_1",
          ts: "2026-05-13T10:00:00Z",
          balance: 10000.5,
          equity: 10050.25,
          floatingPnlUsd: 49.75,
          ddTodayPct: 0.5,
          ddTotalPct: 0.0,
          initialBalance: 10000,
          peakEquityAllTime: 10050.25,
          openPositionsCount: 2,
        },
      },
    });
    renderDash("demo");

    await waitFor(() => {
      expect(screen.getByTestId("equity-card-ftmo_demo_1")).toBeInTheDocument();
    });
    expect(screen.getByText("$10000.50")).toBeInTheDocument();
    expect(screen.getByText("$10050.25")).toBeInTheDocument();
    expect(screen.getByText("+$49.75")).toBeInTheDocument();
  });

  it("badge uses REAL enforced caps, not the display budget (FIX#2)", async () => {
    // Daily DD = 4.6% — UNDER the 5.0% display budget but OVER the 4.5% enforced
    // cap → must read BREACH (the old code keyed on the 5.0 budget = would say NEAR).
    installMockDesk({
      accounts: demoAccounts,
      trades: [],
      openRisk: 750,
      caps: {
        profile: "crypto-24-7",
        daily_dd_threshold_pct: 4.5,
        total_dd_threshold_pct: 9.5,
        total_dd_anchor: "initial_balance",
        max_open_risk_pct: 4.0,
        risk_base_usd: 100000,
      },
    });
    useBusStore.setState({
      accountStates: {
        ftmo_demo_1: {
          accountId: "ftmo_demo_1",
          ts: "2026-06-04T10:00:00Z",
          balance: 100000,
          equity: 95400,
          floatingPnlUsd: -4600,
          ddTodayPct: 4.6,
          ddTotalPct: 3.2,
          initialBalance: 100000,
          peakEquityAllTime: 100000,
          openPositionsCount: 1,
        },
      },
    });
    renderDash("demo");

    await waitFor(() => {
      expect(screen.getByTestId("compliance-badge").textContent).toBe("BREACH · daily-DD");
    });
    // At-a-glance card status reflects the breach
    expect(
      screen.getByTestId("equity-card-ftmo_demo_1").getAttribute("data-status")
    ).toBe("locked");
    // DD-total shows value / real threshold
    expect(screen.getByText("3.20% / 9.5%")).toBeInTheDocument();
    // open-risk shown vs its real budget ($4% × 100k = $4000)
    await waitFor(() => {
      expect(screen.getByText("$750.00 / $4000.00")).toBeInTheDocument();
    });
  });

  it("shows waiting message when no account.state has arrived yet", async () => {
    installMockDesk({ accounts: demoAccounts, trades: [] });
    renderDash("demo");

    // Wait until accounts list has populated AND a default has been
    // auto-selected — the equity-card data-testid only appears once
    // selectedAccount is truthy.
    await waitFor(() => {
      expect(screen.getByTestId("equity-card-ftmo_demo_1")).toBeInTheDocument();
    });
    expect(screen.getByText(/Waiting for account\.state/)).toBeInTheDocument();
  });

  it("switches account when user picks a different one", async () => {
    const mock = installMockDesk({
      accounts: demoAccounts,
      trades: (payload) => {
        const acctId = payload.account_id as string;
        return acctId === "pepperstone_demo_1"
          ? [{ ...sampleTrades[0], trade_id: "pepper-1", account_id: acctId }]
          : sampleTrades.slice(0, 2);
      },
    });
    renderDash("demo");

    await waitFor(() => {
      expect(screen.getByTestId("trade-row-t-0")).toBeInTheDocument();
    });

    fireEvent.change(screen.getByTestId("account-select"), {
      target: { value: "pepperstone_demo_1" },
    });

    await waitFor(() => {
      const tradeCalls = mock.publishCalls.filter((c) =>
        c.topic.startsWith("analytics.request.trades_for_account")
      );
      const lastCall = tradeCalls[tradeCalls.length - 1];
      expect((lastCall.payload as Record<string, unknown>).account_id).toBe(
        "pepperstone_demo_1"
      );
    });
    await waitFor(() => {
      expect(screen.getByTestId("trade-row-pepper-1")).toBeInTheDocument();
    });
  });

  it("paginates: next requests offset=25 then prev resets to 0", async () => {
    const mock = installMockDesk({
      accounts: demoAccounts,
      trades: sampleTrades, // 25 trades — hasMore=true after first load
    });
    renderDash("demo");

    await waitFor(() => {
      expect(screen.getByTestId("trade-row-t-0")).toBeInTheDocument();
    });

    fireEvent.click(screen.getByTestId("next-page"));

    await waitFor(() => {
      const calls = mock.publishCalls.filter((c) =>
        c.topic.startsWith("analytics.request.trades_for_account")
      );
      const withOffset = calls.find(
        (c) => (c.payload as Record<string, unknown>).offset === 25
      );
      expect(withOffset).toBeTruthy();
    });
    await waitFor(() => {
      expect(screen.getByTestId("page-label").textContent).toBe("page 2");
    });

    fireEvent.click(screen.getByTestId("prev-page"));
    await waitFor(() => {
      expect(screen.getByTestId("page-label").textContent).toBe("page 1");
    });
  });

  it("live mode renders banner + live wrapper class", async () => {
    installMockDesk({ accounts: liveAccounts, trades: [] });
    renderDash("live", "live");

    expect(screen.getByTestId("live-banner")).toBeInTheDocument();
    expect(screen.getByTestId("account-dashboard").getAttribute("data-mode")).toBe(
      "live"
    );
    expect(screen.getByTestId("account-dashboard").className).toMatch(/liveWrap/);
  });

  it("demo mode does NOT render live banner", async () => {
    installMockDesk({ accounts: demoAccounts, trades: [] });
    renderDash("demo");

    expect(screen.queryByTestId("live-banner")).toBeNull();
    expect(screen.getByTestId("account-dashboard").getAttribute("data-mode")).toBe(
      "demo"
    );
  });

  it("shows empty state when no accounts of the given type exist", async () => {
    installMockDesk({ accounts: [paperAccount], trades: [] });
    renderDash("demo");

    await waitFor(() => {
      expect(
        screen.getByText(/No demo accounts configured/)
      ).toBeInTheDocument();
    });
  });

  it("updates equity card live when account.state event arrives", async () => {
    installMockDesk({ accounts: demoAccounts, trades: [] });
    renderDash("demo");

    // Wait until accounts list has populated + auto-selected, so the
    // equity card section is mounted with its "Waiting…" placeholder.
    await waitFor(() => {
      expect(screen.getByTestId("equity-card-ftmo_demo_1")).toBeInTheDocument();
    });

    // Initially no snapshot
    expect(screen.getByText(/Waiting for account\.state/)).toBeInTheDocument();

    // Simulate snapshot via store update (the busStore handles this normally,
    // here we set state directly — same effect as a bus event would trigger)
    act(() => {
      useBusStore.setState({
        accountStates: {
          ftmo_demo_1: {
            accountId: "ftmo_demo_1",
            ts: "2026-05-13T10:00:00Z",
            balance: 9500.0,
            equity: 9450.0,
            floatingPnlUsd: -50.0,
            ddTodayPct: 0.5,
            ddTotalPct: 0.0,
            initialBalance: 10000,
            peakEquityAllTime: 10000,
            openPositionsCount: 1,
          },
        },
      });
    });

    await waitFor(() => {
      expect(screen.getByText("$9500.00")).toBeInTheDocument();
      // fmtSignedDollars: minus comes BEFORE the dollar sign for clarity
      expect(screen.getByText("-$50.00")).toBeInTheDocument();
    });
  });
});
