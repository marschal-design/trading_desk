import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { StrategyManagerPage } from "../src/pages/StrategyManagerPage";

type Handler = (e: { topic: string; payload: Record<string, unknown> }) => void;

interface MockDesk {
  publishCalls: { topic: string; payload: unknown }[];
  emit: (topic: string, payload: Record<string, unknown>) => void;
  handlers: Handler[];
}

function installMockDesk(
  responses: Record<string, unknown> = {
    strategies_list: [
      {
        strategy_id: "dummy",
        name: "dummy",
        magic: 9999,
        template_version: "0.2.0",
        status: "ready",
        enabled: true,
      },
    ],
    accounts_list: [
      {
        account_id: "paper_demo1",
        broker: "paper",
        account_type: "paper",
        status: "active",
        daily_dd_budget_pct: 5.0,
      },
    ],
    instances_list: [
      {
        instance_id: "dummy.9999.paper_demo1.run1",
        strategy_id: "dummy",
        account_id: "paper_demo1",
        run_tag: "run1",
        instance_path: "/tmp/inst",
        status: "running",
      },
    ],
    // Phase 6e.1: paper environment strategy stats
    strategy_stats: [
      {
        strategy_id: "dummy",
        account_type: "paper",
        trade_count: 3,
        win_count: 2,
        loss_count: 1,
        win_rate: 0.667,
        avg_r: 1.0,
        cum_r: 3.0,
        normalized_pnl_usd: 3000.0,
        best_r: 2.0,
        worst_r: -0.5,
      },
    ],
  }
): MockDesk {
  const calls: { topic: string; payload: unknown }[] = [];
  const handlers: Handler[] = [];

  (globalThis as unknown as { window: { desk: unknown } }).window.desk = {
    busPublish: async (topic: string, payload: unknown) => {
      calls.push({ topic, payload });
      return { ok: true };
    },
    busSubscribe: async () => ({ ok: true }),
    busCall: async (topic: string, payload: unknown) => {
      calls.push({ topic, payload });
      const m = /^analytics\.request\.([a-z_]+)$/.exec(topic);
      if (m) {
        const result = responses[m[1]];
        if (result === undefined) {
          return { ok: true, result: [] };
        }
        return { ok: true, result };
      }
      // Commands: acknowledge with a generic no-op result.
      return { ok: true, result: { applied: true } };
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
    handlers,
    emit: (topic, payload) => handlers.forEach((h) => h({ topic, payload })),
  };
}

function renderPage(): void {
  render(
    <MemoryRouter>
      <StrategyManagerPage />
    </MemoryRouter>
  );
}

describe("StrategyManagerPage", () => {
  afterEach(() => {
    cleanup();
  });

  beforeEach(() => {
    // Each test installs its own mock
  });

  it("renders title and refresh button", () => {
    installMockDesk();
    renderPage();
    expect(screen.getByText("Strategies")).toBeInTheDocument();
    expect(screen.getByTestId("refresh-btn")).toBeInTheDocument();
  });

  it("loads strategies, accounts, instances via analytics queries on mount", async () => {
    const mock = installMockDesk();
    renderPage();

    await waitFor(() => {
      const topics = mock.publishCalls.map((c) => c.topic);
      expect(topics.some((t) => t.startsWith("analytics.request.strategies_list"))).toBe(
        true
      );
      expect(topics.some((t) => t.startsWith("analytics.request.accounts_list"))).toBe(
        true
      );
      expect(topics.some((t) => t.startsWith("analytics.request.instances_list"))).toBe(
        true
      );
    });

    // Instance row renders
    await waitFor(() => {
      expect(screen.getByTestId("row-dummy.9999.paper_demo1.run1")).toBeInTheDocument();
    });
  });

  it("publishes config.set_instance_risk when a risk% edit is saved (10.G)", async () => {
    const mock = installMockDesk();
    renderPage();
    const iid = "dummy.9999.paper_demo1.run1";
    await waitFor(() => {
      expect(screen.getByTestId(`risk-input-${iid}`)).toBeInTheDocument();
    });
    fireEvent.change(screen.getByTestId(`risk-input-${iid}`), {
      target: { value: "0.5" },
    });
    fireEvent.click(screen.getByTestId(`risk-save-${iid}`));
    await waitFor(() => {
      const call = mock.publishCalls.find(
        (c) => c.topic === `config.set_instance_risk.${iid}`
      );
      expect(call).toBeTruthy();
      expect((call!.payload as Record<string, unknown>).risk_per_trade_pct).toBe(0.5);
    });
  });

  it("publishes config.set_account when an account edit is saved (10.G)", async () => {
    const mock = installMockDesk();
    renderPage();
    await waitFor(() => {
      expect(screen.getByTestId("acct-ib-paper_demo1")).toBeInTheDocument();
    });
    fireEvent.change(screen.getByTestId("acct-ib-paper_demo1"), {
      target: { value: "100000" },
    });
    fireEvent.click(screen.getByTestId("acct-save-paper_demo1"));
    await waitFor(() => {
      const call = mock.publishCalls.find(
        (c) => c.topic === "config.set_account.paper_demo1"
      );
      expect(call).toBeTruthy();
      expect((call!.payload as Record<string, unknown>).initial_balance_usd).toBe(100000);
    });
  });

  it("publishes strategy.spawn_request when form is submitted", async () => {
    const mock = installMockDesk();
    renderPage();

    // The spawn form lives in a dialog: nothing is on screen until it opens.
    fireEvent.click(screen.getByTestId("spawn-open"));

    await waitFor(() => {
      const sel = screen.getByTestId("spawn-strategy") as HTMLSelectElement;
      expect(sel.options.length).toBeGreaterThan(1);
    });

    fireEvent.change(screen.getByTestId("spawn-strategy"), {
      target: { value: "dummy" },
    });
    fireEvent.change(screen.getByTestId("spawn-account"), {
      target: { value: "paper_demo1" },
    });
    fireEvent.change(screen.getByTestId("spawn-run-tag"), {
      target: { value: "ui-test" },
    });

    fireEvent.click(screen.getByTestId("spawn-submit"));

    await waitFor(() => {
      const spawnCall = mock.publishCalls.find((c) => c.topic === "strategy.spawn_request");
      expect(spawnCall).toBeTruthy();
      const p = spawnCall!.payload as Record<string, unknown>;
      expect(p.strategy_id).toBe("dummy");
      expect(p.account_id).toBe("paper_demo1");
      expect(p.run_tag).toBe("ui-test");
      expect(p.auto_start).toBe(true);
    });
  });

  it("renders the paper stats for the selected instance via strategy_stats", async () => {
    installMockDesk();
    renderPage();

    await waitFor(() => {
      const stats = screen.getByTestId("stats-dummy.9999.paper_demo1.run1");
      // 3 trades (2W/1L), 67% win-rate, +3.00R cumulative, +$3000 dollarized
      expect(stats).toHaveTextContent("2W / 1L");
      expect(stats).toHaveTextContent("67%");
      expect(stats).toHaveTextContent("+3.00R");
      expect(stats).toHaveTextContent("+$3000");
    });
  });

  it("publishes strategy.stop_request when Stop button is clicked", async () => {
    const mock = installMockDesk();
    renderPage();

    await waitFor(() => {
      expect(
        screen.getByTestId("stop-dummy.9999.paper_demo1.run1")
      ).toBeInTheDocument();
    });

    fireEvent.click(screen.getByTestId("stop-dummy.9999.paper_demo1.run1"));

    await waitFor(() => {
      const stopCall = mock.publishCalls.find((c) =>
        c.topic.startsWith("strategy.stop_request.")
      );
      expect(stopCall).toBeTruthy();
      expect(stopCall!.topic).toBe("strategy.stop_request.dummy.9999.paper_demo1.run1");
    });
  });

  it("refreshes on incoming strategy.spawn_completed event", async () => {
    const mock = installMockDesk();
    renderPage();

    // Initial load — 3 query topics
    await waitFor(() => {
      expect(
        mock.publishCalls.filter((c) => c.topic.startsWith("analytics.request."))
          .length
      ).toBeGreaterThanOrEqual(3);
    });
    const initialCount = mock.publishCalls.length;

    // Emit a spawn_completed event
    act(() => {
      mock.emit("strategy.spawn_completed.new.instance.id", { instance_id: "new" });
    });

    await waitFor(() => {
      const newCount = mock.publishCalls.length;
      expect(newCount).toBeGreaterThan(initialCount);
    });
  });

  it("shows empty state when no instances", async () => {
    installMockDesk({
      strategies_list: [],
      accounts_list: [],
      instances_list: [],
    });
    renderPage();

    await waitFor(() => {
      expect(screen.getByText(/no instances yet/i)).toBeInTheDocument();
    });
  });
});
